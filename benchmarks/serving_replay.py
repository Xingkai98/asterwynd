"""Open-loop ``serving-workload/1`` replay driver, metrics and reports.

The driver schedules requests by absolute ``arrival_ms`` against a monotonic
clock, records queue delay separately from service latency, and reports
**arrival-based** TTFT for SLO/goodput (``queue_delay + service TTFT``).
``max_in_flight`` is only a safety valve; it never delays later scheduled
arrivals.

Endpoint lifecycle: ``--endpoint-command`` starts a fresh process group per
repeat (with ``{port}`` substitution), waits for health, and tears it down.
External endpoints with ``repeats > 1`` are rejected unless
``--allow-nonfresh`` marks the run as an exploratory warm-cache protocol.
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
import socket
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from agent.request_trace import (
    RequestMetadata,
    SSEChunkInfo,
    classify_sse_chunk,
    latency_percentile,
)
from benchmarks.serving_workload import (
    ServingWorkload,
    WorkloadRequest,
    WorkloadSLO,
)

SERVING_REPORT_SCHEMA = "serving-benchmark-report/1"
MAX_ITL_SAMPLES = 4096
DEFAULT_REQUEST_TIMEOUT_S = 120.0
HEALTH_TIMEOUT_S = 30.0
PROCESS_STOP_TIMEOUT_S = 5.0
PORT_RELEASE_TIMEOUT_S = 5.0


class ReplayError(RuntimeError):
    """Fatal replay protocol failure (bad CLI combination, warm cache, ...)."""


class FreshnessError(ReplayError):
    """The endpoint freshness contract could not be established."""


# ── CLI validation ──────────────────────────────────────────────────


def validate_replay_options(
    *,
    endpoint: str | None,
    endpoint_command: str | None,
    repeats: int,
    allow_nonfresh: bool,
) -> None:
    """Reject invalid endpoint/repeat combinations before repeat 1 starts."""
    if repeats < 1 or repeats > 3:
        raise ReplayError("--repeats must be between 1 and 3")
    if endpoint_command is not None and "{port}" in endpoint_command:
        if endpoint is not None:
            raise ReplayError(
                "--endpoint must not be combined with an --endpoint-command "
                "that contains {port}: the URL source is ambiguous"
            )
    elif endpoint_command is not None:
        if endpoint is None:
            raise ReplayError(
                "--endpoint-command without {port} requires --endpoint"
            )
    elif endpoint is None:
        raise ReplayError("either --endpoint or --endpoint-command is required")

    # A lifecycle command (with or without {port}) restarts the endpoint per
    # repeat; only a bare external --endpoint with no lifecycle needs the
    # explicit warm-cache protocol. Each repeat still checks /stats freshness.
    if (
        endpoint is not None
        and endpoint_command is None
        and repeats > 1
        and not allow_nonfresh
    ):
        raise ReplayError(
            "an external endpoint with repeats>1 and no --endpoint-command "
            "reuses a warm cache; pass --endpoint-command for fresh processes "
            "or --allow-nonfresh to mark the run exploratory"
        )


# ── endpoint lifecycle ──────────────────────────────────────────────


def allocate_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_port_released(port: int, timeout_s: float = PORT_RELEASE_TIMEOUT_S) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return True
            except OSError:
                time.sleep(0.05)
    return False


async def _probe_health(client: httpx.AsyncClient, endpoint: str, path: str) -> bool:
    try:
        response = await client.get(f"{endpoint.rstrip('/')}{path}")
    except httpx.HTTPError:
        return False
    return response.status_code == 200


async def wait_for_health(
    endpoint: str,
    *,
    timeout_s: float = HEALTH_TIMEOUT_S,
    process: asyncio.subprocess.Process | None = None,
) -> None:
    deadline = time.monotonic() + timeout_s
    async with httpx.AsyncClient(timeout=2.0) as client:
        while time.monotonic() < deadline:
            if process is not None and process.returncode is not None:
                raise ReplayError(
                    f"endpoint command exited early with code {process.returncode}"
                )
            if await _probe_health(client, endpoint, "/health"):
                return
            if await _probe_health(client, endpoint, "/ready"):
                return
            await asyncio.sleep(0.05)
    raise ReplayError(f"endpoint health check timed out after {timeout_s}s: {endpoint}")


@dataclass
class EndpointProcess:
    """A fresh endpoint subprocess (its own process group) for one repeat."""

    command: str
    port: int
    endpoint: str
    process: asyncio.subprocess.Process | None = None

    async def __aenter__(self) -> "EndpointProcess":
        expanded = self.command.replace("{port}", str(self.port))
        argv = shlex.split(expanded)
        if not argv:
            raise ReplayError("--endpoint-command is empty")
        try:
            self.process = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise ReplayError(f"failed to start endpoint command: {exc}") from exc
        try:
            await wait_for_health(self.endpoint, process=self.process)
        except BaseException:
            # Never leave a started process group behind on health failure.
            await self.stop()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.stop()

    async def stop(self) -> None:
        process = self.process
        if process is None:
            return
        if process.returncode is None:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                await asyncio.wait_for(process.wait(), PROCESS_STOP_TIMEOUT_S)
            except asyncio.TimeoutError:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                try:
                    await asyncio.wait_for(process.wait(), PROCESS_STOP_TIMEOUT_S)
                except asyncio.TimeoutError:
                    pass
        wait_port_released(self.port)
        self.process = None


# ── freshness ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class FreshnessResult:
    freshness: str  # fresh / warm / unverified
    requests_started: int | None = None


async def check_freshness(
    endpoint: str,
    *,
    allow_nonfresh: bool = False,
    allow_unverified: bool = False,
) -> FreshnessResult:
    url = f"{endpoint.rstrip('/')}/stats"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(url)
    except httpx.HTTPError as exc:
        if allow_unverified:
            return FreshnessResult("unverified")
        raise FreshnessError(
            f"cannot verify endpoint freshness at {url}: {exc}; pass "
            "--allow-unverified-freshness for endpoints without /stats"
        ) from exc

    status = response.status_code
    if status in (401, 403) or status >= 500:
        raise FreshnessError(
            f"/stats returned HTTP {status}; refusing to treat an auth/server "
            "error as unverified freshness"
        )
    if status == 404:
        if allow_unverified:
            return FreshnessResult("unverified")
        raise FreshnessError(
            "/stats is not available; pass --allow-unverified-freshness to "
            "continue without a freshness check"
        )
    if status != 200:
        raise FreshnessError(f"/stats returned unexpected HTTP {status}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise FreshnessError(f"/stats returned non-JSON: {exc}") from exc
    started = payload.get("requests_started")
    if started is None:
        # NanoServe nests counters under ``metrics``; accept both shapes so
        # the fresh-endpoint protocol is executable against the real engine.
        metrics = payload.get("metrics")
        if isinstance(metrics, dict):
            started = metrics.get("requests_started")
    if not isinstance(started, int) or isinstance(started, bool):
        raise FreshnessError("/stats did not report an integer requests_started")
    if started == 0:
        return FreshnessResult("fresh", started)
    if not allow_nonfresh:
        raise FreshnessError(
            f"endpoint is not fresh (requests_started={started}); use a fresh "
            "process or pass --allow-nonfresh"
        )
    return FreshnessResult("warm", started)


# ── request measurement ─────────────────────────────────────────────


@dataclass
class RequestMeasure:
    semantic_times: list[float] = field(default_factory=list)
    chunk_count: int = 0
    bad_lines: int = 0
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    error_frame: tuple[str, str] | None = None
    http_status: int | None = None
    error: str | None = None


def _build_measure() -> RequestMeasure:
    return RequestMeasure()


async def _do_request(
    client: httpx.AsyncClient,
    endpoint: str,
    request: WorkloadRequest,
    workload: ServingWorkload,
    *,
    timeout_s: float,
) -> RequestMeasure:
    measure = _build_measure()
    headers = RequestMetadata(
        request_id=request.id,
        session_id=request.session_id,
        prefix_group=request.prefix_group,
        prefix_epoch=request.prefix_epoch,
        workflow_id=request.workflow_id,
        node_id=request.node_id,
        priority=request.priority,
        deadline_ms=request.deadline_ms,
    ).to_headers()
    payload: dict[str, Any] = {
        "model": workload.defaults.model,
        "messages": request.messages,
        "max_tokens": request.max_tokens,
        "temperature": workload.defaults.temperature,
        "stream": True,
    }
    if request.seed is not None:
        payload["seed"] = request.seed
    if workload.defaults.include_usage:
        payload["stream_options"] = {"include_usage": True}

    url = f"{endpoint.rstrip('/')}/v1/chat/completions"
    kwargs: dict[str, Any] = {"json": payload}
    if headers:
        kwargs["headers"] = headers

    try:
        async with client.stream(
            "POST", url, timeout=httpx.Timeout(timeout_s), **kwargs
        ) as response:
            measure.http_status = response.status_code
            if response.status_code >= 400:
                try:
                    body = (await response.aread()).decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    body = ""
                measure.error = f"HTTP {response.status_code}: {body[:500]}"
                return measure
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data_str = line[len("data:"):].strip()
                if data_str == "[DONE]":
                    break
                if not data_str:
                    continue
                try:
                    data = json.loads(data_str)
                except json.JSONDecodeError:
                    measure.bad_lines += 1
                    continue
                if not isinstance(data, dict):
                    measure.bad_lines += 1
                    continue
                measure.chunk_count += 1
                info: SSEChunkInfo = classify_sse_chunk(data)
                if info.is_error:
                    # Raw replay records keep the provider type for diagnosis;
                    # the serving trace uses the fixed ``sse_error_frame``.
                    measure.error_frame = (
                        info.provider_error_type
                        or info.error_type
                        or "sse_error_frame",
                        info.error_message or "",
                    )
                    break
                if info.is_semantic_delta:
                    measure.semantic_times.append(time.perf_counter())
                if info.is_usage:
                    if info.prompt_tokens is not None:
                        measure.prompt_tokens = info.prompt_tokens
                    if info.output_tokens is not None:
                        measure.output_tokens = info.output_tokens
                    if info.cached_tokens is not None:
                        measure.cache_read_tokens = info.cached_tokens
    except httpx.TimeoutException:
        measure.error = "timeout"
    except httpx.HTTPError as exc:
        measure.error = f"{type(exc).__name__}: {exc}"
    return measure


def _tpot_ms(measure: RequestMeasure) -> tuple[float | None, str]:
    if len(measure.semantic_times) < 2:
        return None, "unavailable"
    delta_ms = (
        measure.semantic_times[-1] - measure.semantic_times[0]
    ) * 1000.0
    if measure.output_tokens is not None:
        # Usage is authoritative: output_tokens <= 1 makes TPOT undefined.
        if measure.output_tokens <= 1:
            return None, "unavailable"
        return delta_ms / (measure.output_tokens - 1), "usage"
    return delta_ms / (len(measure.semantic_times) - 1), "delta_count"


def _itl_values(measure: RequestMeasure) -> tuple[list[float], bool]:
    intervals = [
        (later - earlier) * 1000.0
        for earlier, later in zip(
            measure.semantic_times, measure.semantic_times[1:]
        )
    ]
    if len(intervals) > MAX_ITL_SAMPLES:
        return intervals[:MAX_ITL_SAMPLES], True
    return intervals, False


def _itl_summary(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "p50_ms": latency_percentile(ordered, 0.50),
        "p95_ms": latency_percentile(ordered, 0.95),
        "p99_ms": latency_percentile(ordered, 0.99),
    }


async def execute_scheduled_request(
    client: httpx.AsyncClient,
    endpoint: str,
    request: WorkloadRequest,
    workload: ServingWorkload,
    *,
    t0: float,
    scheduled_at_ms: float,
    sent_at_ms: float,
    timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    retries: int = 0,
) -> dict:
    """Execute one request, retrying only when explicitly configured."""
    starts = time.perf_counter()
    attempts = 0
    measure = _build_measure()
    while attempts <= retries:
        attempts += 1
        try:
            measure = await asyncio.wait_for(
                _do_request(client, endpoint, request, workload, timeout_s=timeout_s),
                timeout=timeout_s,
            )
            if measure.error is not None or measure.error_frame is not None:
                if attempts <= retries:
                    continue
            break
        except asyncio.TimeoutError:
            measure = _build_measure()
            measure.error = "timeout"
            if attempts <= retries:
                continue
            break
    completed_at_ms = (time.perf_counter() - t0) * 1000.0
    total_ms = (time.perf_counter() - starts) * 1000.0

    status = "ok"
    error_type = None
    error_message = measure.error
    if measure.error_frame is not None:
        status = "error"
        error_type = measure.error_frame[0]
        error_message = measure.error_frame[1] or error_type
    elif measure.error == "timeout":
        status = "timeout"
        error_type = "timeout"
    elif measure.error is not None:
        status = "error"
        error_type = "http_error" if measure.http_status else "network_error"

    ttft_from_send_ms = None
    if measure.semantic_times:
        ttft_from_send_ms = (measure.semantic_times[0] - starts) * 1000.0
    queue_delay_ms = max(0.0, sent_at_ms - scheduled_at_ms)
    ttft_from_scheduled_ms = (
        None
        if ttft_from_send_ms is None
        else queue_delay_ms + ttft_from_send_ms
    )
    tpot_ms, tpot_source = _tpot_ms(measure)
    itl_ms, itl_truncated = _itl_values(measure)
    itl_summary = _itl_summary(itl_ms)

    return {
        "id": request.id,
        "scheduled_at_ms": scheduled_at_ms,
        "sent_at_ms": sent_at_ms,
        "completed_at_ms": completed_at_ms,
        "queue_delay_ms": queue_delay_ms,
        "ttft_from_send_ms": ttft_from_send_ms,
        "ttft_from_scheduled_ms": ttft_from_scheduled_ms,
        "total_ms": total_ms,
        "e2e_from_send_ms": total_ms,
        "e2e_from_scheduled_ms": queue_delay_ms + total_ms,
        "itl_ms": itl_ms,
        "itl_truncated": itl_truncated,
        "itl": itl_summary,
        "tpot_ms": tpot_ms,
        "tpot_source": tpot_source,
        "semantic_delta_count": len(measure.semantic_times),
        "chunk_count": measure.chunk_count,
        "bad_lines": measure.bad_lines,
        "prompt_tokens": measure.prompt_tokens,
        "output_tokens": measure.output_tokens,
        "cache_read_tokens": measure.cache_read_tokens,
        "status": status,
        "http_status": measure.http_status,
        "error_type": error_type,
        "error": error_message,
        "attempts": attempts,
    }


async def run_repeat(
    workload: ServingWorkload,
    endpoint: str,
    *,
    max_in_flight: int | None = None,
    request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    retries: int = 0,
) -> list[dict]:
    """Run one open-loop repeat; returns raw per-request records."""
    concurrency = max_in_flight or workload.defaults.max_in_flight
    semaphore = asyncio.Semaphore(concurrency)
    results: list[dict] = []

    # Create the client *before* taking t0: synchronous TLS setup would
    # otherwise be charged as queue delay on the first arrivals.
    async with httpx.AsyncClient(timeout=httpx.Timeout(request_timeout_s)) as client:
        t0 = time.perf_counter()

        async def dispatch(request: WorkloadRequest) -> None:
            scheduled_at_ms = float(request.arrival_ms)
            target = t0 + request.arrival_ms / 1000.0
            delay = target - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            async with semaphore:
                sent_at_ms = (time.perf_counter() - t0) * 1000.0
                result = await execute_scheduled_request(
                    client,
                    endpoint,
                    request,
                    workload,
                    t0=t0,
                    scheduled_at_ms=scheduled_at_ms,
                    sent_at_ms=sent_at_ms,
                    timeout_s=request_timeout_s,
                    retries=retries,
                )
                results.append(result)

        await asyncio.gather(*(dispatch(request) for request in workload.requests))

    results.sort(key=lambda record: (record["scheduled_at_ms"], record["id"]))
    return results


# ── metrics ─────────────────────────────────────────────────────────


def _sample_stats(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "p50": latency_percentile(ordered, 0.50),
        "p95": latency_percentile(ordered, 0.95),
        "p99": latency_percentile(ordered, 0.99),
    }


def _sum_optional(values: list[int | None]) -> int | None:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return sum(present)


def compute_run_metrics(records: list[dict], slo: WorkloadSLO | None) -> dict:
    """Aggregate one repeat's raw records (arrival-based SLO, pooled ITL)."""
    n_scheduled = len(records)
    ok_records = [record for record in records if record["status"] == "ok"]
    n_ok = len(ok_records)
    n_error = sum(record["status"] == "error" for record in records)
    n_timeout = sum(record["status"] == "timeout" for record in records)

    ttft_send = [
        record["ttft_from_send_ms"]
        for record in ok_records
        if record["ttft_from_send_ms"] is not None
    ]
    ttft_sched = [
        record["ttft_from_scheduled_ms"]
        for record in ok_records
        if record["ttft_from_scheduled_ms"] is not None
    ]
    e2e_sched = [
        record["e2e_from_scheduled_ms"]
        for record in ok_records
        if record["e2e_from_scheduled_ms"] is not None
    ]
    tpot = [
        record["tpot_ms"]
        for record in ok_records
        if record["tpot_ms"] is not None
    ]
    pooled_itl = [
        interval
        for record in ok_records
        for interval in record.get("itl_ms") or []
    ]

    start = min((record["scheduled_at_ms"] for record in records), default=0.0)
    end = max((record["completed_at_ms"] for record in records), default=start)
    window_seconds = max((end - start) / 1000.0, 0.001)
    any_itl_truncated = any(record.get("itl_truncated") for record in records)

    slo_configured = slo is not None and slo.configured
    good = 0
    if slo_configured:
        for record in records:
            if record["status"] != "ok":
                continue
            if slo.ttft_ms is not None:
                value = record["ttft_from_scheduled_ms"]
                if value is None or value > slo.ttft_ms:
                    continue
            if slo.tpot_ms is not None:
                value = record["tpot_ms"]
                if value is None or value > slo.tpot_ms:
                    continue
            if slo.e2el_ms is not None:
                value = record["e2e_from_scheduled_ms"]
                if value is None or value > slo.e2el_ms:
                    continue
            good += 1

    input_total = _sum_optional(
        [record["prompt_tokens"] for record in ok_records]
    )
    output_total = _sum_optional(
        [record["output_tokens"] for record in ok_records]
    )
    cache_values = [
        record["cache_read_tokens"]
        for record in ok_records
        if record["cache_read_tokens"] is not None
    ]
    cache_read_tokens: Any
    if cache_values:
        cache_read_tokens = sum(cache_values)
    else:
        cache_read_tokens = "unavailable"

    return {
        "n_scheduled": n_scheduled,
        "n_sent": sum(record["sent_at_ms"] is not None for record in records),
        "n_ok": n_ok,
        "n_error": n_error,
        "n_timeout": n_timeout,
        "ttft_from_scheduled_p50_ms": latency_percentile(sorted(ttft_sched), 0.50),
        "ttft_from_scheduled_p95_ms": latency_percentile(sorted(ttft_sched), 0.95),
        "ttft_from_scheduled_p99_ms": latency_percentile(sorted(ttft_sched), 0.99),
        "ttft_from_send_p50_ms": latency_percentile(sorted(ttft_send), 0.50),
        "ttft_from_send_p95_ms": latency_percentile(sorted(ttft_send), 0.95),
        "ttft_from_send_p99_ms": latency_percentile(sorted(ttft_send), 0.99),
        "itl_p50_ms": latency_percentile(sorted(pooled_itl), 0.50),
        "itl_p95_ms": latency_percentile(sorted(pooled_itl), 0.95),
        "itl_p99_ms": latency_percentile(sorted(pooled_itl), 0.99),
        "itl_sample_count": len(pooled_itl),
        "itl_truncated": any_itl_truncated,
        "tpot_p50_ms": latency_percentile(sorted(tpot), 0.50),
        "tpot_p99_ms": latency_percentile(sorted(tpot), 0.99),
        "e2e_from_scheduled_p50_ms": latency_percentile(sorted(e2e_sched), 0.50),
        "e2e_from_scheduled_p95_ms": latency_percentile(sorted(e2e_sched), 0.95),
        "e2e_from_scheduled_p99_ms": latency_percentile(sorted(e2e_sched), 0.99),
        "slo_attainment": (
            (good / n_scheduled) if slo_configured and n_scheduled else None
        ),
        "goodput_req_s": (good / window_seconds) if slo_configured else None,
        "throughput_req_s": n_ok / window_seconds,
        "output_tokens_per_s": (
            (output_total / window_seconds) if output_total is not None else None
        ),
        "total_input_tokens": input_total,
        "total_output_tokens": output_total,
        # Never impute: the per-request token cost is null unless every ok
        # request reported both sides of usage (a fabricated 0 or a partial
        # sum would contradict ``usage_available=false``).
        "tokens_per_completed_request": (
            (input_total + output_total) / n_ok
            if (
                n_ok
                and input_total is not None
                and output_total is not None
                and all(
                    record["prompt_tokens"] is not None
                    and record["output_tokens"] is not None
                    for record in ok_records
                )
            )
            else None
        ),
        "cache_read_tokens": cache_read_tokens,
        "slo_configured": slo_configured,
        "window_seconds": window_seconds,
        "p99_sample_warning": n_ok < 100,
    }


# ── report ──────────────────────────────────────────────────────────


def select_median_run(summaries: list[dict]) -> dict | None:
    """Median by arrival-based TTFT p50, falling back to E2E p50 then run id."""
    if not summaries:
        return None

    def key(summary: dict):
        metrics = summary["metrics"]
        ttft = metrics.get("ttft_from_scheduled_p50_ms")
        e2e = metrics.get("e2e_from_scheduled_p50_ms")
        return (
            ttft if ttft is not None else float("inf"),
            e2e if e2e is not None else float("inf"),
            summary["run_id"],
        )

    return sorted(summaries, key=key)[len(summaries) // 2]


def render_markdown_report(report: dict) -> str:
    workload = report["workload"]
    disclosures = report["disclosures"]
    lines = [
        "# Serving Replay Report",
        "",
        f"- run: `{report['run_id']}`",
        f"- workload: `{workload['name']}` sha256 `{workload.get('sha256') or 'n/a'}`",
        f"- protocol: `{report['protocol_status']}`",
        f"- CPU-only mechanism comparison: {disclosures['cpu_only']}",
        f"- endpoint: {disclosures['endpoint_type']}",
        f"- cache state: {disclosures['cache_state']}",
        f"- metadata headers: {disclosures['metadata_headers']}",
        "",
    ]
    if report["protocol_status"] == "exploratory_warm_cache":
        lines.extend(
            [
                "> **Exploratory warm-cache protocol**: median run, formal SLO "
                "attainment and goodput are intentionally not produced.",
                "",
            ]
        )
    for arm_name, arm in report["arms"].items():
        lines.extend([f"## Arm: {arm_name}", ""])
        lines.append(
            "| repeat | n | ok | error | timeout | TTFT(arrival) p50/p99 ms | "
            "TTFT(service) p50 ms | ITL p50/p99 ms | E2E(arrival) p99 ms | "
            "SLO | goodput req/s | throughput req/s |"
        )
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for summary in arm["repeats"]:
            metrics = summary["metrics"]
            lines.append(
                "| {repeat} | {n} | {ok} | {error} | {timeout} | {ttft_a} | "
                "{ttft_s} | {itl} | {e2e} | {slo} | {goodput} | {throughput} |".format(
                    repeat=summary["repeat"],
                    n=metrics["n_scheduled"],
                    ok=metrics["n_ok"],
                    error=metrics["n_error"],
                    timeout=metrics["n_timeout"],
                    ttft_a=_fmt_pair(
                        metrics["ttft_from_scheduled_p50_ms"],
                        metrics["ttft_from_scheduled_p99_ms"],
                    ),
                    ttft_s=_fmt(metrics["ttft_from_send_p50_ms"]),
                    itl=_fmt_pair(metrics["itl_p50_ms"], metrics["itl_p99_ms"]),
                    e2e=_fmt(metrics["e2e_from_scheduled_p99_ms"]),
                    slo=_fmt_pct(metrics["slo_attainment"]),
                    goodput=_fmt(metrics["goodput_req_s"]),
                    throughput=_fmt(metrics["throughput_req_s"]),
                )
            )
        median = arm.get("median_run")
        if median is not None:
            lines.append("")
            lines.append(f"- median run: `{median['run_id']}`")
            lines.append(
                "- median TTFT(arrival) p50: "
                f"{_fmt(median['metrics']['ttft_from_scheduled_p50_ms'])} ms; "
                "TTFT(service) p50: "
                f"{_fmt(median['metrics']['ttft_from_send_p50_ms'])} ms"
            )
        lines.append("")

    lines.append("## Disclosures")
    lines.append("")
    lines.append(
        "- CPU-only, same-host mechanism comparison; no GPU/kernel/quantization claims."
    )
    lines.append(
        "- `TTFT(arrival)` = queue delay + service TTFT and is the only SLO basis; "
        "`TTFT(service)` is reported separately."
    )
    lines.append(
        f"- p99 is reference-only when n<100: {disclosures['p99_reference_only']}."
    )
    lines.append(
        f"- priming: {disclosures['priming']}; usage available: "
        f"{disclosures['usage_available']}; trace availability: "
        f"{disclosures['trace_availability']} "
        f"({disclosures['trace_note']})."
    )
    if report["protocol_status"] == "exploratory_warm_cache":
        lines.append("- Warm-cache exploratory run: no formal median/SLO/goodput conclusion.")
    return "\n".join(lines) + "\n"


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def _fmt_pair(first: Any, second: Any) -> str:
    return f"{_fmt(first)}/{_fmt(second)}"


def _fmt_pct(value: Any) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _disclosures(
    *,
    workload: ServingWorkload,
    endpoint_type: str,
    freshness_states: list[str],
    protocol_status: str,
    ok_sample_sizes: list[int],
    usage_available: bool,
) -> dict:
    cache_state = "fresh" if all(
        state == "fresh" for state in freshness_states
    ) else ("warm" if "warm" in freshness_states else "unverified")
    return {
        "cpu_only": True,
        "relative_mechanism_comparison": True,
        "endpoint_type": endpoint_type,
        "cache_state": cache_state,
        "freshness_states": freshness_states,
        "protocol_status": protocol_status,
        "metadata_headers": True,
        "priming": False,
        "usage_available": usage_available,
        # The replay driver measures client-side; it neither requires nor
        # reads a serving trace. Disclose that explicitly per tasks/spec.
        "trace_availability": "not_applicable",
        "trace_available": False,
        "trace_note": "replay records client-side timings directly; serving trace not consumed",
        "workload_sha256": workload.sha256,
        "temperature": workload.defaults.temperature,
        "seed": workload.seed,
        "p99_reference_only": any(size < 100 for size in ok_sample_sizes),
    }


# ── orchestration ──────────────────────────────────────────────────


@dataclass(frozen=True)
class ReplaySettings:
    endpoint: str | None = None
    endpoint_command: str | None = None
    repeats: int = 3
    baseline: str | None = None  # None or "serial"
    allow_nonfresh: bool = False
    allow_unverified_freshness: bool = False
    retries: int = 0
    request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S


async def _run_one_repeat(
    workload: ServingWorkload,
    settings: ReplaySettings,
    *,
    run_id: str,
    arm: str,
    repeat_index: int,
    repeats_dir: Path,
    max_in_flight: int,
) -> dict:
    endpoint = settings.endpoint
    endpoint_process: EndpointProcess | None = None
    freshness: FreshnessResult
    if settings.endpoint_command is not None:
        if "{port}" in settings.endpoint_command:
            port = allocate_free_port()
            endpoint = f"http://127.0.0.1:{port}"
        else:
            # Lifecycle for an external endpoint: the port is only used for
            # release waiting, the URL source stays --endpoint.
            from urllib.parse import urlparse

            port = urlparse(endpoint or "").port or 0
        endpoint_process = EndpointProcess(
            command=settings.endpoint_command,
            port=port,
            endpoint=endpoint or "",
        )
        await endpoint_process.__aenter__()
    try:
        assert endpoint is not None
        freshness = await check_freshness(
            endpoint,
            allow_nonfresh=settings.allow_nonfresh,
            allow_unverified=settings.allow_unverified_freshness,
        )
        records = await run_repeat(
            workload,
            endpoint,
            max_in_flight=max_in_flight,
            request_timeout_s=settings.request_timeout_s,
            retries=settings.retries,
        )
    finally:
        if endpoint_process is not None:
            await endpoint_process.stop()

    metrics = compute_run_metrics(records, workload.slo)
    if settings.allow_nonfresh:
        # Exploratory warm-cache runs never publish formal SLO/goodput values,
        # including in the raw per-repeat summary.
        metrics["slo_attainment"] = None
        metrics["goodput_req_s"] = None
    repeat_dir = repeats_dir / f"repeat-{repeat_index}"
    repeat_dir.mkdir(parents=True, exist_ok=True)
    (repeat_dir / "requests.jsonl").write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )
    summary = {
        "run_id": f"{run_id}-{arm}-{repeat_index}",
        "arm": arm,
        "repeat": repeat_index,
        "max_in_flight": max_in_flight,
        "freshness": freshness.freshness,
        "requests_started_before": freshness.requests_started,
        "metrics": metrics,
    }
    (repeat_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary


async def run_serving_benchmark(
    workload: ServingWorkload,
    *,
    runs_dir: str | Path,
    run_id: str,
    settings: ReplaySettings,
) -> dict:
    """Run the scheduled arm and optional serial baseline, then write reports."""
    validate_replay_options(
        endpoint=settings.endpoint,
        endpoint_command=settings.endpoint_command,
        repeats=settings.repeats,
        allow_nonfresh=settings.allow_nonfresh,
    )
    if workload.slo is not None and not workload.slo.configured:
        workload = replace(workload, slo=None)

    arms: list[tuple[str, int]] = [("scheduled", workload.defaults.max_in_flight)]
    if settings.baseline == "serial":
        arms.append(("serial", 1))
    elif settings.baseline not in (None, "none"):
        raise ReplayError("--baseline must be 'serial' or omitted")

    run_dir = Path(runs_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    arm_summaries: dict[str, list[dict]] = {}
    all_freshness: list[str] = []
    for arm_name, concurrency in arms:
        summaries: list[dict] = []
        for repeat_index in range(1, settings.repeats + 1):
            summary = await _run_one_repeat(
                workload,
                settings,
                run_id=run_id,
                arm=arm_name,
                repeat_index=repeat_index,
                repeats_dir=run_dir / arm_name,
                max_in_flight=concurrency,
            )
            summaries.append(summary)
            all_freshness.append(summary["freshness"])
        arm_summaries[arm_name] = summaries

    protocol_status = (
        "exploratory_warm_cache" if settings.allow_nonfresh else "formal"
    )
    if protocol_status == "exploratory_warm_cache":
        # Warm-cache runs are exploratory: never publish formal SLO/goodput
        # conclusions, even inside the per-repeat metrics.
        for summaries in arm_summaries.values():
            for summary in summaries:
                summary["metrics"]["slo_attainment"] = None
                summary["metrics"]["goodput_req_s"] = None
    arms_report: dict[str, dict] = {}
    for arm_name, summaries in arm_summaries.items():
        median = (
            None if protocol_status == "exploratory_warm_cache"
            else select_median_run(summaries)
        )
        arms_report[arm_name] = {
            "repeats": summaries,
            "median_run": median,
            "median_metrics": median["metrics"] if median is not None else None,
        }

    report = {
        "schema": SERVING_REPORT_SCHEMA,
        "run_id": run_id,
        "workload": {
            "name": workload.name,
            "path": str(workload.path) if workload.path else None,
            "sha256": workload.sha256,
            "request_count": len(workload.requests),
            "slo": (
                {
                    "ttft_ms": workload.slo.ttft_ms,
                    "tpot_ms": workload.slo.tpot_ms,
                    "e2el_ms": workload.slo.e2el_ms,
                }
                if workload.slo is not None
                else None
            ),
        },
        "protocol_status": protocol_status,
        "disclosures": _disclosures(
            workload=workload,
            endpoint_type=(
                "command" if settings.endpoint_command else "external"
            ),
            freshness_states=all_freshness,
            protocol_status=protocol_status,
            ok_sample_sizes=[
                summary["metrics"]["n_ok"]
                for summaries in arm_summaries.values()
                for summary in summaries
            ],
            usage_available=any(
                summary["metrics"]["total_output_tokens"] is not None
                for summaries in arm_summaries.values()
                for summary in summaries
            ),
        ),
        "arms": arms_report,
        "comparison": _comparison(arms_report, protocol_status),
    }
    (run_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (run_dir / "report.md").write_text(
        render_markdown_report(report), encoding="utf-8"
    )
    report["report_path"] = str(run_dir)
    return report


def _comparison(arms_report: dict[str, dict], protocol_status: str) -> dict | None:
    scheduled = arms_report.get("scheduled")
    serial = arms_report.get("serial")
    if scheduled is None or serial is None or protocol_status != "formal":
        return None
    scheduled_metrics = scheduled.get("median_metrics")
    serial_metrics = serial.get("median_metrics")
    if scheduled_metrics is None or serial_metrics is None:
        return None
    return {
        "basis": "arrival-based TTFT (queue delay included)",
        "scheduled_ttft_from_scheduled_p50_ms": scheduled_metrics[
            "ttft_from_scheduled_p50_ms"
        ],
        "serial_ttft_from_scheduled_p50_ms": serial_metrics[
            "ttft_from_scheduled_p50_ms"
        ],
        "scheduled_ttft_from_send_p50_ms": scheduled_metrics[
            "ttft_from_send_p50_ms"
        ],
        "serial_ttft_from_send_p50_ms": serial_metrics["ttft_from_send_p50_ms"],
        "scheduled_slo_attainment": scheduled_metrics["slo_attainment"],
        "serial_slo_attainment": serial_metrics["slo_attainment"],
        "scheduled_goodput_req_s": scheduled_metrics["goodput_req_s"],
        "serial_goodput_req_s": serial_metrics["goodput_req_s"],
    }
