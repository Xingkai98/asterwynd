# tests/agent/test_serving_metadata.py
import hashlib
from unittest.mock import patch

import pytest

from agent.config import AsterwyndConfig, ConfigError, ServingConfig, load_config
from agent.message import Message, TextBlock
from agent.openai_llm import OpenAILLM
from agent.request_trace import (
    RequestMetadata,
    build_stable_prefix_plan,
    collect_stable_system_blocks,
    set_request_metadata,
    reset_request_metadata,
)
from agent.tools.registry import ToolRegistry


def _write(tmp_path, data) -> "object":
    path = tmp_path / "asterwynd.yaml"
    path.write_text(data, encoding="utf-8")
    return path


def test_serving_config_defaults_off():
    config = load_config(config_path=None)
    assert config.serving == ServingConfig(
        trace_enabled=False,
        trace_max_bytes=10_000_000,
        emit_metadata_headers=False,
    )


def test_serving_config_parses_valid_block(tmp_path):
    path = _write(
        tmp_path,
        "serving:\n"
        "  trace_enabled: true\n"
        "  trace_max_bytes: 2048\n"
        "  emit_metadata_headers: true\n",
    )
    config = load_config(config_path=path)
    assert config.serving.trace_enabled is True
    assert config.serving.trace_max_bytes == 2048
    assert config.serving.emit_metadata_headers is True


@pytest.mark.parametrize(
    "snippet",
    [
        "serving:\n  trace_enabled: 'yes'\n",
        "serving:\n  emit_metadata_headers: 1\n",
        "serving:\n  trace_max_bytes: 100\n",
        "serving:\n  trace_max_bytes: true\n",
        "serving:\n  unknown_key: 1\n",
        "serving: []\n",
    ],
)
def test_serving_config_rejects_invalid_values(tmp_path, snippet):
    path = _write(tmp_path, snippet)
    with pytest.raises(ConfigError):
        load_config(config_path=path)


def test_build_llm_passes_emit_switch_only_when_enabled(monkeypatch):
    import agent.main as main_module

    monkeypatch.setenv("OPENAI_API_KEY", "k")
    config = AsterwyndConfig(serving=ServingConfig(emit_metadata_headers=True))
    with patch.object(main_module, "OpenAILLM") as cls:
        main_module.build_llm("openai", config=config)
    assert cls.call_args.kwargs["emit_metadata_headers"] is True

    default_config = AsterwyndConfig()
    with patch.object(main_module, "OpenAILLM") as cls:
        main_module.build_llm("openai", config=default_config)
    assert "emit_metadata_headers" not in cls.call_args.kwargs


@pytest.mark.asyncio
async def test_loop_emits_prefix_group_matching_plan():
    class _StreamCaptureLLM(OpenAILLM):
        pass

    llm = _StreamCaptureLLM(
        api_key="k", base_url="http://fake", emit_metadata_headers=True
    )
    llm.stream = True
    loop_holder = {}

    class _StreamResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"x"},"finish_reason":null}]}'
            yield 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'
            yield "data: [DONE]"

    class _Ctx:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, *args):
            pass

    messages = [
        Message(role="system", content=[TextBlock(text="stable prefix", cache=True)]),
        Message(role="user", content="hi"),
    ]
    expected = build_stable_prefix_plan(
        messages, None, llm.model, selector_stable_names=None
    ).prefix_group
    with patch("httpx.AsyncClient.stream") as mock_stream:
        mock_stream.return_value = _Ctx()
        from agent.loop import AgentLoop

        loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
        await loop._call_llm(messages)
    headers = mock_stream.call_args.kwargs["headers"]
    assert headers["x-asterwynd-prefix-group"] == expected
    assert headers["x-request-id"].startswith("req-")


def test_metadata_diagnostic_does_not_raise_for_non_ascii():
    diag = []
    metadata = RequestMetadata(request_id="req-1", session_id="会话")
    headers = metadata.to_headers(diag)
    assert "x-asterwynd-session-id" not in headers
    assert diag


# ── B: selector-on fingerprint independence from CachePlan ──────────


def test_selector_on_fingerprint_includes_cacheable_system_blocks():
    messages = [
        Message(
            role="system",
            content=[
                TextBlock(text="sys-A", cache=True),
                TextBlock(text="dynamic", cache=False),
            ],
        ),
        Message(role="user", content="hi"),
    ]
    tools = [
        {"type": "function", "function": {"name": "Read", "description": "r", "parameters": {}}},
        {"type": "function", "function": {"name": "Edit", "description": "e", "parameters": {}}},
    ]
    plan_a = build_stable_prefix_plan(
        messages, tools, "m", selector_stable_names={"Read"}
    )
    assert plan_a.selector_enabled is True
    assert [tool["name"] for tool in plan_a.tools] == ["Read"]
    assert collect_stable_system_blocks(messages) == [{"kind": "text", "text": "sys-A"}]
    assert plan_a.prefix_group == (
        "sha256:"
        + hashlib.sha256(plan_a.canonical_json().encode("utf-8")).hexdigest()
    )

    changed_messages = [
        Message(role="system", content=[TextBlock(text="sys-B", cache=True)]),
        Message(role="user", content="hi"),
    ]
    plan_b = build_stable_prefix_plan(
        changed_messages, tools, "m", selector_stable_names={"Read"}
    )
    assert plan_b.prefix_group != plan_a.prefix_group


def test_cache_plan_selector_on_still_tool_only():
    from unittest.mock import MagicMock

    from agent.tools.governance.selector import ToolSelector

    registry = ToolRegistry()
    selector = ToolSelector(embedder=MagicMock(), top_k=5)
    selector.index_tool("Read", "read files")
    selector.index_tool("Edit", "edit files")
    selector.index_tool("WebSearch", "search web")
    selector.set_stable_tools(["Read", "Edit"])
    registry.set_selector(selector)
    llm = OpenAILLM(api_key="k", base_url="http://fake")
    from agent.loop import AgentLoop

    loop = AgentLoop(llm=llm, tool_registry=registry)
    messages = [
        Message(
            role="system",
            content=[TextBlock(text="s0", cache=True), TextBlock(text="s1", cache=True)],
        ),
        Message(role="user", content="hi"),
    ]
    tools = [
        {"type": "function", "function": {"name": "Read", "description": "r", "parameters": {}}},
        {"type": "function", "function": {"name": "Edit", "description": "e", "parameters": {}}},
        {
            "type": "function",
            "function": {"name": "WebSearch", "description": "w", "parameters": {}},
        },
    ]
    plan = loop._compute_cache_plan(messages, tools=tools)
    assert plan.stable_system_block_count == 0  # Anthropic tool-only breakpoint
    assert plan.stable_tool_count == 2


# ── B: per-request metadata emission off/on and identity separation ──


class _SseResponse:
    status_code = 200

    def raise_for_status(self):
        pass

    async def aiter_lines(self):
        yield 'data: {"choices":[{"delta":{"content":"x"},"finish_reason":null}]}'
        yield 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'
        yield "data: [DONE]"


class _SseCtx:
    async def __aenter__(self):
        return _SseResponse()

    async def __aexit__(self, *args):
        pass


def _run_loop_messages():
    return [
        Message(role="system", content=[TextBlock(text="stable prefix", cache=True)]),
        Message(role="user", content="hi"),
    ]


@pytest.mark.asyncio
async def test_metadata_disabled_sends_no_headers_and_trace_flags_false(tmp_path):
    import json

    from agent.request_trace import JsonlTraceSink, install_trace_sink, reset_trace_sink

    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake")
        llm.stream = True
        from agent.loop import AgentLoop

        loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _SseCtx()
            await loop.run(_run_loop_messages(), session_id="s")
    finally:
        reset_trace_sink(token)
        sink.close()

    assert "headers" not in mock_stream.call_args.kwargs
    record = json.loads((tmp_path / "t.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert record["session_id"] == "s"  # run identity is still traced
    assert record["serving_session_id"] is None
    assert record["metadata_emitted"] is False
    assert record["prefix_epoch"] is None


@pytest.mark.asyncio
async def test_metadata_enabled_headers_and_trace_come_from_same_request(tmp_path):
    import json

    from agent.request_trace import JsonlTraceSink, install_trace_sink, reset_trace_sink

    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake", emit_metadata_headers=True)
        llm.stream = True
        from agent.loop import AgentLoop

        loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _SseCtx()
            await loop.run(_run_loop_messages(), session_id="s")
    finally:
        reset_trace_sink(token)
        sink.close()

    headers = mock_stream.call_args.kwargs["headers"]
    record = json.loads((tmp_path / "t.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert headers["x-asterwynd-session-id"] == "s"
    assert headers["x-asterwynd-prefix-epoch"] == "0"
    assert record["session_id"] == "s"
    assert record["serving_session_id"] == "s"
    assert record["metadata_emitted"] is True
    assert record["prefix_epoch"] == 0
    assert record["prefix_group"] == headers["x-asterwynd-prefix-group"]


@pytest.mark.asyncio
async def test_subagent_trace_uses_parent_session_not_subagent_id(tmp_path):
    import json

    from agent.request_trace import (
        JsonlTraceSink,
        ServingSessionState,
        install_trace_sink,
        reset_serving_session_state,
        reset_trace_sink,
        set_serving_session_state,
    )

    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    trace_token = install_trace_sink(sink)
    state_token = set_serving_session_state(
        ServingSessionState(session_id="parent-sess", owner_session_id="parent-sess", epoch=7)
    )
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake", emit_metadata_headers=True)
        llm.stream = True
        from agent.loop import AgentLoop

        child = AgentLoop(llm=llm, tool_registry=ToolRegistry(), artifact_scope_is_run=True)
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _SseCtx()
            await child.run(_run_loop_messages(), session_id="sub-7")
    finally:
        reset_serving_session_state(state_token)
        reset_trace_sink(trace_token)
        sink.close()

    headers = mock_stream.call_args.kwargs["headers"]
    record = json.loads((tmp_path / "t.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert headers["x-asterwynd-session-id"] == "parent-sess"
    assert headers["x-asterwynd-prefix-epoch"] == "7"
    # Run identity (subagent id) is separate from the serving session, and the
    # wire header/trace serving_session_id both use the parent session.
    assert record["session_id"] == "sub-7"
    assert record["serving_session_id"] == "parent-sess"
    assert record["metadata_emitted"] is True
    assert record["prefix_epoch"] == 7


@pytest.mark.asyncio
async def test_child_without_parent_state_sends_no_session_or_epoch(tmp_path):
    import json

    from agent.request_trace import JsonlTraceSink, install_trace_sink, reset_trace_sink

    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    token = install_trace_sink(sink)
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake", emit_metadata_headers=True)
        llm.stream = True
        from agent.loop import AgentLoop

        child = AgentLoop(llm=llm, tool_registry=ToolRegistry(), artifact_scope_is_run=True)
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _SseCtx()
            await child.run(_run_loop_messages(), session_id="sub-9")
    finally:
        reset_trace_sink(token)
        sink.close()

    headers = mock_stream.call_args.kwargs["headers"]
    assert "x-asterwynd-session-id" not in headers
    assert "x-asterwynd-prefix-epoch" not in headers
    record = json.loads((tmp_path / "t.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert record["session_id"] is None  # never the subagent id
    assert record["serving_session_id"] is None
    assert record["metadata_emitted"] is False
    assert record["prefix_group"] == headers["x-asterwynd-prefix-group"]


@pytest.mark.asyncio
async def test_metadata_disabled_trace_export_omits_session_and_epoch(tmp_path):
    from benchmarks.serving_workload import export_workloads_from_trace, load_serving_workload
    from agent.request_trace import JsonlTraceSink, install_trace_sink, reset_trace_sink

    trace_path = tmp_path / "serving_trace.jsonl"
    sink = JsonlTraceSink(trace_path)
    token = install_trace_sink(sink)
    try:
        llm = OpenAILLM(api_key="k", base_url="http://fake")  # metadata headers off
        llm.stream = True
        from agent.loop import AgentLoop

        loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _SseCtx()
            await loop.run(_run_loop_messages(), session_id="live-session")
    finally:
        reset_trace_sink(token)
        sink.close()

    manifest = export_workloads_from_trace(trace_path, tmp_path / "out", name="off")
    workload = load_serving_workload(tmp_path / "out" / manifest["parts"][0]["file"])
    request = workload.requests[0]
    assert request.session_id is None  # no fallback to "live-session"
    assert request.prefix_epoch is None
