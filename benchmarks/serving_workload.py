"""``serving-workload/1`` schema, loader and trace -> shape export.

The workload is deliberately chat-only: NanoServe's ``ChatMessage`` only has
``role`` + ``content`` and does not support tools. A tool workload is rejected
explicitly instead of being silently degraded. The export path produces
deterministic filler prompts from trace token lengths; it is a *shape* replay,
never an exact payload replay.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SERVING_WORKLOAD_SCHEMA = "serving-workload/1"
SERVING_TRACE_SCHEMA = "serving-trace/1"
SERVING_WORKLOAD_MANIFEST_SCHEMA = "serving-workload-manifest/1"

MAX_WORKLOAD_FILE_BYTES = 1_000_000
MAX_REQUESTS = 32
MAX_REQUESTS_LARGE = 64
MAX_MESSAGE_BYTES = 8192
MAX_OUTPUT_TOKENS = 64
MAX_IN_FLIGHT = 16
MIN_IN_FLIGHT = 1
DEFAULT_EXPORT_PROMPT_BYTES = 1024

_MAX_ID_LEN = 128
_PREFIX_GROUP_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
_ALLOWED_ROLES = {"system", "user", "assistant"}
_FORBIDDEN_TOOL_KEYS = {"tools", "tool_calls", "tool_choice"}

_TOP_LEVEL_KEYS = {
    "schema_version", "name", "seed", "defaults", "requests", "slo",
    "generated_from_trace", "source_trace_schema", "metadata",
}
_DEFAULT_KEYS = {
    "model", "stream", "temperature", "max_tokens", "max_in_flight",
    "include_usage",
}
_REQUEST_KEYS = {
    "id", "arrival_ms", "messages", "max_tokens", "seed",
    "session_id", "prefix_group", "prefix_epoch", "workflow_id", "node_id",
    "priority", "deadline_ms", "length_truncated", "metadata",
}
_MESSAGE_KEYS = {"role", "content"}


class WorkloadError(ValueError):
    """Explicit workload validation failure (never a silent degradation)."""


@dataclass(frozen=True)
class WorkloadDefaults:
    model: str
    stream: bool = True
    temperature: float = 0.0
    max_tokens: int = 64
    max_in_flight: int = 8
    include_usage: bool = True


@dataclass(frozen=True)
class WorkloadSLO:
    ttft_ms: int | None = None
    tpot_ms: int | None = None
    e2el_ms: int | None = None

    @property
    def configured(self) -> bool:
        return any(
            value is not None
            for value in (self.ttft_ms, self.tpot_ms, self.e2el_ms)
        )


@dataclass(frozen=True)
class WorkloadRequest:
    id: str
    arrival_ms: int
    messages: list[dict]
    max_tokens: int
    seed: int | None = None
    session_id: str | None = None
    prefix_group: str | None = None
    prefix_epoch: int | None = None
    workflow_id: str | None = None
    node_id: str | None = None
    priority: int | None = None
    deadline_ms: int | None = None
    length_truncated: bool = False
    metadata: dict = field(default_factory=dict)

    @property
    def prompt_bytes(self) -> int:
        return sum(
            len(str(message.get("content", "")).encode("utf-8"))
            for message in self.messages
        )


@dataclass(frozen=True)
class ServingWorkload:
    schema_version: str
    name: str
    seed: int
    defaults: WorkloadDefaults
    requests: list[WorkloadRequest]
    slo: WorkloadSLO | None = None
    generated_from_trace: bool = False
    source_trace_schema: str | None = None
    metadata: dict = field(default_factory=dict)
    path: Path | None = None
    sha256: str | None = None


# ── validation helpers ──────────────────────────────────────────────


def _reject_unknown(mapping: dict, allowed: set[str], where: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise WorkloadError(f"{where}: unknown field(s): {', '.join(unknown)}")


def _reject_tool_fields(value: Any, where: str) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in _FORBIDDEN_TOOL_KEYS:
                raise WorkloadError(
                    f"{where}.{key}: tools/tool_calls/tool_choice are not "
                    "supported by the chat-only replay workload (NanoServe "
                    "ChatMessage has no tool support)"
                )
            _reject_tool_fields(child, f"{where}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_tool_fields(child, f"{where}[{index}]")


def _require_mapping(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise WorkloadError(f"{where}: must be an object")
    return value


def _require_int(value: Any, where: str, *, minimum: int | None = None,
                 maximum: int | None = None) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise WorkloadError(f"{where}: must be an integer")
    if minimum is not None and value < minimum:
        raise WorkloadError(f"{where}: must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise WorkloadError(f"{where}: must be <= {maximum}")
    return value


def _optional_int(value: Any, where: str, *, minimum: int | None = None,
                  maximum: int | None = None) -> int | None:
    if value is None:
        return None
    return _require_int(value, where, minimum=minimum, maximum=maximum)


def _require_ascii(value: Any, where: str, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        raise WorkloadError(f"{where}: must be a string")
    text = value.strip()
    if not text:
        raise WorkloadError(f"{where}: must be non-empty")
    if len(text) > _MAX_ID_LEN:
        raise WorkloadError(f"{where}: must be <= {_MAX_ID_LEN} characters")
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in text):
        raise WorkloadError(f"{where}: must be printable ASCII without control characters")
    return text


def _optional_ascii(value: Any, where: str) -> str | None:
    if value is None:
        return None
    return _require_ascii(value, where, nullable=True)


# ── loader ──────────────────────────────────────────────────────────


def load_serving_workload(
    path: str | Path,
    *,
    allow_large: bool = False,
) -> ServingWorkload:
    """Load and strictly validate a ``serving-workload/1`` file."""
    path = Path(path)
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise WorkloadError(f"{path}: cannot read workload: {exc}") from exc
    if len(raw_bytes) > MAX_WORKLOAD_FILE_BYTES:
        raise WorkloadError(
            f"{path}: workload file exceeds {MAX_WORKLOAD_FILE_BYTES} bytes"
        )
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkloadError(f"{path}: invalid JSON workload: {exc}") from exc
    return parse_serving_workload(
        raw, allow_large=allow_large, path=path,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def parse_serving_workload(
    raw: Any,
    *,
    allow_large: bool = False,
    path: Path | None = None,
    sha256: str | None = None,
) -> ServingWorkload:
    mapping = _require_mapping(raw, "workload")
    _reject_unknown(mapping, _TOP_LEVEL_KEYS, "workload")
    _reject_tool_fields(mapping, "workload")

    schema_version = mapping.get("schema_version")
    if schema_version != SERVING_WORKLOAD_SCHEMA:
        raise WorkloadError(
            f"workload.schema_version: expected {SERVING_WORKLOAD_SCHEMA!r}, "
            f"got {schema_version!r}"
        )
    name = _require_ascii(mapping.get("name"), "workload.name")
    seed = _require_int(mapping.get("seed"), "workload.seed")
    generated_from_trace = mapping.get("generated_from_trace", False)
    if not isinstance(generated_from_trace, bool):
        raise WorkloadError("workload.generated_from_trace: must be a boolean")
    source_trace_schema = mapping.get("source_trace_schema")
    if source_trace_schema is not None and not isinstance(source_trace_schema, str):
        raise WorkloadError("workload.source_trace_schema: must be a string or null")
    metadata = mapping.get("metadata", {})
    if not isinstance(metadata, dict):
        raise WorkloadError("workload.metadata: must be an object")

    defaults = _parse_defaults(_require_mapping(mapping.get("defaults"), "workload.defaults"))
    slo = _parse_slo(mapping.get("slo"))

    requests_raw = mapping.get("requests")
    if not isinstance(requests_raw, list) or not requests_raw:
        raise WorkloadError("workload.requests: must be a non-empty array")
    cap = MAX_REQUESTS_LARGE if allow_large else MAX_REQUESTS
    if len(requests_raw) > cap:
        raise WorkloadError(
            f"workload.requests: {len(requests_raw)} requests exceeds the "
            f"limit of {cap} (use --allow-large-workload for up to "
            f"{MAX_REQUESTS_LARGE})"
        )

    requests: list[WorkloadRequest] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(requests_raw):
        request = _parse_request(item, index, defaults)
        if request.id in seen_ids:
            raise WorkloadError(f"workload.requests[{index}].id: duplicate id {request.id!r}")
        seen_ids.add(request.id)
        requests.append(request)

    requests.sort(key=lambda request: (request.arrival_ms, request.id))
    return ServingWorkload(
        schema_version=SERVING_WORKLOAD_SCHEMA,
        name=name,
        seed=seed,
        defaults=defaults,
        requests=requests,
        slo=slo,
        generated_from_trace=generated_from_trace,
        source_trace_schema=source_trace_schema,
        metadata=metadata,
        path=path,
        sha256=sha256,
    )


def _parse_defaults(mapping: dict) -> WorkloadDefaults:
    _reject_unknown(mapping, _DEFAULT_KEYS, "workload.defaults")
    model = _require_ascii(mapping.get("model"), "workload.defaults.model")
    stream = mapping.get("stream", True)
    if not isinstance(stream, bool):
        raise WorkloadError("workload.defaults.stream: must be a boolean")
    if not stream:
        raise WorkloadError(
            "workload.defaults.stream: non-streaming replay is not supported "
            "(serving-workload/1 requires stream=true)"
        )
    temperature = mapping.get("temperature", 0.0)
    if not isinstance(temperature, (int, float)) or isinstance(temperature, bool):
        raise WorkloadError("workload.defaults.temperature: must be a number")
    max_tokens = _require_int(
        mapping.get("max_tokens", 64), "workload.defaults.max_tokens",
        minimum=1, maximum=MAX_OUTPUT_TOKENS,
    )
    max_in_flight = _require_int(
        mapping.get("max_in_flight", 8), "workload.defaults.max_in_flight",
        minimum=MIN_IN_FLIGHT, maximum=MAX_IN_FLIGHT,
    )
    include_usage = mapping.get("include_usage", True)
    if not isinstance(include_usage, bool):
        raise WorkloadError("workload.defaults.include_usage: must be a boolean")
    return WorkloadDefaults(
        model=model,
        stream=True,
        temperature=float(temperature),
        max_tokens=max_tokens,
        max_in_flight=max_in_flight,
        include_usage=include_usage,
    )


def _parse_slo(raw: Any) -> WorkloadSLO | None:
    if raw is None:
        return None
    mapping = _require_mapping(raw, "workload.slo")
    allowed = {"ttft_ms", "tpot_ms", "e2el_ms"}
    _reject_unknown(mapping, allowed, "workload.slo")
    return WorkloadSLO(
        ttft_ms=_optional_int(mapping.get("ttft_ms"), "workload.slo.ttft_ms", minimum=1),
        tpot_ms=_optional_int(mapping.get("tpot_ms"), "workload.slo.tpot_ms", minimum=1),
        e2el_ms=_optional_int(mapping.get("e2el_ms"), "workload.slo.e2el_ms", minimum=1),
    )


def _parse_request(raw: Any, index: int, defaults: WorkloadDefaults) -> WorkloadRequest:
    where = f"workload.requests[{index}]"
    mapping = _require_mapping(raw, where)
    _reject_unknown(mapping, _REQUEST_KEYS, where)

    request_id = _require_ascii(mapping.get("id"), f"{where}.id")
    arrival_ms = _require_int(mapping.get("arrival_ms"), f"{where}.arrival_ms", minimum=0)

    messages_raw = mapping.get("messages")
    if not isinstance(messages_raw, list) or not messages_raw:
        raise WorkloadError(f"{where}.messages: must be a non-empty array")
    messages: list[dict] = []
    total_bytes = 0
    for message_index, message_raw in enumerate(messages_raw):
        message_where = f"{where}.messages[{message_index}]"
        message = _require_mapping(message_raw, message_where)
        _reject_unknown(message, _MESSAGE_KEYS, message_where)
        role = message.get("role")
        if role == "tool":
            raise WorkloadError(
                f"{message_where}.role: role='tool' is not supported by the "
                "chat-only replay workload (NanoServe ChatMessage has no tool "
                "messages)"
            )
        if role not in _ALLOWED_ROLES:
            raise WorkloadError(f"{message_where}.role: must be system, user or assistant")
        content = message.get("content")
        if not isinstance(content, str):
            raise WorkloadError(
                f"{message_where}.content: must be a string (non-string content "
                "is not supported)"
            )
        total_bytes += len(content.encode("utf-8"))
        messages.append({"role": role, "content": content})
    if total_bytes > MAX_MESSAGE_BYTES:
        raise WorkloadError(
            f"{where}.messages: total prompt bytes {total_bytes} exceeds "
            f"{MAX_MESSAGE_BYTES}"
        )

    max_tokens = _require_int(
        mapping.get("max_tokens", defaults.max_tokens), f"{where}.max_tokens",
        minimum=1, maximum=MAX_OUTPUT_TOKENS,
    )
    seed = _optional_int(mapping.get("seed"), f"{where}.seed")
    session_id = _optional_ascii(mapping.get("session_id"), f"{where}.session_id")
    workflow_id = _optional_ascii(mapping.get("workflow_id"), f"{where}.workflow_id")
    node_id = _optional_ascii(mapping.get("node_id"), f"{where}.node_id")
    prefix_group = mapping.get("prefix_group")
    if prefix_group is not None:
        if not isinstance(prefix_group, str) or not _PREFIX_GROUP_PATTERN.fullmatch(prefix_group):
            raise WorkloadError(
                f"{where}.prefix_group: must match ^sha256:[0-9a-f]{{64}}$"
            )
    prefix_epoch = _optional_int(
        mapping.get("prefix_epoch"), f"{where}.prefix_epoch", minimum=0
    )
    priority = _optional_int(
        mapping.get("priority"), f"{where}.priority",
        minimum=_INT32_MIN, maximum=_INT32_MAX,
    )
    deadline_ms = _optional_int(
        mapping.get("deadline_ms"), f"{where}.deadline_ms", minimum=0
    )
    length_truncated = mapping.get("length_truncated", False)
    if not isinstance(length_truncated, bool):
        raise WorkloadError(f"{where}.length_truncated: must be a boolean")
    metadata = mapping.get("metadata", {})
    if not isinstance(metadata, dict):
        raise WorkloadError(f"{where}.metadata: must be an object")

    return WorkloadRequest(
        id=request_id,
        arrival_ms=arrival_ms,
        messages=messages,
        max_tokens=max_tokens,
        seed=seed,
        session_id=session_id,
        prefix_group=prefix_group,
        prefix_epoch=prefix_epoch,
        workflow_id=workflow_id,
        node_id=node_id,
        priority=priority,
        deadline_ms=deadline_ms,
        length_truncated=length_truncated,
        metadata=metadata,
    )


# ── trace -> shape export (sharded) ─────────────────────────────────


def _trace_requests(trace_path: Path) -> list[dict]:
    records: list[dict] = []
    for line_number, line in enumerate(
        trace_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise WorkloadError(
                f"{trace_path}:{line_number}: invalid serving-trace JSON: {exc}"
            ) from exc
        if not isinstance(record, dict):
            raise WorkloadError(f"{trace_path}:{line_number}: trace record must be an object")
        if record.get("schema") != SERVING_TRACE_SCHEMA:
            raise WorkloadError(
                f"{trace_path}:{line_number}: expected schema {SERVING_TRACE_SCHEMA!r}"
            )
        records.append(record)
    if not records:
        raise WorkloadError(f"{trace_path}: trace contains no serving-trace/1 records")
    records.sort(
        key=lambda record: (
            record.get("started_at_ms") if isinstance(record.get("started_at_ms"), int) else 0,
            str(record.get("request_id") or ""),
        )
    )
    return records


def _filler_prompt(
    prompt_tokens: int, prompt_cap: int
) -> str:
    byte_count = max(1, min(prompt_tokens, prompt_cap))
    return "x" * byte_count


def export_workloads_from_trace(
    trace_path: str | Path,
    output_dir: str | Path,
    *,
    name: str = "serving-trace-shape",
    allow_large: bool = False,
) -> dict:
    """Export one or more workload shards plus a manifest from a trace.

    Returns the manifest dict. Each shard is independently loadable by
    :func:`load_serving_workload`; arrival offsets are rebased to the shard's
    first request (``part_start_offset_ms`` preserves the global offset).
    """
    trace_path = Path(trace_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    records = _trace_requests(trace_path)
    part_size = MAX_REQUESTS_LARGE if allow_large else MAX_REQUESTS
    prompt_cap = MAX_MESSAGE_BYTES if allow_large else DEFAULT_EXPORT_PROMPT_BYTES
    output_cap = MAX_OUTPUT_TOKENS
    trace_base = records[0].get("started_at_ms") or 0

    parts = [records[i:i + part_size] for i in range(0, len(records), part_size)]
    part_metadata: list[dict] = []
    for part_index, part_records in enumerate(parts, start=1):
        part_first = part_records[0].get("started_at_ms") or trace_base
        requests: list[dict] = []
        for record in part_records:
            prompt_tokens = record.get("prompt_tokens")
            output_tokens = record.get("output_tokens")
            prompt_tokens = prompt_tokens if isinstance(prompt_tokens, int) else 0
            output_tokens = output_tokens if isinstance(output_tokens, int) else None
            requested_max = output_tokens if output_tokens is not None and output_tokens > 0 else output_cap
            max_tokens = max(1, min(requested_max, output_cap))
            length_truncated = (
                prompt_tokens > prompt_cap
                or (output_tokens is not None and output_tokens > output_cap)
            )
            request_metadata: dict = {}
            if prompt_tokens:
                request_metadata["original_prompt_tokens"] = prompt_tokens
            if output_tokens is not None:
                request_metadata["original_output_tokens"] = output_tokens
            tool_call_count = record.get("tool_call_count")
            if isinstance(tool_call_count, int) and tool_call_count:
                request_metadata["tool_call_count"] = tool_call_count
            tool_args_bytes = record.get("tool_args_bytes")
            if isinstance(tool_args_bytes, int) and tool_args_bytes:
                request_metadata["tool_args_bytes"] = tool_args_bytes
            # Attribution only: the source trace's run identity stays in
            # ``metadata`` and never becomes a replay header (the replay
            # serving session is the separate ``session_id`` field above).
            trace_session_id = record.get("session_id")
            if isinstance(trace_session_id, str) and trace_session_id:
                request_metadata["trace_session_id"] = trace_session_id
            trace_run_id = record.get("run_id")
            if isinstance(trace_run_id, str) and trace_run_id:
                request_metadata["trace_run_id"] = trace_run_id
            started = record.get("started_at_ms")
            arrival_ms = (
                started - part_first
                if isinstance(started, int) and started >= part_first
                else 0
            )
            request: dict = {
                "id": str(record.get("request_id") or f"trace-{len(requests)}"),
                "arrival_ms": int(arrival_ms),
                "messages": [
                    {"role": "user", "content": _filler_prompt(prompt_tokens, prompt_cap)}
                ],
                "max_tokens": max_tokens,
                "length_truncated": length_truncated,
            }
            if output_tokens is not None:
                # Deterministic sampling identity; the driver sends it as-is.
                request["seed"] = 0
            # Serving identity is replayable only when the live request
            # actually emitted it. Old traces without ``metadata_emitted`` are
            # treated as false (safe boundary): never fall back to the trace
            # ``session_id`` (run identity) or a subagent id, or replay would
            # send headers the live run never sent and fabricate pin groups.
            metadata_emitted = record.get("metadata_emitted") is True
            serving_session_id = record.get("serving_session_id")
            if (
                metadata_emitted
                and isinstance(serving_session_id, str)
                and serving_session_id
            ):
                request["session_id"] = serving_session_id
            if record.get("workflow_id") is not None:
                request["workflow_id"] = record["workflow_id"]
            if record.get("node_id") is not None:
                request["node_id"] = record["node_id"]
            if record.get("prefix_group") is not None:
                request["prefix_group"] = record["prefix_group"]
            if metadata_emitted and record.get("prefix_epoch") is not None:
                request["prefix_epoch"] = record["prefix_epoch"]
            if metadata_emitted and record.get("priority") is not None:
                request["priority"] = record["priority"]
            if metadata_emitted and record.get("deadline_ms") is not None:
                request["deadline_ms"] = record["deadline_ms"]
            if request_metadata:
                request["metadata"] = request_metadata
            requests.append(request)

        part_name = f"{name}.part-{part_index:03d}.json"
        payload = {
            "schema_version": SERVING_WORKLOAD_SCHEMA,
            "name": f"{name}.part-{part_index:03d}",
            "seed": 0,
            "generated_from_trace": True,
            "source_trace_schema": SERVING_TRACE_SCHEMA,
            "metadata": {
                "part_index": part_index,
                "part_count": len(parts),
                "original_request_count": len(records),
                "part_start_offset_ms": int((part_first or trace_base) - trace_base),
            },
            "defaults": {
                "model": "tiny",
                "stream": True,
                "temperature": 0.0,
                "max_tokens": output_cap,
                "max_in_flight": 8,
                "include_usage": True,
            },
            "requests": requests,
        }
        (output_dir / part_name).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        part_metadata.append(
            {
                "file": part_name,
                "part_index": part_index,
                "request_count": len(requests),
                "part_start_offset_ms": int((part_first or trace_base) - trace_base),
            }
        )

    manifest = {
        "schema": SERVING_WORKLOAD_MANIFEST_SCHEMA,
        "name": name,
        "source_trace": str(trace_path),
        "source_trace_schema": SERVING_TRACE_SCHEMA,
        "original_request_count": len(records),
        "part_count": len(part_metadata),
        "part_size_limit": part_size,
        "parts": part_metadata,
        "total_request_count": sum(part["request_count"] for part in part_metadata),
        "note": "shape replay shards; not exact payload replay; arrival is rebased per part",
    }
    (output_dir / f"{name}.manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest
