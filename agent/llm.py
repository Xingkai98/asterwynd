# agent/llm.py
import asyncio
import logging
from dataclasses import dataclass, field
from typing import Literal, Protocol, Optional, runtime_checkable, TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from agent.message import Message, ReasoningBlock

logger = logging.getLogger("asterwynd.llm")

#: SSE `data:` 行里的流结束哨兵（OpenAI 协议的 `[DONE]`）。它按约定不是 JSON，
#: 不应进 JSON 解析、更不该被记成「丢弃坏行」（issue #251）。
_SSE_STREAM_END_SENTINEL = "[DONE]"


def _is_sse_stream_end(data_str: str) -> bool:
    return data_str.strip() == _SSE_STREAM_END_SENTINEL


class _SSEStreamEndMarker:
    """Marker yielded as the ``data`` of the explicit ``[DONE]`` sentinel.

    ``_stream_events`` reports the sentinel instead of swallowing it so that
    callers can distinguish "provider finished normally" from "connection
    closed early" (agentic-serving-route F4).
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "SSE_STREAM_END"


SSE_STREAM_END = _SSEStreamEndMarker()


class LLMStreamError(RuntimeError):
    """An HTTP 200 SSE stream failed in-band.

    Raised when the provider sends an error frame inside the stream body or
    when the connection ends before ``[DONE]`` *and* before any
    ``finish_reason`` (a truncated response must not become a successful
    half-reply). ``code`` carries the provider error code when available.
    """

    def __init__(self, message: str, code: str | int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


#: HTTP error body attribute attached to ``httpx.HTTPStatusError`` (issue #304).
#: Keeps the exception type/retry semantics unchanged while preserving the
#: provider body for diagnostics.
HTTP_BODY_ATTRIBUTE = "_asterwynd_http_body"


async def raise_for_status_with_body(response: httpx.Response) -> None:
    """``response.raise_for_status()`` that preserves the response body.

    Streaming responses are not read by httpx before ``raise_for_status``;
    read the body first so ``_http_error_text`` can return it. Non-streaming
    responses are already read, and ``aread()`` is idempotent. The body is
    attached as an attribute (not wrapped/retyped) so existing 400 retry
    detection keeps working.
    """
    status = getattr(response, "status_code", None)
    if not isinstance(status, int) or status < 400:
        # MagicMock / 非标准 response：保持既有行为，不尝试读 body。
        response.raise_for_status()
        return

    try:
        await response.aread()
    except Exception:  # noqa: BLE001 - 读不到 body 不能替代原始 HTTP 错误
        pass

    body = ""
    try:
        body = response.text or ""
    except Exception:  # noqa: BLE001 - 同上
        pass

    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        try:
            setattr(exc, HTTP_BODY_ATTRIBUTE, body)
        except Exception:  # noqa: BLE001 - 属性附加失败不改变异常
            pass
        raise


@dataclass
class ToolCallDelta:
    id: str
    name: str
    arguments: str  # JSON string


@dataclass
class CachePlan:
    """Anthropic prompt-caching breakpoint plan.

    ``stable_system_block_count`` marks the last stable system block (selector
    OFF: cache covers tools + system together).  ``stable_tool_count`` marks
    the last core tool (selector ON: the varying tail invalidates the system
    breakpoint).  Only one of the two is effective per request; the plan is
    consumed by AnthropicLLM only, OpenAILLM accepts-and-ignores it.
    """

    stable_system_block_count: int = 0
    stable_tool_count: int = 0


@runtime_checkable
class LLM(Protocol):
    """LLM provider 接口"""
    async def chat(
        self,
        messages: list["Message"],
        tools: Optional[list[dict]] = None,
        model: str = "gpt-4",
    ) -> "LLMResponse":
        ...


@dataclass
class Usage:
    """LLM API token 用量"""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass
class LLMResponse:
    content: Optional[str]
    tool_calls: list[ToolCallDelta] = field(default_factory=list)
    stop_reason: Optional[str] = None
    reasoning: list["ReasoningBlock"] = field(default_factory=list)
    usage: Optional[Usage] = None

    @property
    def reasoning_text(self) -> str:
        """可展示的思维链文本（忽略 opaque 回传载荷）。"""
        return "".join(block.text for block in self.reasoning)


@dataclass
class LLMStreamEvent:
    # reasoning_delta 是思维链增量，独立于 assistant_delta（后者是可见回复的
    # 增量，消费方会写入正文）——两者混用会污染正文渲染（issue #256 D5）。
    type: Literal["assistant_delta", "reasoning_delta", "complete"]
    delta: str = ""
    content: str = ""
    stop_reason: Optional[str] = None
    response: Optional[LLMResponse] = None


class BaseLLM:
    """LLM 基类：统一构造函数、客户端管理、资源释放

    子类可设置 stream=True 启用 SSE 流式（需 provider 支持）。
    不支持的 provider 保持 stream=False，用非流式 + 长 read timeout。
    """

    stream: bool = False

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        max_tokens: int = 16384,
    ):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.max_tokens = max_tokens
        self._client: Optional[httpx.AsyncClient] = None
        self._client_lock = asyncio.Lock()

    def _get_headers(self) -> dict:
        """子类实现：返回 HTTP headers（含认证）"""
        raise NotImplementedError

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is None:
                # 流式：chunk 间隔短，用默认 read timeout
                # 非流式：大响应可能超 60s，read timeout 拉到 180s
                read_timeout = 60.0 if self.stream else 180.0
                self._client = httpx.AsyncClient(
                    headers=self._get_headers(),
                    timeout=httpx.Timeout(60.0, read=read_timeout),
                )
            return self._client

    async def _stream_events(self, url: str, json: dict, headers: dict | None = None):
        """SSE 流式请求，yield ``(event_type, data)``。

        正常事件 ``data`` 是解析后的 dict；收到 ``[DONE]`` 时 ``data`` 为
        :data:`SSE_STREAM_END` 哨兵，调用方据此区分正常结束与提前 EOF。
        """
        client = await self._get_client()
        kwargs: dict = {"json": json}
        if headers:
            # Per-request metadata headers are merged without touching the
            # shared client's base headers.
            kwargs["headers"] = headers
        async with client.stream("POST", url, **kwargs) as response:
            await raise_for_status_with_body(response)
            event_type = None
            async for line in response.aiter_lines():
                if line.startswith("event: "):
                    event_type = line[7:]
                elif line.startswith("data: "):
                    data_str = line[6:]
                    import json as _json
                    if _is_sse_stream_end(data_str):
                        # 流结束哨兵（OpenAI 的 `[DONE]`）不是 JSON，不该被记成
                        # 坏行（issue #251）。显式上报哨兵后结束解析，让调用方
                        # 能区分「正常结束」与「连接提前断开」（D / F4）。
                        yield event_type, SSE_STREAM_END
                        event_type = None
                        return
                    try:
                        data = _json.loads(data_str)
                    except _json.JSONDecodeError:
                        # 静默丢行会让同类问题无声消失（issue #249 相邻隐患）；
                        # 只补日志，不改变控制流。
                        logger.warning(
                            "Dropping unparseable SSE data line (event=%r, %d chars)",
                            event_type, len(data_str),
                        )
                        continue
                    yield event_type, data
                    event_type = None

    async def close(self):
        if self._client:
            await self._client.aclose()
            self._client = None

    async def chat(
        self,
        messages: list["Message"],
        tools: Optional[list[dict]] = None,
        model: Optional[str] = None,
    ) -> LLMResponse:
        raise NotImplementedError


# ── 视觉模型检测 ─────────────────────────────────────────────────────

VISION_MODEL_PREFIXES = (
    "gpt-4o",
    "gpt-4.1",
    "gpt-5",
    "claude-",
    "gemini-",
)


def supports_vision(model: str) -> bool:
    """检测模型是否支持视觉输入"""
    return model.startswith(VISION_MODEL_PREFIXES)


def vision_mode(model: str) -> str:
    """判断模型的视觉处理模式.

    Returns:
        "vision":     已知视觉模型，直接发送图片。
        "try_vision": 未知模型，先尝试发送图片，400 后降级重试。
    """
    return "vision" if supports_vision(model) else "try_vision"


def _messages_have_images(messages: list["Message"]) -> bool:
    """检查消息列表中是否包含 ImageBlock"""
    from agent.message import ImageBlock

    for msg in messages:
        if isinstance(msg.content, list):
            if any(isinstance(b, ImageBlock) for b in msg.content):
                return True
    return False


def _is_400_error(exc: Exception) -> bool:
    """判断异常是否为 httpx 400 错误"""
    try:
        import httpx
        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code == 400
    except ImportError:
        pass
    return False


def sanitize_payload_for_logging(payload: dict) -> dict:
    """深拷贝 payload 并替换 data:image/ URL 为占位符，避免日志泄露 base64"""
    import copy
    sanitized = copy.deepcopy(payload)
    _sanitize_object(sanitized)
    return sanitized


def _sanitize_object(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in ("url", "data") and isinstance(value, str) and value.startswith("data:image/"):
                obj[key] = "[image data omitted]"
            else:
                _sanitize_object(value)
    elif isinstance(obj, list):
        for item in obj:
            _sanitize_object(item)
