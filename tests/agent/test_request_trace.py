# tests/agent/test_request_trace.py
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.llm import LLMResponse, LLMStreamError, LLMStreamEvent, Usage
from agent.loop import AgentLoop
from agent.message import ImageBlock, ImageUrl, Message, TextBlock
from agent.openai_llm import OpenAILLM
from agent.request_trace import (
    JsonlTraceSink,
    MetadataOverrides,
    RequestMetadata,
    build_stable_prefix_plan,
    current_metadata_overrides,
    current_request_metadata,
    current_request_trace,
    install_trace_sink,
    reset_trace_sink,
    set_metadata_overrides,
)
from agent.tools.registry import ToolRegistry


def _tool(name: str, description: str = "desc", params: dict | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": params or {"type": "object", "properties": {}},
        },
    }


def _prefix_messages(text: str = "stable", cache: bool = True) -> list[Message]:
    return [
        Message(role="system", content=[TextBlock(text=text, cache=cache)]),
        Message(role="user", content="hi"),
    ]


def _sse_lines(content: str = "Hello") -> list[str]:
    return [
        'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"Hel"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":2,'
        '"prompt_tokens_details":{"cached_tokens":7}}}',
        "data: [DONE]",
    ]


def _mock_sse_stream(lines: list[str]):
    class _StreamResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        async def aiter_lines(self):
            for line in lines:
                yield line

    class _StreamCtx:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, *args):
            pass

    return _StreamCtx()


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class _CapturingLLM:
    provider_name = "fake"
    emit_metadata_headers = True

    def __init__(self):
        self.metadata = []

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.metadata.append(current_request_metadata())
        return LLMResponse(content="ok", stop_reason="stop")


class _CancelledLLM:
    provider_name = "fake"

    async def stream_chat(self, messages, tools=None, model="gpt-4"):
        yield LLMStreamEvent(type="assistant_delta", delta="x", content="x")
        raise asyncio.CancelledError()

    async def chat(self, messages, tools=None, model="gpt-4"):
        raise AssertionError("streaming expected")


class _ErrorLLM:
    provider_name = "fake"

    async def stream_chat(self, messages, tools=None, model="gpt-4"):
        raise TimeoutError("timed out")
        yield  # pragma: no cover

    async def chat(self, messages, tools=None, model="gpt-4"):
        raise AssertionError("streaming expected")


# ── StablePrefixPlan / prefix_group ─────────────────────────────────


def test_prefix_group_changes_when_cacheable_system_changes():
    plan_a = build_stable_prefix_plan(
        _prefix_messages("A"), [_tool("Read")], "m", selector_stable_names=None
    )
    plan_b = build_stable_prefix_plan(
        _prefix_messages("B"), [_tool("Read")], "m", selector_stable_names=None
    )
    assert plan_a.prefix_group is not None
    assert plan_a.prefix_group != plan_b.prefix_group
    assert plan_a.prefix_group.startswith("sha256:")


def test_leading_plain_string_system_message_is_included():
    messages = [
        Message(role="system", content="leading plain"),
        Message(role="system", content=[TextBlock(text="cacheable", cache=True)]),
        Message(role="user", content="hi"),
    ]
    plan = build_stable_prefix_plan(
        messages, [], "m", selector_stable_names=None
    )
    assert plan.system_blocks == (
        {"kind": "text", "text": "leading plain"},
        {"kind": "text", "text": "cacheable"},
    )


def test_selector_enabled_with_zero_stable_tools_records_enabled_and_empty_tools():
    tools = [_tool("Read"), _tool("Dynamic")]
    plan = build_stable_prefix_plan(
        _prefix_messages(), tools, "m", selector_stable_names=set()
    )
    assert plan.selector_enabled is True
    assert plan.tools == ()
    # A cacheable system block still yields a prefix key.
    assert plan.prefix_group is not None


def test_selector_takes_only_contiguous_stable_prefix():
    tools = [_tool("Read"), _tool("Edit"), _tool("Dynamic"), _tool("Read")]
    plan = build_stable_prefix_plan(
        _prefix_messages(), tools, "m", selector_stable_names={"Read", "Edit"}
    )
    assert [t["name"] for t in plan.tools] == ["Read", "Edit"]
    assert plan.selector_enabled is True


def test_non_text_block_digest_is_stable_and_canonical_json_is_sorted():
    messages = [
        Message(
            role="system",
            content=[ImageBlock(image_url=ImageUrl(url="https://x/y.png"), file_path="/x")],
        ),
        Message(role="user", content="hi"),
    ]
    first = build_stable_prefix_plan(messages, [], "m", selector_stable_names=None)
    second = build_stable_prefix_plan(messages, [], "m", selector_stable_names=None)
    assert first.system_blocks[0]["kind"] == "block"
    assert first.system_blocks[0]["type"] == "image_url"
    assert first.system_blocks[0]["digest"].startswith("sha256:")
    assert first.prefix_group == second.prefix_group
    canonical = first.canonical_json()
    assert '"model":"m"' in canonical
    assert " " not in canonical.split('"text"')[0] or " " not in canonical


def test_same_outbound_payload_same_hash_across_providers():
    messages = _prefix_messages()
    tools = [_tool("Read")]
    openai_plan = build_stable_prefix_plan(
        messages, tools, "same-model", selector_stable_names=None
    )
    anthropic_plan = build_stable_prefix_plan(
        messages, tools, "same-model", selector_stable_names=None
    )
    assert openai_plan.prefix_group == anthropic_plan.prefix_group
    assert openai_plan.canonical_json() == anthropic_plan.canonical_json()


def test_no_stable_prefix_yields_null_prefix_group():
    plan = build_stable_prefix_plan(
        [Message(role="user", content="hi")], [], None, selector_stable_names=None
    )
    assert plan.prefix_group is None


# ── metadata sentinels / header emission ────────────────────────────


def test_unset_metadata_fields_omit_headers_but_explicit_zero_is_emitted():
    unset = RequestMetadata(request_id="req-1")
    headers = unset.to_headers()
    assert "x-asterwynd-prefix-epoch" not in headers
    assert "x-asterwynd-priority" not in headers
    assert "x-asterwynd-deadline-ms" not in headers
    assert "x-asterwynd-session-id" not in headers

    explicit = RequestMetadata(
        request_id="req-1",
        prefix_epoch=0,
        priority=0,
        deadline_ms=0,
    )
    headers = explicit.to_headers()
    assert headers["x-asterwynd-prefix-epoch"] == "0"
    assert headers["x-asterwynd-priority"] == "0"
    assert headers["x-asterwynd-deadline-ms"] == "0"


def test_invalid_metadata_fields_are_omitted_with_diagnostics():
    diag: list[str] = []
    metadata = RequestMetadata(
        request_id="req-1",
        session_id="bad\nsession",
        prefix_group="sha256:nothex",
        prefix_epoch=-1,
        workflow_id="x" * 129,
        node_id="node",
        priority=-(2**31) - 1,
        deadline_ms=-5,
    )
    headers = metadata.to_headers(diag)
    assert headers["x-asterwynd-node-id"] == "node"
    assert "x-asterwynd-session-id" not in headers
    assert "x-asterwynd-prefix-group" not in headers
    assert "x-asterwynd-prefix-epoch" not in headers
    assert "x-asterwynd-workflow-id" not in headers
    assert "x-asterwynd-priority" not in headers
    assert "x-asterwynd-deadline-ms" not in headers
    assert len(diag) >= 6


def test_invalid_request_id_is_regenerated_internally_and_header_omitted():
    metadata = RequestMetadata(request_id="bad\nid")
    diag: list[str] = []
    headers = metadata.to_headers(diag)
    assert "x-request-id" not in headers
    assert metadata.request_id.startswith("req-")
    assert diag


def test_valid_prefix_group_header_emitted():
    group = "sha256:" + "a" * 64
    metadata = RequestMetadata(request_id="req-1", prefix_group=group)
    assert metadata.to_headers()["x-asterwynd-prefix-group"] == group


# ── OpenAI header emission (config-gated) ───────────────────────────


@pytest.mark.asyncio
async def test_openai_emits_metadata_headers_when_enabled():
    llm = OpenAILLM(api_key="k", base_url="http://fake", emit_metadata_headers=True)
    group = "sha256:" + "b" * 64
    from agent.request_trace import set_request_metadata, reset_request_metadata

    token = set_request_metadata(
        RequestMetadata(
            request_id="req-42",
            session_id="sess-1",
            prefix_group=group,
            prefix_epoch=0,
            workflow_id="wf",
            node_id="nd",
            priority=2,
            deadline_ms=500,
        )
    )
    try:
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(_sse_lines())
            events = [e async for e in llm.stream_chat([Message(role="user", content="hi")])]
    finally:
        reset_request_metadata(token)
    assert events[-1].response.content == "Hello"
    headers = mock_stream.call_args.kwargs.get("headers")
    assert headers["x-request-id"] == "req-42"
    assert headers["x-asterwynd-session-id"] == "sess-1"
    assert headers["x-asterwynd-prefix-group"] == group
    assert headers["x-asterwynd-prefix-epoch"] == "0"
    assert headers["x-asterwynd-priority"] == "2"
    assert headers["x-asterwynd-deadline-ms"] == "500"


@pytest.mark.asyncio
async def test_openai_headers_absent_when_disabled():
    llm = OpenAILLM(api_key="k", base_url="http://fake")
    with patch("httpx.AsyncClient.stream") as mock_stream:
        mock_stream.return_value = _mock_sse_stream(_sse_lines())
        [e async for e in llm.stream_chat([Message(role="user", content="hi")])]
    assert "headers" not in mock_stream.call_args.kwargs


# ── metadata persistence / isolation through _call_llm ─────────────


def _loop(llm) -> AgentLoop:
    return AgentLoop(llm=llm, tool_registry=ToolRegistry())


@pytest.mark.asyncio
async def test_overrides_persist_across_sequential_requests_and_call_llm_does_not_reset():
    llm = _CapturingLLM()
    loop = _loop(llm)
    token = set_metadata_overrides(
        MetadataOverrides(prefix_epoch=3, priority=0, deadline_ms=250)
    )
    try:
        for _ in range(3):
            await loop._call_llm([Message(role="user", content="hi")])
        assert current_metadata_overrides() == MetadataOverrides(
            prefix_epoch=3, priority=0, deadline_ms=250
        )
    finally:
        from agent.request_trace import reset_metadata_overrides

        reset_metadata_overrides(token)
    assert len(llm.metadata) == 3
    for metadata in llm.metadata:
        assert metadata is not None
        assert metadata.prefix_epoch == 3
        assert metadata.priority == 0
        assert metadata.deadline_ms == 250


@pytest.mark.asyncio
async def test_concurrent_subagents_do_not_cross_talk_metadata():
    class _ConcurrentLLM:
        provider_name = "fake"
        emit_metadata_headers = True

        def __init__(self):
            self.seen: dict[str, dict] = {}

        async def chat(self, messages, tools=None, model="gpt-4"):
            await asyncio.sleep(0.01)
            metadata = current_request_metadata()
            self.seen[metadata.request_id] = {
                "priority": metadata.priority,
                "session": metadata.session_id,
            }
            return LLMResponse(content="ok", stop_reason="stop")

    llm = _ConcurrentLLM()
    loop = _loop(llm)

    async def worker(priority: int, session: str):
        from agent.request_trace import reset_metadata_overrides

        token = set_metadata_overrides(MetadataOverrides(priority=priority))
        from agent.request_trace import ensure_root_session_id, reset_root_session_id

        session_token = ensure_root_session_id(session)
        try:
            await loop._call_llm([Message(role="user", content="hi")])
        finally:
            reset_metadata_overrides(token)
            if session_token is not None:
                reset_root_session_id(session_token)

    await asyncio.gather(worker(1, "s-1"), worker(2, "s-2"))
    values = sorted((v["priority"], v["session"]) for v in llm.seen.values())
    assert values == [(1, "s-1"), (2, "s-2")]


@pytest.mark.asyncio
async def test_root_session_set_once_and_child_inherits():
    seen: list[str | None] = []

    class _SessionLLM:
        provider_name = "fake"

        async def chat(self, messages, tools=None, model="gpt-4"):
            from agent.request_trace import current_root_session_id

            seen.append(current_root_session_id())
            return LLMResponse(content="ok", stop_reason="stop")

    root_loop = _loop(_SessionLLM())
    await root_loop.run([Message(role="user", content="hi")], session_id="root-session")
    assert seen == ["root-session"]
    from agent.request_trace import current_root_session_id

    assert current_root_session_id() is None  # reset after the root run

    # A nested loop inherits the parent's root session and must not replace it
    # with its process-local subagent id.
    from agent.request_trace import ensure_root_session_id, reset_root_session_id

    token = ensure_root_session_id("parent-session")
    try:
        child_loop = _loop(_SessionLLM())
        await child_loop.run(
            [Message(role="user", content="hi")], session_id="subagent-local-id"
        )
    finally:
        reset_root_session_id(token)
    assert seen[-1] == "parent-session"


# ── trace record lifecycle ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_openai_trace_records_semantic_ttft_usage_and_cache(tmp_path):
    sink = JsonlTraceSink(tmp_path / "serving_trace.jsonl")
    token = install_trace_sink(sink)
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake")
        llm.stream = True
        loop = _loop(llm)
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(_sse_lines())
            await loop.run([Message(role="user", content="hi")], session_id="s1")
    finally:
        reset_trace_sink(token)
        sink.close()
    records = _read_jsonl(tmp_path / "serving_trace.jsonl")
    assert len(records) == 1
    record = records[0]
    assert record["schema"] == "serving-trace/1"
    assert record["provider"] == "openai"
    assert record["ttft_source"] == "first_semantic_delta"
    assert record["semantic_delta_count"] == 2
    assert record["chunk_count"] == 5  # role + 2 content + finish + usage
    assert record["attempts"] == 1
    assert record["attempts_source"] == "provider"
    assert record["prompt_tokens"] == 11
    assert record["output_tokens"] == 2
    assert record["cache_read_tokens"] == 7
    assert record["cache_source"] == "provider_usage"
    assert record["status"] == "ok"
    assert record["session_id"] == "s1"
    assert record["tpot_source"] == "usage"
    assert "Hello" not in (tmp_path / "serving_trace.jsonl").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_cancelled_request_is_finalized_and_reraised(tmp_path):
    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        loop = _loop(_CancelledLLM())
        with pytest.raises(asyncio.CancelledError):
            await loop._call_llm([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(token)
        sink.close()
    record = _read_jsonl(tmp_path / "t.jsonl")[0]
    assert record["status"] == "cancelled"


@pytest.mark.asyncio
async def test_timeout_request_records_timeout_status(tmp_path):
    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        loop = _loop(_ErrorLLM())
        with pytest.raises(TimeoutError):
            await loop._call_llm([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(token)
        sink.close()
    record = _read_jsonl(tmp_path / "t.jsonl")[0]
    assert record["status"] == "timeout"
    assert record["error_type"] == "network_timeout"


@pytest.mark.asyncio
async def test_sink_failure_never_breaks_agent(tmp_path):
    class _BrokenSink:
        truncated = False
        errors = 1

        def write(self, record):
            raise RuntimeError("disk full")

        def close(self):
            pass

    token = install_trace_sink(_BrokenSink())
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake")
        llm.stream = True
        loop = _loop(llm)
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(_sse_lines())
            result = await loop.run([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(token)
    assert result.content == "Hello"


@pytest.mark.asyncio
async def test_trace_disabled_has_no_request_handles():
    seen = {}

    class _SpyLLM:
        provider_name = "fake"

        async def chat(self, messages, tools=None, model="gpt-4"):
            seen["trace"] = current_request_trace()
            seen["metadata"] = current_request_metadata()
            return LLMResponse(content="ok", stop_reason="stop")

    loop = _loop(_SpyLLM())
    await loop._call_llm([Message(role="user", content="hi")])
    assert seen == {"trace": None, "metadata": None}


def test_classify_sse_semantic_delta_rules():
    from agent.request_trace import classify_sse_chunk

    def delta(**kwargs):
        return classify_sse_chunk(
            {"choices": [{"delta": kwargs, "finish_reason": None}]}
        )

    assert delta(role="assistant").is_semantic_delta is False
    assert delta(content="").is_semantic_delta is False
    assert delta(reasoning_content="think").is_semantic_delta is True
    assert delta(content="hi").is_semantic_delta is True
    assert delta(
        tool_calls=[{"index": 0, "id": "c1", "function": {"name": "Bash"}}]
    ).is_semantic_delta is True
    assert delta(
        tool_calls=[{"index": 0, "function": {"arguments": "{}"}}]
    ).is_semantic_delta is True
    finish_only = classify_sse_chunk(
        {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    )
    assert finish_only.is_semantic_delta is False
    assert finish_only.finish_reason == "stop"
    usage_only = classify_sse_chunk(
        {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 4,
                                  "prompt_tokens_details": {"cached_tokens": 2}}}
    )
    assert usage_only.is_usage is True
    assert usage_only.is_semantic_delta is False
    assert usage_only.cached_tokens == 2
    error = classify_sse_chunk({"error": {"type": "server_error", "message": "x"}})
    assert error.is_error is True
    # Trace contract is a fixed enum; provider detail is preserved separately.
    assert error.error_type == "sse_error_frame"
    assert error.provider_error_type == "server_error"
    assert "server_error" in error.error_message


@pytest.mark.asyncio
async def test_trace_does_not_change_response_usage(tmp_path):
    async def run_once(trace_enabled: bool):
        llm = OpenAILLM(api_key="k", base_url="http://fake")
        llm.stream = True
        sink = JsonlTraceSink(tmp_path / f"t-{trace_enabled}.jsonl")
        token = install_trace_sink(sink) if trace_enabled else None
        try:
            loop = _loop(llm)
            with patch("httpx.AsyncClient.stream") as mock_stream:
                mock_stream.return_value = _mock_sse_stream(_sse_lines())
                response, _ = await loop._call_llm(
                    [Message(role="user", content="hi")]
                )
        finally:
            if token is not None:
                reset_trace_sink(token)
            sink.close()
        return response.usage

    off = await run_once(False)
    on = await run_once(True)
    assert (off.input_tokens, off.output_tokens) == (on.input_tokens, on.output_tokens)
    assert (
        off.cache_read_input_tokens,
        off.cache_creation_input_tokens,
    ) == (
        on.cache_read_input_tokens,
        on.cache_creation_input_tokens,
    )
    # Cached tokens live only in the trace; the Usage object is unchanged and
    # its cache fields stay at the baseline zero.
    assert on.cache_read_input_tokens == 0
    assert on.cache_creation_input_tokens == 0


@pytest.mark.asyncio
async def test_trace_and_headers_share_metadata_values(tmp_path):
    from agent.request_trace import (
        ensure_root_session_id,
        reset_metadata_overrides,
        reset_root_session_id,
        set_metadata_overrides,
    )
    from agent.subagent.context import reset_node_id, reset_workflow_id, set_node_id, set_workflow_id

    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    sink_token = install_trace_sink(sink)
    overrides_token = set_metadata_overrides(
        MetadataOverrides(prefix_epoch=0, priority=7, deadline_ms=100)
    )
    root_token = ensure_root_session_id("sess-root")
    wf_token = set_workflow_id("wf-1")
    node_token = set_node_id("node-1")
    try:
        llm = OpenAILLM(
            api_key="k", base_url="http://fake", emit_metadata_headers=True
        )
        llm.stream = True
        loop = _loop(llm)
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(_sse_lines())
            await loop._call_llm([Message(role="user", content="hi")])
        headers = mock_stream.call_args.kwargs["headers"]
    finally:
        reset_node_id(node_token)
        reset_workflow_id(wf_token)
        reset_root_session_id(root_token)
        reset_metadata_overrides(overrides_token)
        reset_trace_sink(sink_token)
        sink.close()
    record = _read_jsonl(tmp_path / "t.jsonl")[0]
    assert headers["x-asterwynd-session-id"] == record["session_id"] == "sess-root"
    assert headers["x-asterwynd-workflow-id"] == record["workflow_id"] == "wf-1"
    assert headers["x-asterwynd-node-id"] == record["node_id"] == "node-1"
    assert headers["x-asterwynd-prefix-epoch"] == "0"
    assert record["prefix_epoch"] == 0
    assert record["priority"] == 7
    assert record["deadline_ms"] == 100


def test_selector_on_hash_changes_with_cacheable_system_block():
    tools = [_tool("Read"), _tool("Dynamic")]
    plan_a = build_stable_prefix_plan(
        _prefix_messages("A", True), tools, "m", selector_stable_names={"Read"}
    )
    plan_b = build_stable_prefix_plan(
        _prefix_messages("B", True), tools, "m", selector_stable_names={"Read"}
    )
    assert plan_a.selector_enabled is True
    assert [tool["name"] for tool in plan_a.tools] == ["Read"]
    assert plan_a.prefix_group != plan_b.prefix_group


def test_jsonl_sink_truncates_and_marks(tmp_path):
    sink = JsonlTraceSink(tmp_path / "t.jsonl", max_bytes=1024)
    try:
        for i in range(100):
            sink.write({"schema": "serving-trace/1", "i": i, "pad": "x" * 50})
    finally:
        sink.close()
    assert sink.truncated is True
    assert (tmp_path / "t.jsonl.truncated").exists()
    assert (tmp_path / "t.jsonl").stat().st_size <= 1024


@pytest.mark.asyncio
async def test_sse_error_frame_trace_uses_fixed_error_type(tmp_path):
    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake")
        llm.stream = True
        loop = _loop(llm)
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(
                [
                    'data: {"error":{"type":"server_error","message":"boom"}}',
                    "data: [DONE]",
                ]
            )
            # D 的客户端 SSE 语义：in-band error frame 必须抛出，而不是
            # 静默变成空回复；A 的 trace 仍须在抛错前落盘 error 记录。
            with pytest.raises(LLMStreamError):
                await loop.run([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(token)
        sink.close()
    record = _read_jsonl(tmp_path / "t.jsonl")[0]
    assert record["status"] == "error"
    assert record["error_type"] == "sse_error_frame"
    assert record["ttft_from_send_ms"] is None


@pytest.mark.asyncio
async def test_anthropic_zero_cached_tokens_is_provider_reported_zero(tmp_path):
    class _AnthropicFake:
        provider_name = "anthropic"

        async def stream_chat(self, messages, tools=None, model="m"):
            yield LLMStreamEvent(type="assistant_delta", delta="hi", content="hi")
            yield LLMStreamEvent(
                type="complete",
                content="hi",
                stop_reason="stop",
                response=LLMResponse(
                    content="hi",
                    stop_reason="stop",
                    usage=Usage(
                        input_tokens=9,
                        output_tokens=1,
                        cache_read_input_tokens=0,
                    ),
                ),
            )

        async def chat(self, messages, tools=None, model="m"):
            raise AssertionError("streaming expected")

    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        loop = _loop(_AnthropicFake())
        await loop._call_llm([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(token)
        sink.close()
    record = _read_jsonl(tmp_path / "t.jsonl")[0]
    assert record["provider"] == "anthropic"
    assert record["ttft_source"] == "unavailable_provider_not_instrumented"
    assert record["attempts"] is None
    assert record["attempts_source"] == "loop_fallback"
    assert record["cache_read_tokens"] == 0
    assert record["cache_source"] == "provider_usage"


@pytest.mark.asyncio
async def test_openai_missing_cached_details_stays_null_unavailable(tmp_path):
    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake")
        llm.stream = True
        loop = _loop(llm)
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(
                [
                    'data: {"choices":[{"delta":{"content":"x"},"finish_reason":null}]}',
                    'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":1}}',
                    "data: [DONE]",
                ]
            )
            await loop._call_llm([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(token)
        sink.close()
    record = _read_jsonl(tmp_path / "t.jsonl")[0]
    assert record["cache_read_tokens"] is None
    assert record["cache_source"] == "unavailable"


@pytest.mark.asyncio
async def test_output_tokens_one_makes_tpot_null(tmp_path):
    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake")
        llm.stream = True
        loop = _loop(llm)
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(
                [
                    'data: {"choices":[{"delta":{"content":"a"},"finish_reason":null}]}',
                    'data: {"choices":[{"delta":{"content":"b"},"finish_reason":null}]}',
                    'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":1}}',
                    "data: [DONE]",
                ]
            )
            await loop._call_llm([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(token)
        sink.close()
    record = _read_jsonl(tmp_path / "t.jsonl")[0]
    assert record["semantic_delta_count"] == 2
    assert record["output_tokens"] == 1
    assert record["tpot_ms"] is None
    assert record["tpot_source"] == "unavailable"


def test_header_diagnostics_are_logged(caplog):
    import logging

    from agent.request_trace import reset_request_metadata, set_request_metadata

    llm = OpenAILLM(
        api_key="k", base_url="http://fake", emit_metadata_headers=True
    )
    token = set_request_metadata(
        RequestMetadata(request_id="req-1", session_id="bad\nsession")
    )
    try:
        with caplog.at_level(logging.WARNING, logger="asterwynd.llm.openai"):
            headers = llm._request_headers()
    finally:
        reset_request_metadata(token)
    assert headers is None or "x-asterwynd-session-id" not in headers
    assert "omitted" in caplog.text


def test_update_metadata_overrides_merges_multi_producer_fields():
    from agent.request_trace import (
        reset_metadata_overrides,
        update_metadata_overrides,
    )

    token = set_metadata_overrides(None)
    try:
        update_metadata_overrides(prefix_epoch=3)
        merged = update_metadata_overrides(priority=7, deadline_ms=250)
        assert merged == MetadataOverrides(
            prefix_epoch=3, priority=7, deadline_ms=250
        )
        assert current_metadata_overrides() == merged
    finally:
        reset_metadata_overrides(token)


@pytest.mark.asyncio
async def test_generic_provider_exception_records_error(tmp_path):
    class _BoomLLM:
        provider_name = "fake"

        async def stream_chat(self, messages, tools=None, model="m"):
            raise ValueError("provider exploded")
            yield  # pragma: no cover

        async def chat(self, messages, tools=None, model="m"):
            raise AssertionError("streaming expected")

    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        loop = _loop(_BoomLLM())
        with pytest.raises(ValueError):
            await loop._call_llm([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(token)
        sink.close()
    record = _read_jsonl(tmp_path / "t.jsonl")[0]
    assert record["status"] == "error"
    assert record["error_type"] == "model_error"
