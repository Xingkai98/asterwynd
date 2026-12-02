# tests/agent/test_llm_serving_headers.py
"""A 契约的 header 透传补齐：vision 重试复用 request id、Anthropic 不受影响。

stream/non-stream 的 header 到达、关闭时无新 header 已分别由
`test_request_trace.py`、`test_serving_metadata.py` 与
`test_router_fake_e2e.py` 覆盖；本文件只锁任务 4.4 的两个残余边界。
"""
import httpx
import pytest

from agent.anthropic_llm import AnthropicLLM
from agent.message import ImageBlock, ImageUrl, Message
from agent.openai_llm import OpenAILLM
from agent.request_trace import (
    RequestMetadata,
    reset_request_metadata,
    set_request_metadata,
)


@pytest.mark.asyncio
async def test_vision_400_retry_reuses_same_request_id():
    seen: list[str | None] = []
    calls = {"count": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-request-id"))
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "model does not support images"}},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "ok"}, "finish_reason": "stop"}
                ]
            },
        )

    llm = OpenAILLM(
        api_key="k",
        base_url="http://fake/v1",
        emit_metadata_headers=True,
    )
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    token = set_request_metadata(RequestMetadata(request_id="req-vision"))
    try:
        response = await llm.chat(
            [
                Message(
                    role="user",
                    content=[
                        ImageBlock(
                            image_url=ImageUrl(url="data:image/png;base64,abc")
                        )
                    ],
                )
            ],
            model="unknown-model",
        )
    finally:
        reset_request_metadata(token)
        await llm.close()

    assert response.content == "ok"
    assert calls["count"] == 2
    assert seen == ["req-vision", "req-vision"]


@pytest.mark.asyncio
async def test_anthropic_stream_signature_has_no_metadata_headers():
    llm = AnthropicLLM(api_key="k", base_url="http://fake")
    calls: list[dict] = []

    async def fake_stream_events(url, json, headers=None):
        calls.append({"url": url, "headers": headers})
        if False:  # pragma: no cover - 让函数成为 async generator
            yield None

    llm._stream_events = fake_stream_events
    token = set_request_metadata(
        RequestMetadata(request_id="req-anthropic", session_id="sess")
    )
    try:
        events = [
            event
            async for event in llm.stream_chat(
                [Message(role="user", content="hi")]
            )
        ]
    finally:
        reset_request_metadata(token)
        await llm.close()

    assert len(calls) == 1
    assert calls[0]["headers"] is None
    assert events[-1].type == "complete"
