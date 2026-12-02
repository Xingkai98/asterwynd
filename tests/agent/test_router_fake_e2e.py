# tests/agent/test_router_fake_e2e.py
"""asterwynd 客户端指向 OpenAI-compatible router 的 fake 端到端测试。

router 本体在 nanoserve 仓库；这里用一个本地 ASGI fake 上游验证：
`OPENAI_BASE_URL` 指向 gateway、A 契约的 per-request metadata headers 到达，
流式内容完整，以及 in-band error / 截断流向上传播。不依赖真实网络或 nanoserve。
"""
import json

import httpx
import pytest

from agent.config import AsterwyndConfig, ServingConfig
from agent.llm import LLMStreamError
from agent.loop import AgentLoop
from agent.main import build_llm
from agent.message import Message, TextBlock
from agent.openai_llm import OpenAILLM
from agent.request_trace import ensure_root_session_id, reset_root_session_id
from agent.tools.registry import ToolRegistry


def _sse(payloads: list[dict]) -> bytes:
    lines = []
    for payload in payloads:
        lines.append(f"data: {json.dumps(payload)}\n")
        lines.append("\n")
    return "".join(lines).encode("utf-8")


_OK_EVENTS = [
    {"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
    {"choices": [{"index": 0, "delta": {"content": "Hello"}, "finish_reason": None}]},
    {"choices": [{"index": 0, "delta": {"content": " router"}, "finish_reason": None}]},
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    {
        "choices": [],
        "usage": {
            "prompt_tokens": 11,
            "completion_tokens": 2,
            "prompt_tokens_details": {"cached_tokens": 7},
        },
    },
]


class _FakeRouter:
    """Minimal OpenAI-compatible ASGI app with selectable failure modes."""

    def __init__(self, mode: str = "ok"):
        self.mode = mode
        self.requests: list[dict] = []

    async def __call__(self, scope, receive, send):
        assert scope["type"] == "http"
        body = b""
        while True:
            message = await receive()
            if message["type"] == "http.request":
                body += message.get("body", b"")
                if not message.get("more_body", False):
                    break
        self.requests.append(
            {
                "method": scope["method"],
                "path": scope["path"],
                "headers": {
                    key.decode("latin-1").lower(): value.decode("latin-1")
                    for key, value in scope["headers"]
                },
                "json": json.loads(body.decode("utf-8")) if body else None,
            }
        )
        if self.mode == "nonstream":
            status = 200
            payload = json.dumps(
                {
                    "choices": [
                        {
                            "message": {"content": "Hello nonstream"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                }
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {"type": "http.response.body", "body": payload, "more_body": False}
            )
            return

        if self.mode == "error":
            payload = _sse(
                [
                    _OK_EVENTS[0],
                    {"error": {"message": "replica overloaded", "code": 503}},
                ]
            )
        elif self.mode == "truncated":
            payload = _sse(
                [
                    _OK_EVENTS[0],
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "par"},
                                "finish_reason": None,
                            }
                        ]
                    },
                ]
            )
        else:
            payload = _sse(_OK_EVENTS) + b"data: [DONE]\n\n"
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})


def _llm_for(router: _FakeRouter, *, emit_metadata_headers: bool, stream: bool):
    llm = OpenAILLM(
        api_key="test-key",
        base_url="http://router.local/v1",
        emit_metadata_headers=emit_metadata_headers,
    )
    llm.stream = stream
    llm._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=router))
    return llm


async def _run_loop(
    router: _FakeRouter,
    *,
    emit_metadata_headers: bool = True,
    stream: bool = True,
    session_id: str = "sess-router",
):
    llm = _llm_for(
        router,
        emit_metadata_headers=emit_metadata_headers,
        stream=stream,
    )
    loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
    messages = [
        Message(
            role="system",
            content=[TextBlock(text="You are Asterwynd.", cache=True)],
        ),
        Message(role="user", content="hello"),
    ]
    session_token = ensure_root_session_id(session_id)
    try:
        response, streamed = await loop._call_llm(messages)
        return response, streamed, llm
    finally:
        reset_root_session_id(session_token)
        await llm.close()


def test_openai_base_url_env_points_to_router(monkeypatch):
    """OPENAI_BASE_URL 可直接指向 gateway/router；metadata 缺省关闭。"""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8090/v1")
    llm = build_llm("openai")
    assert llm.base_url == "http://127.0.0.1:8090/v1"
    assert llm.emit_metadata_headers is False

    enabled = build_llm(
        "openai",
        config=AsterwyndConfig(
            serving=ServingConfig(emit_metadata_headers=True)
        ),
    )
    assert enabled.emit_metadata_headers is True


@pytest.mark.asyncio
async def test_stream_through_fake_router_carries_metadata_headers():
    router = _FakeRouter("ok")
    response, streamed, llm = await _run_loop(router)

    assert streamed is True
    assert llm.base_url == "http://router.local/v1"
    assert response.content == "Hello router"
    assert response.stop_reason == "stop"

    assert len(router.requests) == 1
    request = router.requests[0]
    assert request["method"] == "POST"
    assert request["path"] == "/v1/chat/completions"
    assert request["json"]["stream"] is True
    headers = request["headers"]
    assert headers["x-asterwynd-session-id"] == "sess-router"
    assert headers["x-asterwynd-prefix-group"].startswith("sha256:")
    assert headers["x-request-id"].startswith("req-")


@pytest.mark.asyncio
async def test_nonstream_through_fake_router_carries_metadata_headers():
    router = _FakeRouter("nonstream")
    response, streamed, _ = await _run_loop(
        router,
        stream=False,
        session_id="sess-router-nonstream",
    )

    assert streamed is False
    assert response.content == "Hello nonstream"
    headers = router.requests[0]["headers"]
    assert headers["x-asterwynd-session-id"] == "sess-router-nonstream"
    assert headers["x-asterwynd-prefix-group"].startswith("sha256:")
    assert headers["x-request-id"].startswith("req-")


@pytest.mark.asyncio
async def test_metadata_default_off_sends_no_new_headers():
    router = _FakeRouter("ok")
    response, _, _ = await _run_loop(router, emit_metadata_headers=False)

    assert response.content == "Hello router"
    headers = router.requests[0]["headers"]
    assert "x-asterwynd-session-id" not in headers
    assert "x-asterwynd-prefix-group" not in headers
    assert "x-request-id" not in headers


@pytest.mark.asyncio
async def test_in_band_error_from_router_propagates():
    router = _FakeRouter("error")
    with pytest.raises(LLMStreamError) as exc_info:
        await _run_loop(router)
    assert exc_info.value.code == 503
    assert exc_info.value.message == "replica overloaded"


@pytest.mark.asyncio
async def test_truncated_stream_from_router_propagates():
    router = _FakeRouter("truncated")
    with pytest.raises(LLMStreamError, match=r"stream ended before \[DONE\]"):
        await _run_loop(router)
