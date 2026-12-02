# tests/agent/test_openai_stream_error.py
"""OpenAI-compatible SSE error / truncation semantics（agentic-serving-route F4）。

HTTP 200 的流式响应体里仍可能失败：error frame 或 `[DONE]` 前 EOF。这些失败
不得被当作空/半截成功回复，必须抛 `LLMStreamError`。
"""
import json
from unittest.mock import patch

import pytest

from agent.llm import LLMStreamError, SSE_STREAM_END
from agent.loop import AgentLoop
from agent.message import Message
from agent.openai_llm import OpenAILLM
from agent.request_trace import (
    JsonlTraceSink,
    ensure_root_session_id,
    install_trace_sink,
    reset_root_session_id,
    reset_trace_sink,
)
from agent.tools.registry import ToolRegistry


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


async def _collect(llm: OpenAILLM, lines: list[str]):
    events = []
    with patch("httpx.AsyncClient.stream") as mock_stream:
        mock_stream.return_value = _mock_sse_stream(lines)
        async for event in llm.stream_chat([Message(role="user", content="Hi")]):
            events.append(event)
    return events


@pytest.mark.asyncio
async def test_in_band_error_frame_raises_llm_stream_error():
    llm = OpenAILLM(api_key="test-key")
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
        'data: {"error":{"message":"request timed out","code":504}}',
    ]
    with pytest.raises(LLMStreamError) as exc_info:
        await _collect(llm, lines)
    assert exc_info.value.code == 504
    assert exc_info.value.message == "request timed out"
    assert "request timed out" in str(exc_info.value)


@pytest.mark.asyncio
async def test_error_frame_after_partial_content_does_not_complete():
    llm = OpenAILLM(api_key="test-key")
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"half"},"finish_reason":null}]}',
        'data: {"error":{"message":"upstream overloaded","code":503}}',
    ]
    events = []
    with pytest.raises(LLMStreamError):
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(lines)
            async for event in llm.stream_chat(
                [Message(role="user", content="Hi")]
            ):
                events.append(event)
    assert [event.type for event in events] == ["assistant_delta"]
    assert events[0].delta == "half"


@pytest.mark.asyncio
async def test_eof_before_done_without_finish_reason_raises():
    llm = OpenAILLM(api_key="test-key")
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"half"},"finish_reason":null}]}',
    ]
    with pytest.raises(LLMStreamError, match=r"stream ended before \[DONE\]"):
        await _collect(llm, lines)


@pytest.mark.asyncio
async def test_empty_stream_raises_instead_of_empty_success():
    llm = OpenAILLM(api_key="test-key")
    with pytest.raises(LLMStreamError, match=r"stream ended before \[DONE\]"):
        await _collect(llm, [])


@pytest.mark.asyncio
async def test_finish_reason_without_done_is_accepted():
    llm = OpenAILLM(api_key="test-key")
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
    ]
    events = await _collect(llm, lines)
    assert [event.type for event in events] == ["assistant_delta", "complete"]
    assert events[-1].response.content == "ok"
    assert events[-1].response.stop_reason == "stop"


@pytest.mark.asyncio
async def test_done_without_finish_reason_is_accepted():
    llm = OpenAILLM(api_key="test-key")
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":null}]}',
        "data: [DONE]",
    ]
    events = await _collect(llm, lines)
    assert [event.type for event in events] == ["assistant_delta", "complete"]
    assert events[-1].response.content == "ok"


@pytest.mark.asyncio
async def test_normal_stream_with_usage_and_done_still_completes():
    llm = OpenAILLM(api_key="test-key")
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"Hello"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":2}}',
        "data: [DONE]",
    ]
    events = await _collect(llm, lines)
    assert [event.type for event in events] == ["assistant_delta", "complete"]
    assert events[-1].response.content == "Hello"
    assert events[-1].response.usage.input_tokens == 11
    assert events[-1].response.usage.output_tokens == 2


@pytest.mark.asyncio
async def test_stream_events_reports_done_sentinel_explicitly():
    """基类解析器必须把 `[DONE]` 作为显式哨兵上报，而不是静默 continue。"""
    llm = OpenAILLM(api_key="test-key")
    lines = [
        'data: {"choices":[{"delta":{"content":"Hi"},"finish_reason":null}]}',
        "data: [DONE]",
        'data: {"choices":[{"delta":{"content":"ignored"},"finish_reason":null}]}',
    ]
    with patch("httpx.AsyncClient.stream") as mock_stream:
        mock_stream.return_value = _mock_sse_stream(lines)
        raw = [
            item
            async for item in llm._stream_events(
                "http://fake/v1/chat/completions", {"stream": True}
            )
        ]
    assert raw[0][1]["choices"][0]["delta"]["content"] == "Hi"
    assert raw[-1][1] is SSE_STREAM_END
    assert len(raw) == 2, "哨兵之后的字节不再解析（[DONE] 是终止符）"


@pytest.mark.asyncio
async def test_loop_records_stream_error_for_sse_error(tmp_path):
    sink = JsonlTraceSink(tmp_path / "serving_trace.jsonl")
    sink_token = install_trace_sink(sink)
    session_token = ensure_root_session_id("sess-stream-error")
    llm = OpenAILLM(api_key="test-key")
    llm.stream = True
    loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
        'data: {"error":{"message":"request timed out","code":504}}',
    ]
    try:
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(lines)
            with pytest.raises(LLMStreamError):
                await loop._call_llm([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(sink_token)
        reset_root_session_id(session_token)
        sink.close()

    records = [
        json.loads(line)
        for line in (tmp_path / "serving_trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 1
    record = records[0]
    assert record["status"] == "error"
    assert record["error_type"] == "sse_error_frame"
    assert record["session_id"] == "sess-stream-error"
    assert "request timed out" not in json.dumps(record, ensure_ascii=False)


@pytest.mark.asyncio
async def test_loop_records_truncated_stream_as_error(tmp_path):
    sink = JsonlTraceSink(tmp_path / "serving_trace.jsonl")
    sink_token = install_trace_sink(sink)
    llm = OpenAILLM(api_key="test-key")
    llm.stream = True
    loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
    lines = [
        'data: {"choices":[{"delta":{"content":"half"},"finish_reason":null}]}',
    ]
    try:
        with patch("httpx.AsyncClient.stream") as mock_stream:
            mock_stream.return_value = _mock_sse_stream(lines)
            with pytest.raises(LLMStreamError):
                await loop._call_llm([Message(role="user", content="hi")])
    finally:
        reset_trace_sink(sink_token)
        sink.close()

    records = [
        json.loads(line)
        for line in (tmp_path / "serving_trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert records[0]["error_type"] == "model_error"
    assert records[0]["finish_reason"] is None
