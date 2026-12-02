# tests/benchmark/test_serving_replay.py
import contextlib
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import httpx
import pytest

from agent.request_trace import latency_percentile
from benchmarks.serving_replay import (
    EndpointProcess,
    ReplayError,
    ReplaySettings,
    RequestMeasure,
    _tpot_ms,
    allocate_free_port,
    check_freshness,
    compute_run_metrics,
    execute_scheduled_request,
    run_repeat,
    run_serving_benchmark,
    select_median_run,
    validate_replay_options,
    wait_for_health,
    wait_port_released,
)
from benchmarks.serving_workload import (
    ServingWorkload,
    WorkloadSLO,
    export_workloads_from_trace,
    load_serving_workload,
    parse_serving_workload,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "fake_serving_server.py"


@contextlib.contextmanager
def fake_server(*args: str):
    port = allocate_free_port()
    proc = subprocess.Popen(
        [sys.executable, str(FIXTURE), "--port", str(port), *args],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    endpoint = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(endpoint + "/health", timeout=0.5) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("fake server did not become healthy")
        yield endpoint
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _workload(requests: list[dict] | None = None, **overrides) -> ServingWorkload:
    raw = {
        "schema_version": "serving-workload/1",
        "name": "w",
        "seed": 0,
        "defaults": {
            "model": "tiny",
            "stream": True,
            "temperature": 0.0,
            "max_tokens": 8,
            "max_in_flight": 4,
            "include_usage": True,
        },
        "slo": {"ttft_ms": 500, "tpot_ms": 500, "e2el_ms": 5000},
        "requests": requests
        or [
            {
                "id": "r1",
                "arrival_ms": 0,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ],
    }
    raw.update(overrides)
    return parse_serving_workload(raw)


def _record(**overrides) -> dict:
    record = {
        "id": "r1",
        "scheduled_at_ms": 0.0,
        "sent_at_ms": 5.0,
        "completed_at_ms": 100.0,
        "queue_delay_ms": 5.0,
        "ttft_from_send_ms": 20.0,
        "ttft_from_scheduled_ms": 25.0,
        "total_ms": 95.0,
        "e2e_from_send_ms": 95.0,
        "e2e_from_scheduled_ms": 100.0,
        "itl_ms": [10.0, 12.0],
        "itl_truncated": False,
        "itl": {},
        "tpot_ms": 11.0,
        "tpot_source": "usage",
        "semantic_delta_count": 3,
        "chunk_count": 5,
        "bad_lines": 0,
        "prompt_tokens": 10,
        "output_tokens": 3,
        "cache_read_tokens": None,
        "status": "ok",
        "http_status": 200,
        "error_type": None,
        "error": None,
        "attempts": 1,
    }
    record.update(overrides)
    return record


# ── CLI validation ─────────────────────────────────────────────────


def test_validate_replay_options():
    validate_replay_options(
        endpoint="http://x", endpoint_command=None, repeats=1, allow_nonfresh=False
    )
    with pytest.raises(ReplayError):
        validate_replay_options(
            endpoint="http://x", endpoint_command=None, repeats=3, allow_nonfresh=False
        )
    validate_replay_options(
        endpoint="http://x", endpoint_command=None, repeats=3, allow_nonfresh=True
    )
    validate_replay_options(
        endpoint=None,
        endpoint_command="python srv.py --port {port}",
        repeats=3,
        allow_nonfresh=False,
    )
    with pytest.raises(ReplayError):
        validate_replay_options(
            endpoint="http://x",
            endpoint_command="python srv.py --port {port}",
            repeats=1,
            allow_nonfresh=False,
        )
    with pytest.raises(ReplayError):
        validate_replay_options(
            endpoint=None, endpoint_command="python srv.py", repeats=1, allow_nonfresh=False
        )
    for repeats in (0, 4):
        with pytest.raises(ReplayError):
            validate_replay_options(
                endpoint="http://x", endpoint_command=None, repeats=repeats,
                allow_nonfresh=False,
            )


# ── freshness ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_freshness_branches():
    with fake_server() as endpoint:
        assert (await check_freshness(endpoint)).freshness == "fresh"
    # NanoServe nests the counter under ``metrics``.
    with fake_server("--stats-shape", "nested") as endpoint:
        assert (await check_freshness(endpoint)).freshness == "fresh"
    with fake_server("--stats-mode", "warm") as endpoint:
        with pytest.raises(ReplayError):
            await check_freshness(endpoint)
        assert (await check_freshness(endpoint, allow_nonfresh=True)).freshness == "warm"
    with fake_server("--stats-mode", "401") as endpoint:
        with pytest.raises(ReplayError):
            await check_freshness(endpoint, allow_unverified=True)
    with fake_server("--stats-mode", "500") as endpoint:
        with pytest.raises(ReplayError):
            await check_freshness(endpoint, allow_unverified=True)
    with fake_server("--stats-mode", "404") as endpoint:
        with pytest.raises(ReplayError):
            await check_freshness(endpoint)
        assert (
            await check_freshness(endpoint, allow_unverified=True)
        ).freshness == "unverified"
    unused = f"http://127.0.0.1:{allocate_free_port()}"
    with pytest.raises(ReplayError):
        await check_freshness(unused)
    assert (
        await check_freshness(unused, allow_unverified=True)
    ).freshness == "unverified"


# ── measurement correctness / open loop ────────────────────────────


@pytest.mark.asyncio
async def test_injected_latency_measurement_within_tolerance():
    # Reuse one keep-alive connection: the first connection setup is client
    # overhead, not the endpoint's injected server delay.
    with fake_server("--ttft-ms", "1000", "--itl-ms", "100", "--tokens", "3") as endpoint:
        workload = _workload()
        request = workload.requests[0]
        async with httpx.AsyncClient(timeout=10.0) as client:
            await execute_scheduled_request(
                client, endpoint, request, workload,
                t0=time.perf_counter(), scheduled_at_ms=0.0, sent_at_ms=0.0,
            )
            measurements = []
            for _ in range(3):
                t0 = time.perf_counter()
                measurements.append(
                    await execute_scheduled_request(
                        client, endpoint, request, workload,
                        t0=t0, scheduled_at_ms=0.0, sent_at_ms=0.0,
                    )
                )
    tolerance = max(25.0, 0.10 * 1000.0)
    assert {record["status"] for record in measurements} == {"ok"}
    assert all(record["ttft_from_send_ms"] >= 100.0 for record in measurements)
    ttft_median = sorted(
        record["ttft_from_send_ms"] for record in measurements
    )[1]
    itl_median = sorted(record["itl"]["p50_ms"] for record in measurements)[1]
    assert abs(ttft_median - 1000.0) <= tolerance
    assert abs(itl_median - 100.0) <= 25.0
    record = measurements[-1]
    assert record["semantic_delta_count"] == 3
    assert record["prompt_tokens"] == 11
    assert record["output_tokens"] == 3
    assert record["cache_read_tokens"] == 5
    for key in (
        "scheduled_at_ms", "sent_at_ms", "queue_delay_ms",
        "ttft_from_scheduled_ms", "itl_ms", "tpot_ms", "total_ms",
        "e2e_from_scheduled_ms", "chunk_count", "semantic_delta_count",
        "status", "http_status", "error",
    ):
        assert key in record


@pytest.mark.asyncio
async def test_open_loop_second_arrival_not_blocked_by_slow_first():
    with fake_server("--ttft-ms", "300", "--tokens", "1") as endpoint:
        workload = _workload(
            [
                {"id": "first", "arrival_ms": 0,
                 "messages": [{"role": "user", "content": "a"}]},
                {"id": "second", "arrival_ms": 10,
                 "messages": [{"role": "user", "content": "b"}]},
            ]
        )
        records = await run_repeat(workload, endpoint, max_in_flight=4)
    by_id = {record["id"]: record for record in records}
    assert by_id["second"]["sent_at_ms"] < 150.0
    assert by_id["second"]["queue_delay_ms"] < 100.0


@pytest.mark.asyncio
async def test_error_frame_and_http_error_are_not_ok():
    with fake_server("--mode", "error-frame") as endpoint:
        records = await run_repeat(_workload(), endpoint)
    assert records[0]["status"] == "error"
    assert records[0]["error_type"] == "server_error"
    with fake_server("--mode", "http500") as endpoint:
        records = await run_repeat(_workload(), endpoint)
    assert records[0]["status"] == "error"
    assert records[0]["http_status"] == 500


@pytest.mark.asyncio
async def test_bad_sse_lines_are_skipped_and_counted():
    with fake_server("--mode", "bad-sse", "--tokens", "2") as endpoint:
        records = await run_repeat(_workload(), endpoint)
    assert records[0]["status"] == "ok"
    assert records[0]["bad_lines"] == 1
    assert records[0]["semantic_delta_count"] == 2


@pytest.mark.asyncio
async def test_endpoint_command_exit_before_health_fails_cleanly():
    from benchmarks.serving_replay import EndpointProcess

    port = allocate_free_port()
    process = EndpointProcess(
        command=f"{sys.executable} -c \"import sys; sys.exit(3)\" --port {{port}}",
        port=port,
        endpoint=f"http://127.0.0.1:{port}",
    )
    with pytest.raises(ReplayError):
        await process.__aenter__()


@pytest.mark.asyncio
async def test_timeout_is_recorded_and_continues():
    with fake_server("--ttft-ms", "3000", "--tokens", "1") as endpoint:
        workload = _workload(
            [
                {"id": "slow", "arrival_ms": 0,
                 "messages": [{"role": "user", "content": "a"}]},
                {"id": "fast", "arrival_ms": 200,
                 "messages": [{"role": "user", "content": "b"}]},
            ]
        )
        # Both requests hit the same slow server; use a very short timeout so
        # both are recorded as timeouts and the repeat still finishes.
        records = await run_repeat(
            workload, endpoint, max_in_flight=2, request_timeout_s=0.2
        )
    assert {record["status"] for record in records} == {"timeout"}


# ── metrics / median / report ─────────────────────────────────────


def test_pooled_itl_matches_direct_pooling():
    records = [
        _record(id="a", itl_ms=[10.0] * 5),
        _record(id="b", itl_ms=[50.0] * 20),
    ]
    metrics = compute_run_metrics(records, WorkloadSLO(ttft_ms=1000))
    pooled = sorted([10.0] * 5 + [50.0] * 20)
    assert metrics["itl_p50_ms"] == latency_percentile(pooled, 0.50)
    assert metrics["itl_p95_ms"] == latency_percentile(pooled, 0.95)
    assert metrics["itl_p99_ms"] == latency_percentile(pooled, 0.99)
    assert metrics["itl_sample_count"] == 25


def test_no_slo_gives_null_attainment_and_goodput_plus_throughput():
    metrics = compute_run_metrics([_record()], None)
    assert metrics["slo_attainment"] is None
    assert metrics["goodput_req_s"] is None
    assert metrics["throughput_req_s"] > 0


def test_unavailable_measurement_and_errors_count_against_slo():
    records = [
        _record(id="ok", ttft_from_scheduled_ms=None),
        _record(id="err", status="error"),
        _record(id="timeout", status="timeout"),
        _record(id="good", ttft_from_scheduled_ms=10.0),
    ]
    metrics = compute_run_metrics(records, WorkloadSLO(ttft_ms=100))
    assert metrics["n_scheduled"] == 4
    assert metrics["slo_attainment"] == pytest.approx(0.25)
    assert metrics["goodput_req_s"] is not None


def test_serial_queue_delay_enters_arrival_based_slo():
    # Same service TTFT, but the serial arm queues; arrival-based SLO must
    # reflect the queue instead of reporting a fake 100%.
    serial = [
        _record(id="a", queue_delay_ms=0.0, ttft_from_send_ms=50.0,
                ttft_from_scheduled_ms=50.0),
        _record(id="b", queue_delay_ms=5000.0, ttft_from_send_ms=50.0,
                ttft_from_scheduled_ms=5050.0),
    ]
    metrics = compute_run_metrics(serial, WorkloadSLO(ttft_ms=500))
    assert metrics["ttft_from_send_p50_ms"] == 50.0
    assert metrics["slo_attainment"] == 0.5


def test_median_selection_falls_back_to_e2e_then_run_id():
    summaries = [
        {"run_id": "a", "metrics": {"ttft_from_scheduled_p50_ms": None,
                                    "e2e_from_scheduled_p50_ms": 300.0}},
        {"run_id": "b", "metrics": {"ttft_from_scheduled_p50_ms": None,
                                    "e2e_from_scheduled_p50_ms": 100.0}},
        {"run_id": "c", "metrics": {"ttft_from_scheduled_p50_ms": None,
                                    "e2e_from_scheduled_p50_ms": 200.0}},
    ]
    assert select_median_run(summaries)["run_id"] == "c"


# ── endpoint lifecycle / reports / CLI ─────────────────────────────


@pytest.mark.asyncio
async def test_endpoint_command_fresh_repeats_and_report(tmp_path):
    command = f"{sys.executable} {FIXTURE} --port {{port}} --tokens 2"
    workload = _workload()
    report = await run_serving_benchmark(
        workload,
        runs_dir=tmp_path / "runs",
        run_id="r1",
        settings=ReplaySettings(
            endpoint_command=command,
            repeats=2,
            baseline="serial",
            request_timeout_s=10.0,
        ),
    )
    assert report["protocol_status"] == "formal"
    assert report["disclosures"]["cpu_only"] is True
    assert report["disclosures"]["cache_state"] == "fresh"
    assert report["disclosures"]["trace_availability"] == "not_applicable"
    assert report["disclosures"]["p99_reference_only"] is True
    assert report["arms"]["scheduled"]["median_run"] is not None
    assert report["arms"]["serial"]["median_run"] is not None
    assert report["comparison"] is not None
    run_dir = tmp_path / "runs" / "r1"
    assert (run_dir / "report.json").exists()
    assert "Serving Replay Report" in (run_dir / "report.md").read_text(encoding="utf-8")
    for arm in ("scheduled", "serial"):
        for repeat in (1, 2):
            repeat_dir = run_dir / arm / f"repeat-{repeat}"
            assert (repeat_dir / "requests.jsonl").exists()
            assert (repeat_dir / "summary.json").exists()
    assert len(list((run_dir / "scheduled").glob("repeat-*"))) == 2


@pytest.mark.asyncio
async def test_allow_nonfresh_is_exploratory_and_has_no_median(tmp_path):
    with fake_server() as endpoint:
        report = await run_serving_benchmark(
            _workload(),
            runs_dir=tmp_path / "runs",
            run_id="warm",
            settings=ReplaySettings(
                endpoint=endpoint,
                repeats=2,
                allow_nonfresh=True,
                allow_unverified_freshness=True,
                request_timeout_s=10.0,
            ),
        )
    assert report["protocol_status"] == "exploratory_warm_cache"
    assert report["arms"]["scheduled"]["median_run"] is None
    freshness = set()
    for summary in report["arms"]["scheduled"]["repeats"]:
        freshness.add(summary["freshness"])
        assert summary["metrics"]["slo_attainment"] is None
        assert summary["metrics"]["goodput_req_s"] is None
    assert freshness == {"fresh", "warm"}


@pytest.mark.asyncio
async def test_exported_shape_workload_runs_against_fake_endpoint(tmp_path):
    trace_path = tmp_path / "serving_trace.jsonl"
    trace_path.write_text(
        "\n".join(
            json.dumps(
                {
                    "schema": "serving-trace/1",
                    "request_id": f"req-{i}",
                    "session_id": "s",
                    "started_at_ms": 1000 + i * 10,
                    "prompt_tokens": 20,
                    "output_tokens": 2,
                    "prefix_epoch": None,
                    "priority": None,
                }
            )
            for i in range(3)
        )
        + "\n",
        encoding="utf-8",
    )
    manifest = export_workloads_from_trace(trace_path, tmp_path / "out", name="shape")
    workload = load_serving_workload(tmp_path / "out" / manifest["parts"][0]["file"])
    with fake_server("--tokens", "2") as endpoint:
        records = await run_repeat(workload, endpoint)
    assert len(records) == 3
    assert {record["status"] for record in records} == {"ok"}


def test_cli_rejects_nonfresh_external_repeats(tmp_path):
    from typer.testing import CliRunner

    from agent.main import app

    workload = tmp_path / "w.json"
    workload.write_text(
        json.dumps(
            {
                "schema_version": "serving-workload/1",
                "name": "w",
                "seed": 0,
                "defaults": {"model": "tiny"},
                "requests": [
                    {"id": "r", "arrival_ms": 0,
                     "messages": [{"role": "user", "content": "x"}]}
                ],
            }
        ),
        encoding="utf-8",
    )
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["benchmark-serving", "--workload", str(workload),
         "--endpoint", "http://127.0.0.1:1", "--repeats", "3"],
    )
    assert result.exit_code == 1
    assert "allow-nonfresh" in result.output


def test_cli_from_trace_exports_shards(tmp_path):
    from typer.testing import CliRunner

    from agent.main import app

    trace_path = tmp_path / "t.jsonl"
    trace_path.write_text(
        json.dumps(
            {
                "schema": "serving-trace/1",
                "request_id": "r",
                "started_at_ms": 0,
                "prompt_tokens": 1,
                "output_tokens": 1,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["benchmark-serving", "--from-trace", str(trace_path),
         "--workload-out", str(tmp_path / "out"), "--workload-name", "cli"],
    )
    assert result.exit_code == 0
    assert (tmp_path / "out" / "cli.manifest.json").exists()


def test_lifecycle_command_without_port_allows_fresh_repeats():
    # A fixed-port external endpoint restarted by a lifecycle command per
    # repeat is a fresh protocol; it must not be rejected or downgraded.
    validate_replay_options(
        endpoint="http://127.0.0.1:8000",
        endpoint_command="python restart_server.py",
        repeats=3,
        allow_nonfresh=False,
    )


def test_usage_unavailable_tokens_per_request_is_null_not_zero():
    record = _record(prompt_tokens=None, output_tokens=None)
    metrics = compute_run_metrics([record], None)
    assert metrics["total_input_tokens"] is None
    assert metrics["total_output_tokens"] is None
    assert metrics["tokens_per_completed_request"] is None


def test_partial_usage_totals_do_not_impute_zero():
    records = [
        _record(id="a", prompt_tokens=10, output_tokens=None),
        _record(id="b", prompt_tokens=None, output_tokens=2),
    ]
    metrics = compute_run_metrics(records, None)
    assert metrics["total_input_tokens"] == 10
    assert metrics["total_output_tokens"] == 2
    assert metrics["tokens_per_completed_request"] is None


def test_tpot_null_when_usage_reports_one_output_token():
    measure = RequestMeasure(
        semantic_times=[0.0, 0.1, 0.2],
        output_tokens=1,
    )
    value, source = _tpot_ms(measure)
    assert value is None
    assert source == "unavailable"

    delta_measure = RequestMeasure(semantic_times=[0.0, 0.1, 0.2])
    value, source = _tpot_ms(delta_measure)
    assert value is not None
    assert source == "delta_count"


@pytest.mark.asyncio
async def test_health_timeout_and_port_release():
    unused = f"http://127.0.0.1:{allocate_free_port()}"
    with pytest.raises(ReplayError):
        await wait_for_health(unused, timeout_s=0.2)

    port = allocate_free_port()
    process = EndpointProcess(
        command=f"{sys.executable} {FIXTURE} --port {{port}}",
        port=port,
        endpoint=f"http://127.0.0.1:{port}",
    )
    await process.__aenter__()
    await process.stop()
    assert wait_port_released(port, timeout_s=2.0) is True


@pytest.mark.asyncio
async def test_invalid_baseline_rejected_before_network(tmp_path):
    with pytest.raises(ReplayError):
        await run_serving_benchmark(
            _workload(),
            runs_dir=tmp_path / "runs",
            run_id="bad-baseline",
            settings=ReplaySettings(
                endpoint="http://127.0.0.1:1", repeats=1, baseline="bogus"
            ),
        )


def test_cli_from_trace_allow_large_workload(tmp_path):
    from typer.testing import CliRunner

    from agent.main import app

    trace_path = tmp_path / "t.jsonl"
    trace_path.write_text(
        "\n".join(
            json.dumps(
                {
                    "schema": "serving-trace/1",
                    "request_id": f"r{i}",
                    "started_at_ms": i * 10,
                    "prompt_tokens": 5,
                    "output_tokens": 2,
                }
            )
            for i in range(33)
        )
        + "\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        app,
        [
            "benchmark-serving",
            "--from-trace",
            str(trace_path),
            "--workload-out",
            str(tmp_path / "out"),
            "--workload-name",
            "big",
            "--allow-large-workload",
        ],
    )
    assert result.exit_code == 0
    manifest = json.loads(
        (tmp_path / "out" / "big.manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["part_count"] == 1
    assert manifest["total_request_count"] == 33
