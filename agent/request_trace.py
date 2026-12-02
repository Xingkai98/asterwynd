"""Serving request contract and request-level trace.

This module owns the pieces shared by the agent runtime and the serving
benchmark suite (change ``agentic-serving-bench``):

- :class:`RequestMetadata` and the canonical ``x-asterwynd-*`` header emission
  contract (client side only; server-side parsing belongs to B/C/D).
- :class:`MetadataOverrides`, a run/orchestration-scoped ContextVar written by
  the context builder (B) and the workflow scheduler (C). ``_call_llm`` only
  snapshots and merges it -- it never resets it.
- the stable root session ContextVar (set once by the root ``AgentLoop.run``).
- :class:`StablePrefixPlan`, a provider-neutral canonical hash over the actual
  outbound model/system/tool payload. It deliberately does not use
  ``CachePlan`` (Anthropic-only breakpoints) or a tokenizer.
- the ``serving-trace/1`` record writer and the per-request trace handle used
  by ``AgentLoop`` (lifecycle) and ``OpenAILLM`` (SSE semantics layer).

All observation paths are best-effort: trace sink failures never propagate
into the agent/provider control flow.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from agent.message import TextBlock

SERVING_TRACE_SCHEMA = "serving-trace/1"
MAX_METADATA_TEXT_LEN = 128
PREFIX_GROUP_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1


# ── metadata value validation ────────────────────────────────────────


def _clean_text(value: Any, *, max_len: int = MAX_METADATA_TEXT_LEN) -> str | None:
    """Return a printable-ASCII, trimmed, length-bounded string or ``None``.

    Control characters (including tabs/newlines), non-ASCII text, empty values
    and over-long values are rejected instead of being truncated into a
    different (but plausible-looking) value.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > max_len:
        return None
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in text):
        return None
    return text


def _valid_int(value: Any, *, minimum: int | None = None, maximum: int | None = None) -> bool:
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    if minimum is not None and value < minimum:
        return False
    if maximum is not None and value > maximum:
        return False
    return True


def new_request_id() -> str:
    return f"req-{uuid.uuid4().hex}"


@dataclass
class RequestMetadata:
    """Per-request serving metadata (client side).

    ``prefix_epoch`` / ``priority`` / ``deadline_ms`` are nullable sentinels:
    ``None`` means "not set" (header omitted); an integer, including ``0``,
    means "explicitly set" (header emitted). Callers must not normalize
    "unset" to ``0``.
    """

    request_id: str
    session_id: str | None = None
    prefix_group: str | None = None
    prefix_epoch: int | None = None
    workflow_id: str | None = None
    node_id: str | None = None
    priority: int | None = None
    deadline_ms: int | None = None
    _request_id_was_invalid: bool = field(
        default=False, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        # A caller-provided id that cannot be emitted still needs a stable
        # internal identity for the trace record; regenerate it internally
        # and remember to omit the header.
        if _clean_text(self.request_id) is None:
            self.request_id = new_request_id()
            self._request_id_was_invalid = True

    def to_headers(self, diagnostics: list[str] | None = None) -> dict[str, str]:
        """Build ``x-asterwynd-*`` headers from this request's metadata.

        Invalid fields are omitted one by one (never raised, never truncated
        into another plausible value); diagnostics are appended when supplied.
        The shared HTTP client's base headers are never mutated.
        """
        diag = diagnostics if diagnostics is not None else []
        headers: dict[str, str] = {}

        request_id = _clean_text(self.request_id)
        if request_id is not None and not self._request_id_was_invalid:
            headers["x-request-id"] = request_id
        elif self._request_id_was_invalid:
            diag.append("request_id invalid; regenerated internal id, header omitted")
        else:
            diag.append("request_id invalid; regenerated internal id, header omitted")
            self.request_id = new_request_id()

        def _emit(header: str, value: Any, cleaner) -> None:
            cleaned = cleaner(value)
            if cleaned is None:
                if value is not None:
                    diag.append(f"{header} invalid; header omitted")
                return
            headers[header] = cleaned

        _emit("x-asterwynd-session-id", self.session_id, _clean_text)
        _emit(
            "x-asterwynd-prefix-group",
            self.prefix_group,
            lambda v: v if isinstance(v, str) and PREFIX_GROUP_PATTERN.fullmatch(v) else None,
        )
        _emit(
            "x-asterwynd-prefix-epoch",
            self.prefix_epoch,
            lambda v: str(v) if _valid_int(v, minimum=0) else None,
        )
        _emit("x-asterwynd-workflow-id", self.workflow_id, _clean_text)
        _emit("x-asterwynd-node-id", self.node_id, _clean_text)
        _emit(
            "x-asterwynd-priority",
            self.priority,
            lambda v: str(v) if _valid_int(v, minimum=_INT32_MIN, maximum=_INT32_MAX) else None,
        )
        _emit(
            "x-asterwynd-deadline-ms",
            self.deadline_ms,
            lambda v: str(v) if _valid_int(v, minimum=0) else None,
        )
        return headers


@dataclass(frozen=True)
class MetadataOverrides:
    """Run/orchestration-scoped metadata produced by B (epoch) and C (DAG).

    The owner sets the whole value once before a run and resets it once in the
    run's ``finally``. Per-request LLM calls only read and merge it.
    """

    prefix_epoch: int | None = None
    priority: int | None = None
    deadline_ms: int | None = None


@dataclass
class ServingSessionState:
    """Serving session identity shared by a root run and its subagents.

    ``last_group`` deliberately lives outside this object: it is per AgentLoop
    (per run/task) state, so sibling subagents alternating different prefix
    groups cannot make the session epoch grow. Only the root loop whose run
    session id equals ``owner_session_id`` may bump ``epoch``.
    """

    session_id: str
    owner_session_id: str
    epoch: int = 0

    def can_bump_epoch(self, run_session_id: str | None) -> bool:
        """True only for the session-owner root loop (never a subagent)."""
        return run_session_id is not None and run_session_id == self.owner_session_id


# ── contextvars ──────────────────────────────────────────────────────

_UNSET = object()
_root_session_id: ContextVar[Any] = ContextVar(
    "asterwynd_root_session_id", default=_UNSET
)
_metadata_overrides: ContextVar[MetadataOverrides | None] = ContextVar(
    "asterwynd_metadata_overrides", default=None
)
_request_metadata: ContextVar[RequestMetadata | None] = ContextVar(
    "asterwynd_request_metadata", default=None
)
_request_trace: ContextVar["ServingRequestTrace | None"] = ContextVar(
    "asterwynd_request_trace", default=None
)
_serving_session_state: ContextVar[ServingSessionState | None] = ContextVar(
    "asterwynd_serving_session_state", default=None
)


def current_root_session_id() -> str | None:
    value = _root_session_id.get()
    return None if value is _UNSET else value


def ensure_root_session_id(session_id: str | None) -> Any | None:
    """Set the root session once; return a reset token, or ``None`` if inherited."""
    if _root_session_id.get() is not _UNSET:
        return None
    return _root_session_id.set(session_id)


def reset_root_session_id(token: Any) -> None:
    _root_session_id.reset(token)


def current_serving_session_state() -> ServingSessionState | None:
    return _serving_session_state.get()


def set_serving_session_state(state: ServingSessionState | None) -> Any:
    return _serving_session_state.set(state)


def reset_serving_session_state(token: Any) -> None:
    _serving_session_state.reset(token)


def current_metadata_overrides() -> MetadataOverrides | None:
    return _metadata_overrides.get()


def set_metadata_overrides(overrides: MetadataOverrides | None) -> Any:
    return _metadata_overrides.set(overrides)


def reset_metadata_overrides(token: Any) -> None:
    _metadata_overrides.reset(token)


_MERGE_UNSET = object()


def update_metadata_overrides(
    *,
    prefix_epoch: Any = _MERGE_UNSET,
    priority: Any = _MERGE_UNSET,
    deadline_ms: Any = _MERGE_UNSET,
) -> MetadataOverrides:
    """Merge fields into the run-scoped overrides and set the new value.

    B and C are independent producers (epoch vs priority/deadline). Calling
    ``set_metadata_overrides`` with a fresh dataclass would clobber the other
    producer's fields, so multi-producer callers SHALL use this helper (or
    read-merge before set). Passing ``None`` explicitly clears a field.
    """
    current = current_metadata_overrides() or MetadataOverrides()
    merged = MetadataOverrides(
        prefix_epoch=(
            current.prefix_epoch
            if prefix_epoch is _MERGE_UNSET
            else prefix_epoch
        ),
        priority=(
            current.priority if priority is _MERGE_UNSET else priority
        ),
        deadline_ms=(
            current.deadline_ms
            if deadline_ms is _MERGE_UNSET
            else deadline_ms
        ),
    )
    set_metadata_overrides(merged)
    return merged


def current_request_metadata() -> RequestMetadata | None:
    return _request_metadata.get()


def set_request_metadata(metadata: RequestMetadata | None) -> Any:
    return _request_metadata.set(metadata)


def reset_request_metadata(token: Any) -> None:
    _request_metadata.reset(token)


def current_request_trace() -> "ServingRequestTrace | None":
    return _request_trace.get()


def set_request_trace(trace: "ServingRequestTrace | None") -> Any:
    return _request_trace.set(trace)


def reset_request_trace(token: Any) -> None:
    _request_trace.reset(token)


# ── provider-neutral stable prefix plan ──────────────────────────────


def _tool_name(schema: dict) -> str:
    function = schema.get("function") if isinstance(schema, dict) else None
    if isinstance(function, dict) and function.get("name"):
        return str(function["name"])
    if isinstance(schema, dict) and schema.get("name"):
        return str(schema["name"])
    return ""


def _tool_entry(schema: dict) -> dict:
    function = schema.get("function") if isinstance(schema, dict) else None
    if not isinstance(function, dict):
        function = schema if isinstance(schema, dict) else {}
    parameters = function.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {}
    description = function.get("description")
    return {
        "name": _tool_name(schema),
        "description": description if isinstance(description, str) else "",
        "parameters": parameters,
    }


def _block_digest(block: Any) -> str:
    payload = asdict(block) if hasattr(block, "__dataclass_fields__") else block
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class StablePrefixPlan:
    """Provider-neutral description of the cacheable outbound prefix."""

    model: str
    system_blocks: tuple[dict, ...]
    tools: tuple[dict, ...]
    selector_enabled: bool
    prefix_group: str | None

    def canonical_payload(self) -> dict:
        return {
            "model": self.model,
            "selector_enabled": self.selector_enabled,
            "system_blocks": list(self.system_blocks),
            "tools": list(self.tools),
        }

    def canonical_json(self) -> str:
        return json.dumps(
            self.canonical_payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "system_blocks": list(self.system_blocks),
            "tools": list(self.tools),
            "selector_enabled": self.selector_enabled,
            "prefix_group": self.prefix_group,
        }


def collect_stable_system_blocks(messages: list[Any]) -> list[dict]:
    """Collect the leading system prefix blocks used by ``prefix_group``.

    This scan is deliberately **independent of ``CachePlan``**: the Anthropic
    plan's ``stable_system_block_count`` is a ``cache_control`` breakpoint
    position (0 when the tool selector is on, i.e. tool-only breakpoints) and
    says nothing about which system blocks actually belong to the stable
    outbound prefix. string system messages and ``TextBlock(cache=True)`` are
    included; non-text structured blocks contribute a canonical digest so that
    different images/attachments do not collide.
    """
    system_blocks: list[dict] = []
    for message in messages:
        if getattr(message, "role", None) != "system":
            break
        content = getattr(message, "content", "")
        if isinstance(content, str):
            system_blocks.append({"kind": "text", "text": content})
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, TextBlock):
                if getattr(block, "cache", False):
                    system_blocks.append({"kind": "text", "text": block.text})
            else:
                system_blocks.append(
                    {
                        "kind": "block",
                        "type": getattr(block, "type", "unknown"),
                        "digest": _block_digest(block),
                    }
                )
    return system_blocks


def build_stable_prefix_plan(
    messages: list[Any],
    tools: list[dict] | None,
    model: str | None,
    *,
    selector_stable_names: set[str] | None,
) -> StablePrefixPlan:
    """Compute the stable prefix key from the actual outbound payload.

    ``selector_stable_names`` is ``None`` when the tool selector is disabled
    (all outbound tools are stable). When the selector is enabled it is the
    selector's stable tool-name set; only the leading contiguous run of
    outbound tools in that set is treated as stable.
    """
    system_blocks = collect_stable_system_blocks(messages)

    tool_entries: list[dict] = []
    selector_enabled = selector_stable_names is not None
    for schema in tools or []:
        name = _tool_name(schema)
        if selector_enabled and name not in selector_stable_names:
            break  # stable tools are a contiguous outbound prefix
        tool_entries.append(_tool_entry(schema))

    canonical = json.dumps(
        {
            "model": model or "",
            "selector_enabled": selector_enabled,
            "system_blocks": system_blocks,
            "tools": tool_entries,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    has_prefix = bool(system_blocks or tool_entries)
    prefix_group = None
    if has_prefix:
        prefix_group = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return StablePrefixPlan(
        model=model or "",
        system_blocks=tuple(system_blocks),
        tools=tuple(tool_entries),
        selector_enabled=selector_enabled,
        prefix_group=prefix_group,
    )


# ── SSE chunk classification ─────────────────────────────────────────


@dataclass(frozen=True)
class SSEChunkInfo:
    is_semantic_delta: bool = False
    is_usage: bool = False
    is_error: bool = False
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    #: Spec-pinned trace classification; always ``sse_error_frame`` for an
    #: HTTP 200 top-level error frame.
    error_type: str | None = None
    #: Provider-supplied ``error.type`` kept for diagnostics (replay raw
    #: records may report it), never used as the trace ``error_type``.
    provider_error_type: str | None = None
    error_message: str | None = None


def _usage_from_payload(usage: Any) -> tuple[int | None, int | None, int | None]:
    if not isinstance(usage, dict):
        return None, None, None
    prompt = usage.get("prompt_tokens")
    output = usage.get("completion_tokens")
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    return (
        prompt if isinstance(prompt, int) and not isinstance(prompt, bool) else None,
        output if isinstance(output, int) and not isinstance(output, bool) else None,
        cached if isinstance(cached, int) and not isinstance(cached, bool) else None,
    )


def classify_sse_chunk(data: dict) -> SSEChunkInfo:
    """Classify an OpenAI-compatible SSE ``data:`` object.

    Only semantic output deltas count for TTFT/ITL: role-only, empty,
    finish-only and usage-only chunks do not.
    """
    error = data.get("error")
    if isinstance(error, dict):
        provider_type = str(error.get("type") or "").strip()
        provider_message = str(error.get("message") or "")
        return SSEChunkInfo(
            is_error=True,
            # The trace contract is a fixed enum; the provider type is kept
            # separately so downstream filters cannot miss error frames.
            error_type="sse_error_frame",
            provider_error_type=provider_type or None,
            error_message=(
                f"{provider_type}: {provider_message}" if provider_type
                else provider_message
            ),
        )
    if error:
        return SSEChunkInfo(
            is_error=True,
            error_type="sse_error_frame",
            error_message=str(error),
        )

    prompt, output, cached = _usage_from_payload(data.get("usage"))
    choices = data.get("choices") or []
    if not choices:
        return SSEChunkInfo(
            is_usage=bool(data.get("usage")),
            prompt_tokens=prompt,
            output_tokens=output,
            cached_tokens=cached,
        )
    choice = choices[0] if isinstance(choices[0], dict) else {}
    finish_reason = choice.get("finish_reason")
    delta = choice.get("delta") or {}

    semantic = False
    if isinstance(delta.get("content"), str) and delta["content"]:
        semantic = True
    if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
        semantic = True
    for tool_delta in delta.get("tool_calls") or []:
        if not isinstance(tool_delta, dict):
            continue
        function = tool_delta.get("function") or {}
        if (
            tool_delta.get("id")
            or function.get("name")
            or function.get("arguments")
        ):
            semantic = True
            break

    return SSEChunkInfo(
        is_semantic_delta=semantic,
        is_usage=bool(data.get("usage")),
        finish_reason=finish_reason if isinstance(finish_reason, str) else None,
        prompt_tokens=prompt,
        output_tokens=output,
        cached_tokens=cached,
    )


# ── percentile helper (per-request summaries + pooled run metrics) ──


def latency_percentile(sorted_values: list[float], q: float) -> float | None:
    """Linear-interpolated percentile over an already sorted sample."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (len(sorted_values) - 1) * max(0.0, min(1.0, q))
    lower = int(rank)
    upper = min(lower + 1, len(sorted_values) - 1)
    fraction = rank - lower
    return float(sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction)


# ── trace sink ───────────────────────────────────────────────────────


class ServingTraceSink(Protocol):
    """Append-only sink for ``serving-trace/1`` records."""

    @property
    def truncated(self) -> bool: ...

    @property
    def errors(self) -> int: ...

    def write(self, record: dict) -> None: ...

    def close(self) -> None: ...


class NoopTraceSink:
    @property
    def truncated(self) -> bool:
        return False

    @property
    def errors(self) -> int:
        return 0

    def write(self, record: dict) -> None:  # noqa: D401 - protocol no-op
        return None

    def close(self) -> None:
        return None


_NOOP_SINK = NoopTraceSink()
_trace_sink: ContextVar[ServingTraceSink] = ContextVar(
    "asterwynd_serving_trace_sink", default=_NOOP_SINK
)


def current_trace_sink() -> ServingTraceSink:
    return _trace_sink.get()


def trace_sink_active() -> bool:
    return _trace_sink.get() is not _NOOP_SINK


def install_trace_sink(sink: ServingTraceSink) -> Any:
    return _trace_sink.set(sink)


def reset_trace_sink(token: Any) -> None:
    _trace_sink.reset(token)


class JsonlTraceSink:
    """Append-only JSONL writer with a per-file byte cap and error isolation.

    One instance owns one ``serving_trace.jsonl`` (one benchmark task). When
    the cap is exceeded the writer stops and drops a ``<file>.truncated``
    marker; write failures are counted and never raised.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        max_bytes: int = 10_000_000,
        clock: Any = time.time,
    ) -> None:
        self.path = Path(path)
        self.max_bytes = max(1024, int(max_bytes))
        self._clock = clock
        self._lock = threading.Lock()
        self._truncated = False
        self._errors = 0
        self._written = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._bytes = self.path.stat().st_size
        except OSError:
            self._bytes = 0
        self._handle = self.path.open("a", encoding="utf-8")

    @property
    def truncated(self) -> bool:
        return self._truncated

    @property
    def errors(self) -> int:
        return self._errors

    @property
    def written(self) -> int:
        return self._written

    def _mark_truncated(self) -> None:
        self._truncated = True
        try:
            Path(str(self.path) + ".truncated").write_text(
                f"{self._written}\n", encoding="utf-8"
            )
        except Exception:  # noqa: BLE001 - marker is best-effort
            pass

    def _mark_error(self) -> None:
        self._errors += 1
        try:
            Path(str(self.path) + ".errors").write_text(
                f"{self._errors}\n", encoding="utf-8"
            )
        except Exception:  # noqa: BLE001 - marker is best-effort
            pass

    def write(self, record: dict) -> None:
        try:
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        except Exception:  # noqa: BLE001 - unserializable records are dropped
            self._mark_error()
            return
        payload = line.encode("utf-8")
        with self._lock:
            if self._truncated:
                return
            if self._bytes + len(payload) > self.max_bytes:
                self._mark_truncated()
                return
            try:
                self._handle.write(line)
                self._handle.flush()
                self._bytes += len(payload)
                self._written += 1
            except Exception:  # noqa: BLE001 - sink failures never break the agent
                self._mark_error()

    def close(self) -> None:
        try:
            self._handle.close()
        except Exception:  # noqa: BLE001
            pass


# ── per-request trace handle ────────────────────────────────────────


def provider_name_for(llm: Any) -> str:
    explicit = getattr(llm, "provider_name", None)
    if isinstance(explicit, str) and explicit:
        return explicit
    # Transparent wrappers (e.g. the benchmark CountingLLM) delegate the real
    # provider through an inner attribute.
    for attr in ("llm", "_llm", "inner"):
        inner = getattr(llm, attr, None)
        if inner is not None and inner is not llm:
            return provider_name_for(inner)
    class_name = type(llm).__name__.lower()
    if "openai" in class_name:
        return "openai"
    if "anthropic" in class_name:
        return "anthropic"
    if "fake" in class_name or "scripted" in class_name or "mock" in class_name:
        return "fake"
    return "unknown"


def _safe(fn: Any, *args: Any, **kwargs: Any) -> None:
    """Invoke an observer method, swallowing every failure."""
    try:
        fn(*args, **kwargs)
    except Exception:  # noqa: BLE001 - observation must not affect behavior
        pass


class ServingRequestTrace:
    """In-memory request record; provider methods are non-blocking.

    The handle is finalized exactly once (normally by ``AgentLoop._call_llm``).
    Provider calls only append timestamps/counts; the JSONL write happens in
    :meth:`finalize`.
    """

    def __init__(
        self,
        *,
        sink: ServingTraceSink,
        request_id: str,
        run_id: str | None,
        session_id: str | None,
        iteration: int,
        workflow_id: str | None,
        node_id: str | None,
        provider: str,
        model: str | None,
        stream: bool,
        prefix_group: str | None,
        prefix_epoch: int | None,
        priority: int | None,
        deadline_ms: int | None,
        serving_session_id: str | None = None,
        metadata_emitted: bool = False,
        clock: Any = time.perf_counter,
        wall_clock: Any = time.time,
    ) -> None:
        self._sink = sink
        self.request_id = request_id
        self.run_id = run_id
        self.session_id = session_id
        self.serving_session_id = serving_session_id
        self.metadata_emitted = metadata_emitted
        self.iteration = iteration
        self.workflow_id = workflow_id
        self.node_id = node_id
        self.provider = provider
        self.model = model
        self.stream = stream
        self.prefix_group = prefix_group
        self.prefix_epoch = prefix_epoch
        self.priority = priority
        self.deadline_ms = deadline_ms
        self._clock = clock
        self._wall_clock = wall_clock
        self.started_at_ms = int(wall_clock() * 1000)
        self._request_started = clock()
        self._attempt_started: float | None = None
        self._attempts = 0
        self._chunk_count = 0
        self._semantic_times: list[float] = []
        self._usage: tuple[int | None, int | None] | None = None
        self._cache_read_tokens: int | None = None
        self._cache_source = "unavailable"
        self._sse_error_type: str | None = None
        self._sse_error_message: str | None = None
        self._finish_reason: str | None = None
        self._finalized = False

    # -- provider-side instrumentation (non-blocking) ----------------

    def attempt_started(self) -> None:
        self._attempts += 1
        self._attempt_started = self._clock()
        # A retried request measures TTFT against the successful attempt.
        self._semantic_times.clear()

    def record_chunk(self) -> None:
        self._chunk_count += 1

    def record_semantic_delta(self) -> None:
        self._semantic_times.append(self._clock())

    def record_usage(
        self,
        prompt_tokens: int | None,
        output_tokens: int | None,
        cached_tokens: int | None = None,
    ) -> None:
        self._usage = (prompt_tokens, output_tokens)
        if cached_tokens is not None:
            self._cache_read_tokens = cached_tokens
            self._cache_source = "provider_usage"

    def record_sse_error(self, error_type: str | None = None, message: str | None = None) -> None:
        self._sse_error_type = error_type or "sse_error_frame"
        self._sse_error_message = message

    def record_finish_reason(self, finish_reason: str | None) -> None:
        if finish_reason:
            self._finish_reason = finish_reason

    # -- loop-side finalize ------------------------------------------

    def finalize(
        self,
        *,
        status: str = "ok",
        error_type: str | None = None,
        response: Any = None,
        usage: Any = None,
    ) -> None:
        if self._finalized:
            return
        self._finalized = True
        try:
            self._sink.write(self._build_record(status, error_type, response, usage))
        except Exception:  # noqa: BLE001 - sink failure must not break the agent
            pass

    def _build_record(
        self,
        status: str,
        error_type: str | None,
        response: Any,
        usage: Any,
    ) -> dict:
        ended = self._clock()
        ended_at_ms = int(self._wall_clock() * 1000)
        total_ms = max(0.0, (ended - self._request_started) * 1000.0)

        # Provider usage wins; loop usage is a fallback (Anthropic is only
        # instrumented at the loop layer).
        prompt_tokens: int | None = None
        output_tokens: int | None = None
        if self._usage is not None:
            prompt_tokens, output_tokens = self._usage
        if usage is not None:
            if prompt_tokens is None:
                prompt_tokens = getattr(usage, "input_tokens", None)
            if output_tokens is None:
                output_tokens = getattr(usage, "output_tokens", None)
            if self._cache_read_tokens is None and self.provider == "anthropic":
                # Anthropic's Usage always carries the field (0 when there was
                # no cache hit). A provider-reported 0 is authoritative and
                # must not be conflated with "detail unavailable" (OpenAI,
                # which only reports it via prompt_tokens_details).
                cache_read = getattr(usage, "cache_read_input_tokens", None)
                if isinstance(cache_read, int) and not isinstance(cache_read, bool):
                    self._cache_read_tokens = cache_read
                    self._cache_source = "provider_usage"

        status_value = status
        error_value = error_type
        # A 200 SSE error frame must never be overwritten by the loop's ok.
        if self._sse_error_type is not None:
            status_value = "error"
            error_value = self._sse_error_type

        ttft_ms: float | None = None
        if not self.stream:
            ttft_source = "unavailable_non_streaming"
        elif self._attempts == 0:
            ttft_source = "unavailable_provider_not_instrumented"
        elif self._attempt_started is not None and self._semantic_times:
            ttft_ms = max(0.0, (self._semantic_times[0] - self._attempt_started) * 1000.0)
            ttft_source = "first_semantic_delta"
        else:
            ttft_source = "unavailable_no_semantic_delta"

        intervals = [
            (later - earlier) * 1000.0
            for earlier, later in zip(self._semantic_times, self._semantic_times[1:])
        ]
        sorted_intervals = sorted(intervals)

        tpot_ms: float | None = None
        tpot_source = "unavailable"
        if len(self._semantic_times) >= 2:
            delta_ms = (self._semantic_times[-1] - self._semantic_times[0]) * 1000.0
            if output_tokens is not None:
                # Usage is authoritative: output_tokens <= 1 means TPOT is not
                # meaningful, so it stays null instead of falling back to a
                # delta-count estimate.
                if output_tokens > 1:
                    tpot_ms = delta_ms / (output_tokens - 1)
                    tpot_source = "usage"
            else:
                tpot_ms = delta_ms / (len(self._semantic_times) - 1)
                tpot_source = "delta_count"

        tool_calls = list(getattr(response, "tool_calls", None) or [])
        tool_args_bytes = 0
        for call in tool_calls:
            arguments = getattr(call, "arguments", "") or ""
            if isinstance(arguments, str):
                tool_args_bytes += len(arguments.encode("utf-8"))

        finish_reason = self._finish_reason or getattr(response, "stop_reason", None)

        attempts = self._attempts if self._attempts > 0 else None

        return {
            "schema": SERVING_TRACE_SCHEMA,
            "request_id": self.request_id,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "serving_session_id": self.serving_session_id,
            "metadata_emitted": self.metadata_emitted,
            "iteration": self.iteration,
            "workflow_id": self.workflow_id,
            "node_id": self.node_id,
            "provider": self.provider,
            "model": self.model,
            "stream": self.stream,
            "started_at_ms": self.started_at_ms,
            "ended_at_ms": ended_at_ms,
            "total_ms": round(total_ms, 3),
            "ttft_from_send_ms": None if ttft_ms is None else round(ttft_ms, 3),
            "ttft_source": ttft_source,
            "itl_p50_ms": _round_or_none(latency_percentile(sorted_intervals, 0.50)),
            "itl_p95_ms": _round_or_none(latency_percentile(sorted_intervals, 0.95)),
            "itl_p99_ms": _round_or_none(latency_percentile(sorted_intervals, 0.99)),
            "semantic_delta_count": len(self._semantic_times),
            "chunk_count": self._chunk_count,
            "tpot_ms": _round_or_none(tpot_ms),
            "tpot_source": tpot_source,
            "prompt_tokens": prompt_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": self._cache_read_tokens,
            "cache_source": self._cache_source,
            "prefix_group": self.prefix_group,
            "prefix_epoch": self.prefix_epoch,
            "priority": self.priority,
            "deadline_ms": self.deadline_ms,
            "tool_call_count": len(tool_calls),
            "tool_args_bytes": tool_args_bytes,
            "attempts": attempts,
            "attempts_source": "provider" if attempts is not None else "loop_fallback",
            "status": status_value,
            "error_type": error_value,
            "finish_reason": finish_reason,
        }


def _round_or_none(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def begin_serving_request(
    *,
    request_id: str,
    run_id: str | None,
    session_id: str | None,
    iteration: int,
    workflow_id: str | None,
    node_id: str | None,
    provider: str,
    model: str | None,
    stream: bool,
    prefix_group: str | None,
    prefix_epoch: int | None,
    priority: int | None,
    deadline_ms: int | None,
    serving_session_id: str | None = None,
    metadata_emitted: bool = False,
) -> ServingRequestTrace | None:
    """Create a trace handle when a sink is installed; otherwise ``None``."""
    sink = current_trace_sink()
    if sink is _NOOP_SINK:
        return None
    return ServingRequestTrace(
        sink=sink,
        request_id=request_id,
        run_id=run_id,
        session_id=session_id,
        iteration=iteration,
        workflow_id=workflow_id,
        node_id=node_id,
        provider=provider,
        model=model,
        stream=stream,
        prefix_group=prefix_group,
        prefix_epoch=prefix_epoch,
        priority=priority,
        deadline_ms=deadline_ms,
        serving_session_id=serving_session_id,
        metadata_emitted=metadata_emitted,
    )
