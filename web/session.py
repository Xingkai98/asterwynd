# web/session.py
"""Session manager: one AgentLoop + message history per browser session."""
import asyncio
import inspect
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from agent.anthropic_llm import is_reasoning_disabled, set_reasoning_disabled
from agent.approval import (
    ApprovalDecisionStatus,
    ApprovalRequest,
    ApprovalResponse,
    FailClosedApprovalHandler,
)
from agent.question import FailClosedQuestionHandler, Question, QuestionAnswer
from agent.config import (
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE,
    DEFAULT_QUESTION_TIMEOUT_SECONDS,
    AsterwyndConfig,
    append_sidecar_workspace,
)
from agent.cost_tracker import CostLedger, DailyBudgetExceeded, default_ledger_path
from agent.llm import HTTP_BODY_ATTRIBUTE
from agent.loop import AgentLoop
from agent.message import Message, extract_text, repair_tool_call_pairing
from agent.mcp import build_mcp_manager
from agent.run_identity import new_run_id, new_session_id
from agent.run_config import AgentMode, AgentRunConfig, ModePolicy, parse_agent_mode
from agent.session import (
    KIND_CHAT,
    KIND_ROOM_MEMBER,
    SessionSnapshot,
    SessionStore,
    new_internal_session_id,
)
from agent.trace_recorder import iter_failure_steps
from agent.skills import SkillRuntime
from agent.subagent.manager import SubAgentManager
from agent.tools.factory import build_default_tool_registry, build_sandbox_from_config
from agent.workspace_policy import WorkspacePolicy, is_sensitive_root
from agent.hooks.manager import HookManager
from agent.memory.manager import MemoryManager
from agent.hooks.builtin import TracingHook
from agent.team.runner import (
    DEFAULT_TURN_TIMEOUT_SECONDS,
    ProgressCallback,
    SessionRunner,
    TurnOutcome,
    is_silent,
)
from web.debug_hook import DebugHook
from web.followup_queue import FollowupQueue, PendingUserMessage
from web.session_trace import WebRunTrace

logger = logging.getLogger("asterwynd.web.session")

#: Web error event 中 provider body 的展示上限（issue #304）。
LLM_ERROR_DETAIL_LIMIT = 4096

#: 群聊共享日志允许的 provider 错误类型（未知一律 ``unknown``）。
#: 只允许固定枚举，避免 provider 控制的自由文本进入共享房间日志。
SAFE_LLM_ERROR_TYPES = frozenset({
    "invalid_request_error",
    "authentication_error",
    "permission_error",
    "not_found_error",
    "request_too_large",
    "rate_limit_error",
    "api_error",
    "overloaded_error",
    "billing_error",
})


def _bounded_text(text: str, limit: int = LLM_ERROR_DETAIL_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "…[truncated]"


def _normalize_queue_images(raw_images) -> tuple[dict, ...]:
    """Normalize chat ``images`` payload into a tuple of dicts."""
    if not isinstance(raw_images, (list, tuple)):
        return ()
    return tuple(dict(img) for img in raw_images if isinstance(img, dict))


def _normalize_queue_message(content, raw_images) -> PendingUserMessage | None:
    text = content.strip() if isinstance(content, str) else ""
    images = _normalize_queue_images(raw_images)
    if not text and not images:
        return None
    return PendingUserMessage(content=text, images=images)


def _run_in_progress_payload() -> dict:
    return {
        "type": "error",
        "data": {
            "message": "another run is already in progress",
            "code": "run_in_progress",
        },
    }


async def _send_receipt(channel, handle, payload: dict) -> None:
    """Point-send a receipt that survives receiver cancellation at run boundary.

    ``asyncio.shield`` alone raises ``CancelledError`` immediately to the outer
    task; we explicitly await the shielded send before propagating cancellation
    so an accepted queued message's ``message_queued`` receipt is not lost.
    """
    send_task = asyncio.create_task(channel.send_to(handle, payload))
    try:
        await asyncio.shield(send_task)
    except asyncio.CancelledError:
        try:
            await send_task
        except Exception:  # noqa: BLE001
            pass
        raise
    except Exception:  # noqa: BLE001 - send_to swallows; defensive
        logger.debug("receipt send failed", exc_info=True)


def _group_failure_summary(data: dict) -> str:
    """群聊共享日志用的固定摘要：只含 HTTP 状态 + 已知错误类型枚举。"""
    status = data.get("status_code")
    if not isinstance(status, int):
        return ""
    error_type = "unknown"
    detail = data.get("detail")
    if isinstance(detail, str) and detail:
        try:
            parsed = json.loads(detail)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            error = parsed.get("error")
            if isinstance(error, dict):
                candidate = error.get("type")
                if isinstance(candidate, str) and candidate in SAFE_LLM_ERROR_TYPES:
                    error_type = candidate
    return f"HTTP {status} ({error_type})"


def _history_tool_calls(message) -> list[dict] | None:
    """历史补发用的 ``tool_calls`` 投影：只发 ``id`` 与 ``name``。

    ``role: "tool"`` 的历史消息只带 ``tool_call_id``（``Message`` 没有工具名字段），
    所以工具名必须从**前一条 assistant 消息**的 ``tool_calls`` 里按 id 反查。没有这份
    投影，重连后前端只能把每个工具结果渲染成无法分辨的「工具结果」行。

    只发 id/name 是刻意的：``arguments`` 在 line 上的量级不可控（``Write`` 的内容可达
    数 MB），而历史补发是重连首屏的关键路径，不该为参数再传一份。
    """
    calls = getattr(message, "tool_calls", None) or []
    projected = [
        {"id": call.id, "name": call.name}
        for call in calls
        if getattr(call, "id", None)
    ]
    return projected or None


def build_history_payload(session: "AgentSession") -> dict:
    """把 session 的消息历史序列化为前端可渲染的文本事件。

    历史消息的 content 用 ``extract_text`` 提取纯文本（图片 block 无文本则
    略过），供恢复连接后前端渲染，避免前端拿到内部 block 结构。

    从快照恢复的会话在首次 run 前 ``session.messages`` 为空，历史还在
    ``resume_snapshot.messages``（恢复上下文由 AgentLoop 首次 run 时重建），
    因此这里回退用快照历史渲染。
    """
    if not session.messages and session.resume_snapshot is not None:
        # 只读展示修复：重启后首次连接、尚未发起新 run 时也能看到合成结果。
        # repair 是纯函数；不修改 resume_snapshot，也不发事件/落盘。
        messages = repair_tool_call_pairing(session.resume_snapshot.messages).messages
    else:
        messages = session.messages
    return {
        "type": "session_history",
        "data": {
            "session_id": session.session_id,
            "messages": [
                {
                    "role": message.role,
                    "content": extract_text(message.content),
                    # 思维链必须随历史一起补发，否则重连后前端重绘时折叠区消失
                    # （issue #256 D9）。opaque 不外发，前端只需要可展示文本。
                    "reasoning": message.reasoning_text or None,
                    # 工具行要显示真名：见 ``_history_tool_calls``。
                    "tool_call_id": message.tool_call_id,
                    "tool_calls": _history_tool_calls(message),
                }
                for message in messages
            ],
        },
    }


def build_timeline_payload(session: "AgentSession") -> dict:
    """Shape a session's tool-call timeline for the debug UI.

    Reuses the TracingHook's per-execution records (``tool_name``,
    ``duration_ms``, ``success``). In-flight entries (``duration_ms == 0``,
    pre-set by ``before_tool_execute``) are filtered out; settled calls are
    returned sorted by duration descending with the original execution ``index``
    preserved and a ``bar_pct`` width for the frontend. All shaping lives in the
    backend so it is unit-testable; the frontend only renders.
    """
    hook = next(
        (h for h in session.agent.hooks.hooks if isinstance(h, TracingHook)),
        None,
    )
    calls = hook.calls if hook is not None else []
    settled = [(i, c) for i, c in enumerate(calls) if c.duration_ms > 0]
    if not settled:
        return {
            "session_id": session.session_id,
            "total_calls": 0,
            "max_duration_ms": 0.0,
            "calls": [],
        }
    max_duration = max(c.duration_ms for _, c in settled)
    ordered = sorted(settled, key=lambda ic: ic[1].duration_ms, reverse=True)
    return {
        "session_id": session.session_id,
        "total_calls": len(ordered),
        "max_duration_ms": max_duration,
        "calls": [
            {
                "index": orig_index,
                "tool_name": c.tool_name,
                "duration_ms": c.duration_ms,
                "success": c.success,
                "arguments": c.arguments,
                "bar_pct": round(c.duration_ms / max_duration * 100, 1),
            }
            for orig_index, c in ordered
        ],
    }


# pending 交互超时缺省直接取 ``WebConfig`` 的单一来源常量（Q1/D6），避免 600/300
# 在 config 与 session 两处各自漂移（见 ``__init__`` 的 timeout_seconds 默认值）。


@dataclass
class _PendingInteraction:
    """一条等待用户响应的 pending 交互：稳定 id + future + 可重放载荷。

    ``payload`` 是建立时的 ``to_event_data()`` 快照，供 WebSocket 重连补发；
    它与 id 存在同一对象里，读取时一次取整条记录，不存在「读到 id、读不到载荷」
    的中间态（M7）。
    """

    interaction_id: str
    future: asyncio.Future
    payload: dict


class WebApprovalHandler:
    def __init__(
        self,
        session_id: str,
        *,
        timeout_seconds: float | None = DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    ):
        self.session_id = session_id
        #: 总等待时长（秒）；``None`` 表示不设超时（仅供测试/特殊场景）。
        self.timeout_seconds = timeout_seconds
        self._pending: _PendingInteraction | None = None

    @property
    def pending_approval_id(self) -> str | None:
        if self._pending is None:
            return None
        return self._pending.interaction_id

    def pending_approval_payload(self) -> tuple[str, dict] | None:
        """原子返回 ``(approval_id, payload)`` 快照；无 pending 时返回 ``None``。

        已 resolve（作答/超时/fail_pending）的 pending 不再算 pending——即使
        ``_pending`` 尚未在 ``finally`` 里清空，也不能被补发出去（终态单向推进）。
        """
        pending = self._pending
        if pending is None or pending.future.done():
            return None
        return pending.interaction_id, dict(pending.payload)

    async def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
        if self._pending is not None:
            return ApprovalResponse(
                approval_id=request.approval_id,
                status=ApprovalDecisionStatus.UNAVAILABLE,
                reason="another approval request is already pending",
            )
        future: asyncio.Future[ApprovalResponse] = asyncio.get_running_loop().create_future()
        self._pending = _PendingInteraction(
            interaction_id=request.approval_id,
            future=future,
            payload=request.to_event_data(),
        )
        try:
            if self.timeout_seconds is None:
                return await future
            return await asyncio.wait_for(future, timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            # fail-closed：超时绝不等于「同意」，绝不放行不可逆操作（调研 finding 7/8）。
            return ApprovalResponse(
                approval_id=request.approval_id,
                status=ApprovalDecisionStatus.UNAVAILABLE,
                reason=f"approval timed out after {self.timeout_seconds}s",
            )
        finally:
            if self._pending is not None and self._pending.interaction_id == request.approval_id:
                self._pending = None

    def submit_response(self, approval_id: str, decision: str) -> bool:
        if self._pending is None or self._pending.interaction_id != approval_id:
            return False
        future = self._pending.future
        if future.done():
            return False
        normalized = decision.strip().lower()
        if normalized in {"approved", "approve", "allow", "yes", "y"}:
            status = ApprovalDecisionStatus.APPROVED
            reason = "approved by web user"
        else:
            status = ApprovalDecisionStatus.DENIED
            reason = "denied by web user"
        future.set_result(
            ApprovalResponse(
                approval_id=approval_id,
                status=status,
                reason=reason,
            )
        )
        return True

    def fail_pending(self, reason: str) -> None:
        pending = self._pending
        if pending is None:
            return
        if not pending.future.done():
            pending.future.set_result(
                ApprovalResponse(
                    approval_id=pending.interaction_id,
                    status=ApprovalDecisionStatus.UNAVAILABLE,
                    reason=reason,
                )
            )


class WebQuestionHandler:
    def __init__(
        self,
        session_id: str,
        *,
        timeout_seconds: float | None = DEFAULT_QUESTION_TIMEOUT_SECONDS,
    ):
        self.session_id = session_id
        self.timeout_seconds = timeout_seconds
        self._pending: _PendingInteraction | None = None
        self._event_sender = None

    def set_event_sender(self, sender):
        self._event_sender = sender

    @property
    def pending_question_id(self) -> str | None:
        return self._pending.interaction_id if self._pending else None

    def pending_question_payload(self) -> tuple[str, dict] | None:
        """原子返回 ``(question_id, payload)`` 快照；无 pending 时返回 ``None``。"""
        pending = self._pending
        if pending is None or pending.future.done():
            return None
        return pending.interaction_id, dict(pending.payload)

    async def ask_question(self, question: Question) -> QuestionAnswer:
        if self._pending is not None:
            return QuestionAnswer(
                question_id=question.question_id,
                answer="[Error: another question is already pending]",
            )
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending = _PendingInteraction(
            interaction_id=question.question_id,
            future=future,
            payload=question.to_event_data(),
        )
        if self._event_sender:
            self._event_sender({"type": "user_question", "data": question.to_event_data()})
        try:
            if self.timeout_seconds is None:
                return await future
            return await asyncio.wait_for(future, timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            return QuestionAnswer(
                question_id=question.question_id,
                answer=f"[Error: question timed out after {self.timeout_seconds}s]",
            )
        finally:
            if self._pending and self._pending.interaction_id == question.question_id:
                self._pending = None

    def submit_answer(self, question_id: str, answer: str) -> bool:
        if self._pending is None or self._pending.interaction_id != question_id:
            return False
        future = self._pending.future
        if future.done():
            return False
        future.set_result(QuestionAnswer(question_id=question_id, answer=answer))
        return True

    def fail_pending(self, reason: str) -> None:
        pending = self._pending
        if pending is None:
            return
        if not pending.future.done():
            pending.future.set_result(
                QuestionAnswer(
                    question_id=pending.interaction_id,
                    answer=f"[Error: {reason}]",
                )
            )


class ConnectionHandle:
    """一条 WebSocket 连接在 session 事件出口上的句柄（D3）。

    出口按句柄而不是裸 callable 管理连接：per-connection detach（M2）与定点发送
    （M3，run 占用错误只回发起连接）都需要「能定位到具体连接」。``detach()``
    是幂等的，重复调用不报错。
    """

    def __init__(self, send, *, label: str = ""):
        self.send = send
        self.label = label
        self._channel: "SessionEventChannel | None" = None
        self._detached = False

    @property
    def detached(self) -> bool:
        return self._detached

    def detach(self) -> None:
        """把本连接从事务出口摘掉（幂等）。"""
        self._detached = True
        channel = self._channel
        if channel is not None:
            channel.detach(self)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"ConnectionHandle(label={self.label!r}, detached={self._detached})"


class SessionEventChannel:
    """session 级、跨 run 存活的 run 事件出口（D3/D7）。

    与 ``GraphEventForwarder`` 的区别：

    - forwarder 的 sink 语义是「同步、绝不抛、失败即丢 + 按 workflow 分桶合并」，
      适合可观测性的图快照；run 事件需要**顺序投递**与 per-connection 失败感知，
      因此单独实现而不是把合并逻辑硬塞进 run 事件路径。
    - 出口支持**多订阅者广播**（D7）：同一 session 的多 tab / 多设备都收到事件，
      某条连接断开只把自己摘掉，不影响其他连接。``GraphEventForwarder.rebind``
      是最后连接胜出，沿用会导致第二个 tab 抢走第一个的事件流。
    - ``send_to`` 提供**定点发送**：``run_session`` 早期返回的「另一个 run 正在
      执行」错误只回发起连接，走广播会让别的 tab 莫名出现错误消息（M3）。

    ``broadcast`` 永不抛：单条连接失败只摘该连接，drain 循环因此可以「永不退出、
    永远消费 queue」（M2），断连期间事件被丢弃而不是无界堆积。
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._handles: list[ConnectionHandle] = []

    @property
    def handles(self) -> tuple[ConnectionHandle, ...]:
        return tuple(self._handles)

    def __len__(self) -> int:
        return len(self._handles)

    def attach(self, handle: ConnectionHandle) -> ConnectionHandle:
        if handle._channel is self and not handle.detached:
            return handle
        if handle not in self._handles:
            self._handles.append(handle)
        handle._channel = self
        handle._detached = False
        return handle

    def detach(self, handle: ConnectionHandle) -> None:
        try:
            self._handles.remove(handle)
        except ValueError:
            pass
        handle._detached = True

    def detach_all(self) -> None:
        """session 被移除（reset / hub DELETE）时统一摘掉所有连接（M11/D8）。"""
        for handle in self._handles:
            handle._detached = True
            handle._channel = None
        self._handles.clear()

    async def broadcast(self, payload: dict) -> int:
        """把事件投给当前所有已绑定连接，返回成功条数。永不抛。"""
        delivered = 0
        for handle in list(self._handles):
            if handle.detached:
                continue
            try:
                await handle.send(payload)
                delivered += 1
            except Exception as exc:  # noqa: BLE001 - 断连只是这条连接没了，绝不能打断 run
                logger.info(
                    "session %s: sender dropped (%s): %s",
                    self.session_id,
                    handle.label or "ws",
                    exc,
                )
                self.detach(handle)
        return delivered

    async def send_to(self, handle: ConnectionHandle | None, payload: dict) -> bool:
        """定点发送给一条连接（M3）。句柄不可用时返回 ``False``，不抛。"""
        if handle is None or handle.detached:
            return False
        try:
            await handle.send(payload)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "session %s: point send failed (%s): %s",
                self.session_id,
                handle.label or "ws",
                exc,
            )
            self.detach(handle)
            return False


class ProgressObserver:
    """把 AgentLoop 事件/钩子归一成无内容的成员进度信号（群聊状态栏用）。

    实现 ``Hook`` 的全部 7 个方法；``after_llm_call`` / ``on_error`` 为 no-op
    （``on_error`` 也会在工具异常时触发，不能当 run 终态）。``on_loop_event`` 由
    ``_run_session_locked`` 的 ``on_event`` 闭包旁路调用，**每个 LLM 调用最多发一个**
    ``assistant_delta`` / ``reasoning_delta`` 信号，且不携带任何文本内容。

    回调异常只记日志，绝不影响 run；observer 是逐 run 新实例，由 run 的 finally 摘除。
    """

    def __init__(self, progress: ProgressCallback) -> None:
        self._progress = progress
        self._saw_delta = False
        self._saw_reasoning = False

    async def _emit(self, kind: str, data: dict | None = None) -> None:
        try:
            await self._progress(kind, data or {})
        except Exception:  # noqa: BLE001 - 进度失败不得影响成员 run
            logger.exception("member progress callback failed (ignored)")

    async def on_run_started(self, run_config) -> None:
        await self._emit("run_started")

    async def before_iteration(self, iteration, messages) -> None:
        self._saw_delta = False
        self._saw_reasoning = False
        await self._emit("iteration_started", {"iteration": iteration})

    async def after_llm_call(self, response) -> None:
        return None

    async def before_tool_execute(self, tool_call) -> None:
        await self._emit("tool_started", {
            "tool_id": getattr(tool_call, "id", ""),
            "tool_name": getattr(tool_call, "name", ""),
        })

    async def after_tool_execute(self, tool_call, result, error_type=None) -> None:
        await self._emit("tool_finished", {
            "tool_id": getattr(tool_call, "id", ""),
            "tool_name": getattr(tool_call, "name", ""),
        })

    async def on_error(self, error) -> None:
        return None

    async def on_completion(self, result) -> None:
        await self._emit("run_completed")

    async def on_loop_event(self, event_type: str, data: dict) -> None:
        if event_type == "assistant_delta":
            if not self._saw_delta:
                self._saw_delta = True
                await self._emit("assistant_delta")
        elif event_type == "reasoning_delta":
            if not self._saw_reasoning:
                self._saw_reasoning = True
                await self._emit("reasoning_delta")
        elif event_type == "assistant_stream_complete":
            await self._emit("stream_complete")


class UnavailableApprovalHandler(FailClosedApprovalHandler):
    """群内会话（``kind: room_member``）的审批出口（Decision 9）。

    按 fail-closed **立即**判定不可用，不建立交互式 pending——群聊轮次可能无人
    值守，走 ``WebApprovalHandler``（缺省 600s）会把整轮阻塞到超时。
    保留 web 侧 handler 的空实现面（``fail_pending`` 等），使 ``reset`` / run 结束
    的既有清理路径不需要为内部会话分叉。
    """

    def fail_pending(self, reason: str) -> None:  # pragma: no cover - 无 pending 可失败
        return None

    def submit_response(self, approval_id: str, decision: str) -> bool:
        return False

    @property
    def pending_approval_id(self) -> str | None:
        return None

    def pending_approval_payload(self) -> tuple[str, dict] | None:
        return None


class UnavailableQuestionHandler(FailClosedQuestionHandler):
    """群内会话的提问出口：立即返回不可用（且该会话本就不注册 ask 类工具）。"""

    def set_event_sender(self, sender) -> None:
        return None

    def fail_pending(self, reason: str) -> None:  # pragma: no cover
        return None

    def submit_answer(self, question_id: str, answer: str) -> bool:
        return False

    @property
    def pending_question_id(self) -> str | None:
        return None

    def pending_question_payload(self) -> tuple[str, dict] | None:
        return None


def fail_pending_interactions(session: "AgentSession", reason: str) -> None:
    """立刻把该 session 的全部 pending 交互判失败（reset/cancel/run 结束）。"""
    session.approval_handler.fail_pending(reason)
    session.question_handler.fail_pending(reason)


async def route_interaction_message(
    session: "AgentSession",
    raw: dict,
    channel: SessionEventChannel,
    *,
    handle: ConnectionHandle | None = None,
) -> bool:
    """把一条客户端消息路由给 session 的 pending 交互（Q3：所有路径共用一份逻辑）。

    返回 ``True`` 表示已处理；``False`` 表示不属于交互消息，调用方自行处理。

    终态一律经 ``channel`` 广播：run 存活时（``agent/loop.py`` 发终态）与 run
    不在时的 inline 回执必须行为一致，不能出现「run 活着其他端卡片失效、run
    结束其他端卡片停在 pending」的不一致（grill Q3）。
    """
    msg_type = raw.get("type")
    if msg_type == "approval_response":
        approval_id = str(raw.get("approval_id", "")).strip()
        decision = str(raw.get("decision", "")).strip()
        accepted = session.approval_handler.submit_response(approval_id, decision)
        await _deliver_interaction_receipt(
            channel,
            handle,
            accepted=accepted,
            payload={
                "type": "approval_response",
                "data": {
                    "approval_id": approval_id,
                    "status": "received" if accepted else "unavailable",
                    "reason": "received" if accepted else "no matching pending approval",
                    "session_id": session.session_id,
                },
            },
        )
        return True
    if msg_type == "user_answer":
        question_id = str(raw.get("question_id", "")).strip()
        answer = str(raw.get("answer", "")).strip()
        accepted = session.question_handler.submit_answer(question_id, answer)
        await _deliver_interaction_receipt(
            channel,
            handle,
            accepted=accepted,
            payload={
                "type": "user_answer",
                "data": {
                    "question_id": question_id,
                    "status": "received" if accepted else "unavailable",
                    "session_id": session.session_id,
                },
            },
        )
        return True
    if msg_type == "ping":
        await channel.send_to(handle, {"type": "pong"})
        return True
    return False


async def _deliver_interaction_receipt(
    channel: SessionEventChannel,
    handle: ConnectionHandle | None,
    *,
    accepted: bool,
    payload: dict,
) -> None:
    """投递作答回执：**被接受**的广播给所有连接，**被拒绝**的只回提交者。

    为什么区别对待（终态单调，调研 finding 8 / design Risks）：广播「被拒绝」的回执
    会把**已经收到终态**的连接也改写掉——先答者胜出后，落败者在另一个 tab 再点一次，
    所有连接（含胜出方）都会收到 `unavailable`，前端把胜出方卡片从「approved」改成
    「unavailable」，用户看到「自己批准过的卡片被判为不可用」，而工具其实已经执行。
    被拒绝的回执是「你这条提交没有生效」的**定向错误应答**，不是该审批的状态变更，
    因此只回提交者；被接受的才是全 session 共享的终态，按 Q3 广播（run 内 / run 外
    两条路径都走这里，行为一致）。
    """
    if accepted or handle is None:
        await channel.broadcast(payload)
        return
    await channel.send_to(handle, payload)


def build_pending_interaction_payloads(session: "AgentSession") -> list[dict]:
    """ws 重连补发的 pending 交互卡片列表（tasks 3.1/D4）。

    读取两个 handler 的**原子快照**（``(id, payload)`` 一次取整条记录），因此不会
    读到「有 id 无载荷」的中间态（M7）。已作答/已超时/已失败的 pending 不在此列
    （handler 侧按 future.done() 过滤），守住「已决请求不重放」的安全线。

    提问与审批在同一 session 内互斥（同一时刻最多一个 pending），顺序不影响语义。
    """
    payloads: list[dict] = []
    # 访问器返回的已经是载荷副本（见 ``pending_*_payload``），直接在其上补 session_id。
    question = session.question_handler.pending_question_payload()
    if question is not None:
        _, data = question
        data["session_id"] = session.session_id
        payloads.append({"type": "user_question", "data": data})
    approval = session.approval_handler.pending_approval_payload()
    if approval is not None:
        _, data = approval
        data["session_id"] = session.session_id
        payloads.append({"type": "approval_request", "data": data})
    return payloads


#: 快照合并的时间窗（Q4）：窗内同一 workflow 只保留**最新**一帧。
GRAPH_SNAPSHOT_WINDOW_S = 0.1


def _is_terminal_snapshot(data: dict) -> bool:
    """终态快照要**立即**发（Q4），不参与时间窗合并。

    ``running``/``declared`` 是过程态；其余（``completed``/``failed``/``cancelled``/
    ``budget_exceeded``/``graph_recursion_exceeded``）都是图停下的状态。
    """
    from agent.subagent.scheduler import _SNAPSHOT_TERMINAL_STATUSES

    return data.get("status") in _SNAPSHOT_TERMINAL_STATUSES


class GraphEventForwarder:
    """session 级 workflow 图事件出口（Q1 方案 A + Q4 合并 + Q11 隔离）。

    为什么不能复用 ``web/session.py`` 的 per-run queue（决策 3）：那个 queue 是
    ``_run_session_locked`` 的函数局部变量，消费者是同函数内的 drain 循环——父 run
    一结束 drain 就退出。``StartWorkflow(wait=false)`` 起的后台图在父 run 返回后仍在
    跑，往那个 queue 里 put 没人消费，快照全丢。

    本对象**持有 session 而非某次 run 的 queue**，因此跨 run 存活；``rebind()`` 让
    ws 重连把新的 ``ws_send`` 接上同一个 forwarder（Q1 的实现细节：重连走
    ``resume_session_async`` 命中内存 session，拿到的是同一个 ``AgentSession``）。

    两个硬约束：

    - **永不抛**（Q11）：send 异常一律吞掉。调用点全在节点任务的调用栈里，漏出去
      会被 ``_run_node`` 的 ``except Exception`` 吞成「节点 failed」。
    - **按 workflow 分桶合并**（Q4）：窗内只留每个 workflow 的最新快照，避免一张
      50 节点图推 150 次、3–4 MB 出流量。
    """

    def __init__(
        self,
        *,
        session_id: str,
        ws_send=None,
        window_s: float = GRAPH_SNAPSHOT_WINDOW_S,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.session_id = session_id
        self._ws_send = ws_send
        self._window_s = window_s
        self._loop = loop
        #: workflow_id -> 待发快照（合并缓冲，只留最新）
        self._pending: dict[str, dict] = {}
        #: 每个 workflow 的定时 flush 任务（窗口到点自动送出）
        self._flush_handles: dict[str, asyncio.TimerHandle] = {}
        #: 在途发送任务（``flush()`` 等它们收尾；失败已被 ``_swallow`` 吞掉）
        self._in_flight: set[asyncio.Task] = set()
        self._detached = False

    # -- 绑定生命周期 -------------------------------------------------------

    def rebind(self, ws_send) -> None:
        """ws 重连：把新的 ``ws_send`` 接上同一个 forwarder（Q1）。"""
        self._ws_send = ws_send
        self._detached = False

    def detach(self) -> None:
        """``reset`` 路径摘掉 sender（Q1）：之后的事件静默丢弃。"""
        self._detached = True
        self._ws_send = None
        for handle in self._flush_handles.values():
            handle.cancel()
        self._flush_handles.clear()
        self._pending.clear()

    # -- sink 接口（scheduler 调用，必须同步返回、绝不抛） ------------------

    def __call__(self, event_type: str, data: dict) -> None:
        try:
            payload = self._build_payload(event_type, data)
            if payload is None:
                return
            if event_type == "workflow_started" or _is_terminal_snapshot(data):
                # 「开一张新图」与「图停下」都不能被合并吃掉（Q4：终态立即发）。
                # 终态还要**顶掉**该 workflow 的待发过程态：一帧更旧的 running 快照
                # 绝不能排在终态之后到达（前端会把图倒退回 running）。
                self._drop_pending(payload["data"].get("workflow_id"))
                self._send_now(payload)
                return
            self._queue_coalesced(payload)
        except Exception:  # noqa: BLE001 - 可观测性通道绝不打断执行（Q11）
            logger.debug("graph event dropped", exc_info=True)

    def _build_payload(self, event_type: str, data: dict) -> dict | None:
        if self._detached or self._ws_send is None:
            return None
        if not isinstance(data, dict):
            return None
        # Q8：沿用既有两层形状 ``{"type": ..., "data": {...}}``，归属字段进 ``data``。
        payload = dict(data)
        payload["session_id"] = self.session_id
        payload.setdefault("timestamp", time.time())
        return {"type": event_type, "data": payload}

    # -- 合并缓冲（Q4） -----------------------------------------------------

    def _queue_coalesced(self, payload: dict) -> None:
        workflow_id = str(payload["data"].get("workflow_id") or "")
        self._pending[workflow_id] = payload
        if workflow_id in self._flush_handles:
            return
        handle = self._get_loop().call_later(self._window_s, self._flush_one, workflow_id)
        self._flush_handles[workflow_id] = handle

    def _drop_pending(self, workflow_id) -> None:
        """丢弃某个 workflow 的待发快照与其定时 flush（被更新的帧取代）。"""
        key = str(workflow_id or "")
        handle = self._flush_handles.pop(key, None)
        if handle is not None:
            handle.cancel()
        self._pending.pop(key, None)

    def _flush_one(self, workflow_id: str) -> None:
        self._flush_handles.pop(workflow_id, None)
        payload = self._pending.pop(workflow_id, None)
        if payload is not None:
            self._send_now(payload)

    def _get_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:  # 无事件循环的同步上下文
                self._loop = asyncio.get_event_loop()
        return self._loop

    def _send_now(self, payload: dict) -> None:
        """送出：``ws_send`` 是 async callable，这里 fire-and-forget。

        失败一律吞（Q11）。用 ``ensure_future`` 而不是 await——scheduler 的 sink
        调用点是同步的，且推送绝不能让节点任务等待网络。
        """
        send = self._ws_send
        if send is None or self._detached:
            return
        try:
            result = send(payload)
        except Exception:  # noqa: BLE001 - 同步抛出的 send 同样吞掉
            logger.debug("graph event send failed", exc_info=True)
            return
        if asyncio.iscoroutine(result):
            task = asyncio.ensure_future(result)
            self._in_flight.add(task)
            task.add_done_callback(self._in_flight.discard)
            task.add_done_callback(self._swallow)

    @staticmethod
    def _swallow(task: "asyncio.Task") -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.debug("graph event send failed: %s", exc)

    # -- 测试/收尾用的显式 flush -------------------------------------------

    async def flush(self) -> None:
        """清空合并缓冲并等待在途发送（测试与 agent 收尾用）。"""
        for workflow_id in list(self._pending):
            self._flush_one(workflow_id)
        while self._in_flight:
            await asyncio.gather(*list(self._in_flight), return_exceptions=True)


def build_workflow_resume_payloads(manager, *, session_id: str) -> list[dict]:
    """ws 重连补发的快照列表（Q2/Q9）。

    口径（用户确认）：**当前 running + 最近 5 张终态**，按 ``started`` property
    过滤掉仅 ``DeclareWorkflow`` 未启动的图（``declared`` 态不该出现在列表里）。

    排序：注册表 ``_workflows`` 是 Python dict（保序），终态图按**插入序取最后 5 张**
    ——「最近」在这里是「最后注册」的近似（Q9 已确认该口径）。
    """
    from agent.subagent.scheduler import _SNAPSHOT_TERMINAL_STATUSES

    running: list[dict] = []
    terminal: list[dict] = []
    for workflow_id in manager.list_workflows():
        scheduler = manager.get_workflow(workflow_id)
        if scheduler is None or not getattr(scheduler, "started", False):
            continue
        try:
            data = scheduler.workflow_graph_snapshot()
        except Exception:  # noqa: BLE001 - 补发是尽力而为
            logger.debug("workflow resume snapshot failed for %s", workflow_id, exc_info=True)
            continue
        data["session_id"] = session_id
        payload = {"type": "workflow_snapshot", "data": data}
        if data.get("status") in _SNAPSHOT_TERMINAL_STATUSES:
            terminal.append(payload)
        else:
            running.append(payload)
    return running + terminal[-5:]


#: 单条 transcript 消息的内容上限（bounded 的**单条**维度）。与 ``manager`` 侧的
#: ``TRANSCRIPT_ITEM_LIMIT`` 同值（``agent`` 层不依赖 ``web`` 层，两处各自声明同一
#: 契约数字，由测试锁定一致）。自 issue #213 起生产者（``inspect_transcript``）也已
#: 按该上限截断并回流标志；路由层这一道是**同口径的兜底与更窄预算能力**，取或用。
TRANSCRIPT_CONTENT_LIMIT = 4000
#: transcript 条数默认/硬上限（与 ``InspectSubagentTranscript`` 的默认 5 不同：
#: UI 要的是一屏可读的窗口，不是给模型省上下文）。
TRANSCRIPT_DEFAULT_LIMIT = 50
TRANSCRIPT_MAX_LIMIT = 200
#: 候选集分页默认/硬上限（D4：N 到 200 时一次全渲染会卡住手机）。
CANDIDATE_DEFAULT_LIMIT = 50
CANDIDATE_MAX_LIMIT = 200
#: 失败证据的条目上限：只回**最近**这么多条（更早的靠 ``total`` 与 ``truncated`` 告知）。
FAILURE_EVIDENCE_LIMIT = 5
#: 候选集形态下每候选证据的单条文本上限。容器一次渲染 N 项（默认 50、上限 200），
#: 若每项都带完整的 ``TRANSCRIPT_CONTENT_LIMIT``（4000）正文，最坏响应可达 MB 级；
#: 所以容器只给「有没有失败、多少条」的线索，完整证据下沉到**下钻**与 ``single`` 形态。
FAILURE_EVIDENCE_PREVIEW_LIMIT = 400

#: run 的终态集合——**复用** ``_foreach_candidates`` 里那份字面量的同一语义，不新造
#: 第四份副本（项目里另有两份同义清单：``manager.TERMINAL_RUN_STATUSES`` 与
#: ``scheduler.TERMINAL_RUN_STATUSES``，取值口径各不相同）。失败证据投影靠它判
#: 「run 是否还会再写 trace」。
_TERMINAL_RUN_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "budget_exceeded", "queue_full"}
)

#: ``failure_evidence.state`` 的取值集合（D1）。七值不是分类学拆分，而是代码里
#: 真实存在的七条路径；少一个就会把某条路径错报成另一条：
#: - ``clean`` 与 ``no_trace``/``empty_trace`` 不能折叠（用户在前者可以放心，在后者不能）；
#: - ``not_applicable``（结构上不可能有 run）与 ``unavailable``（该有却取不到）不能折叠。
FAILURE_EVIDENCE_STATES = frozenset({
    "present", "clean", "running", "empty_trace", "no_trace",
    "unavailable", "not_applicable",
})


#: 调用方**可以断言**的 state：它们不依赖 trace 内容（结构性 / 解析结果 / 运行态），
#: 所以投影必须照单全收。其余取值由 trace 推出，显式传入属误用（见 ``_failure_evidence``）。
_ASSERTABLE_STATES = frozenset({"not_applicable", "unavailable", "running"})


def _failure_evidence(
    run,
    *,
    state: str | None = None,
    full: bool = True,
    content_limit: int = TRANSCRIPT_CONTENT_LIMIT,
    message: str | None = None,
) -> dict:
    """一个 run 的失败证据投影（**只读**，change ``fix-issue-215`` D1–D5）。

    数据来源是该 run **已经写入**的执行 trace（``run.trace.steps``）——本函数
    **不新增采集、不调 LLM、不写盘、不改执行状态**。全仓此前唯一读 ``run.trace``
    的地方只数 ``llm_iteration`` 步数，失败信号没有任何用户面出口。

    ``state`` 为七值枚举（见 spec delta 的 requirement）。两个负向态尤其不能折叠：

    - ``no_trace``（终态但 trace 为 ``None``）与 ``empty_trace``（trace 存在但
      ``steps == []``）：前者是「跑了但没留证据」，后者是「跑都没跑」，用户的下一步
      动作完全不同。
    - ``clean``（走完 trace 且零失败）是**正向声明**——只有真的把 ``steps`` 遍历完
      才给，绝不当默认值（OTel ``Unset`` 重载的教训，见 design F2）。
    - ``not_applicable``（route / collect 这类结构上不产生 run 的节点）与
      ``unavailable``（该有 run 却解析不到记录）也是两件事：前者无需担心，后者是
      数据缺口。

    ``full=False`` 时走**轻量**形态（candidates 容器用）：至多 1 条条目、单条文本
    截到 ``FAILURE_EVIDENCE_PREVIEW_LIMIT``，但 ``state``/``total``/``truncated``
    仍报真实值——体积收窄不得变成「谎报没失败」。
    """
    if state is None:
        # 判据：解析不到 run → ``unavailable``；run 还没到终态 → ``running``（trace 按
        # 设计只在终态写入）；否则往下按 trace 内容在 ``clean``/``empty_trace``/
        # ``no_trace``/``present`` 之间定。``TERMINAL_RUN_STATUSES`` 不含
        # ``running``/``queued``，所以「还没写 trace」与「写了但没失败」不会串。
        if run is None:
            state = "unavailable"
        elif str(getattr(run, "status", "") or "") not in _TERMINAL_RUN_STATUSES:
            state = "running"
    payload: dict = {"state": state or "unavailable", "total": 0,
                     "truncated": False, "message": "", "items": []}

    def settle(value: str) -> dict:
        """落定 ``state`` 并**成对**取文案。

        state 与 message 必须一起设置——两者分开写就会出现「状态说有失败、文案说
        取不到」的自相矛盾（present 分支漏设 message 时就是这句
        ``unavailable`` 的文案，审阅已实证）。走这一个出口就不会漏。
        """
        payload["state"] = value
        payload["message"] = message or _FAILURE_EVIDENCE_MESSAGES[value]
        return payload

    if state is not None:
        # 显式 ``state=`` 是**调用方断言**，只当它落在「不依赖 trace 内容」的三个
        # 取值上时才成立；其余取值（``present``/``clean``/``empty_trace``/
        # ``no_trace``）是**从 trace 推出来的**，调用方无从断言——静默忽略会让人
        # 以为「我指定了」，静默照做又会谎报。两种都错，所以 fail-fast。
        if state not in _ASSERTABLE_STATES:
            raise ValueError(
                f"failure_evidence state {state!r} cannot be asserted by the caller; "
                f"expected one of {sorted(_ASSERTABLE_STATES)}"
            )
        return settle(state)

    trace = getattr(run, "trace", None)
    if trace is None:
        return settle("no_trace")
    steps = trace.get("steps") if isinstance(trace, dict) else None
    if not steps:
        return settle("empty_trace")

    # 只遍历不复制：一次 O(steps) 扫描拿到全部失败 step 的引用，再对**选中的** ≤N 条
    # 做复制与截断。``run.trace`` 从不进入响应，所以这里省的是内存与 CPU，不是体积。
    failures = list(iter_failure_steps(steps))
    payload["total"] = len(failures)
    if not failures:
        return settle("clean")

    limit = 1 if not full else FAILURE_EVIDENCE_LIMIT
    text_limit = content_limit if full else min(content_limit, FAILURE_EVIDENCE_PREVIEW_LIMIT)
    selected = failures[-limit:]  # 最近 N 条（trace 列表序即时间序）
    payload["items"] = [_failure_item(step, text_limit) for step in selected]
    payload["truncated"] = len(failures) > len(selected)
    return settle("present")


#: 七态各自的**可读原因文案**。负向态一律给文案、不给空列表了事——「证据不可得」
#: 时必须说清是「没采集到」「没跑」「取不到」还是「本来就没有」，否则用户会像
#: OpenTelemetry 的 ``Unset`` 那样把「没事」与「没看过」读成同一件事。
_FAILURE_EVIDENCE_MESSAGES: dict[str, str] = {
    # Q1 确认：不给「已恢复」推断（同工具的后继成功可能是另一次不同调用，判据不可靠），
    # 只给**事实**——run 走到终态了、记录里有 N 条失败。重试轨迹语义归 #202。
    "present": "该 run 已结束；其执行记录里有失败步骤（下面是最近的几条）。",
    "clean": "已检查本 run 的执行记录（trace 非空），未发现失败步骤。",
    "running": "该 run 尚未结束，执行 trace 按设计只在终态写入——现在还没有失败证据，不代表没有失败。",
    "empty_trace": "该 run 的执行 trace 存在，但未执行任何步骤（例如在排队阶段就被取消）。",
    "no_trace": "该 run 没有采集到执行 trace（不是「采集到了、是空的」）。",
    "unavailable": "无法解析该 run 的记录，因此拿不到失败证据。",
    "not_applicable": "该节点类型不产生 run，因此没有失败证据可言。",
}


def _failure_item(step: dict, text_limit: int) -> dict:
    """一条失败条目。字段沿用 trace step 的**既有键名**，不造第二套词表（D3）。

    ``llm_error`` 的 step **没有** ``status`` 键（``record_llm_error`` 只写
    ``error_type``/``message``），所以这里的 ``status`` 是**投影合成**的 ``"error"``
    ——不假装它来自 trace。截断标志叫 ``text_truncated`` 而不是
    ``observation_truncated``：``llm_error`` 被截断的是 ``message``，用 observation
    命名会让键名与被截字段对不上。
    """
    data = step.get("data") or {}
    step_type = str(step.get("type") or "")
    _raw = data.get("observation") if step_type == "tool_result" else data.get("message")
    text = _raw if isinstance(_raw, str) else ("" if _raw is None else str(_raw))
    return {
        "type": step_type,
        "step": step.get("step"),
        "status": str(data.get("status") or "") if step_type == "tool_result" else "error",
        "error_type": data.get("error_type"),
        "tool_name": data.get("tool_name"),
        "observation": text[:text_limit] if step_type == "tool_result" else None,
        "message": text[:text_limit] if step_type == "llm_error" else None,
        "text_truncated": len(text) > text_limit,
    }


_MISSING_MSG = "全文不可用"


def resolve_tool_result(session, tool_call_id: str, workspace_root=None) -> dict:
    """按 ``tool_call_id`` 取回一条工具结果的**最新全文**（change ``tool-result-lifecycle`` D12）。

    Expand 按需回读的服务端实现。寻址按 ``(session, tool_call_id)`` 而非 ref：事件
    发在结果产生那一刻，ref 要到轮末剪枝才写盘，事件里拿不到 ref。

    三态：
    - 消息是全文 ⇒ 直接返回；
    - 消息已被替换为预览 + 内嵌 ref ⇒ 解析 ref 从 artifact store 读回全文；
    - 消息找不到（被压缩驱逐）/ ref 不可解析 ⇒ ``missing`` + 明确原因，前端如实展示。

    **只读、瞬时**：读到即发回、不写回 ``messages``，不重新引入常驻。
    """
    from agent.message import extract_text
    from agent.artifact_store import ArtifactRef, AgentArtifactStore, extract_result_ref

    message = None
    for candidate in getattr(session, "messages", []) or []:
        if candidate.role == "tool" and candidate.tool_call_id == tool_call_id:
            message = candidate  # last-wins: 同一 id 只 append 一次，取最后一条最稳
    if message is None:
        return {"tool_call_id": tool_call_id, "missing": True,
                "content": "", "reason": _MISSING_MSG}

    ref = extract_result_ref(extract_text(message.content))
    if ref is None:
        # 仍是全文（未见 ref 标记），直接返回。
        return {"tool_call_id": tool_call_id, "missing": False,
                "content": extract_text(message.content)}

    try:
        parsed = ArtifactRef.parse(ref)
    except ValueError:
        return {"tool_call_id": tool_call_id, "missing": True,
                "content": "", "reason": _MISSING_MSG}
    # Defense in depth (L2): a tool message in this session must only ever
    # reference THIS session's artifact scope. Root sessions key by session_id,
    # so a ref pointing at any other scope is not ours to serve — refuse rather
    # than read another scope's file.
    session_scope = getattr(session, "session_id", None)
    if (parsed.kind != "agent" or workspace_root is None
            or session_scope is None or parsed.scope_id != session_scope):
        return {"tool_call_id": tool_call_id, "missing": True,
                "content": "", "reason": _MISSING_MSG}
    store = AgentArtifactStore.for_workspace(workspace_root, parsed.scope_id)
    text = store.load(ref)
    if text is None:
        return {"tool_call_id": tool_call_id, "missing": True,
                "content": "", "reason": _MISSING_MSG}
    return {"tool_call_id": tool_call_id, "missing": False, "content": text}


def _resolve_run(manager, subagent_id, run_id):
    """解析一个 run 记录，**取不到就返回 None**（不抛）。

    ``SubAgentManager.find_run`` 在 ``run_id is None`` 时恒返回 None（它逐条比较
    ``run.run_id == run_id``，None 不匹配任何 run）。而前端**只在 truthy 时才带**
    ``run_id``（``workflow_transcript.js``），所以「不带 run_id」是常见路径，不是
    异常——那时必须回落到该 session 的**最近一次** run，与 ``inspect_transcript``
    对 ``None`` 的既有语义（``session.runs[-1]``）一致；否则最常见的下钻会被谎报成
    ``unavailable``。
    """
    if not subagent_id:
        return None
    if run_id:
        return manager.find_run(subagent_id, run_id)
    session = getattr(manager, "_sessions", {}).get(subagent_id)
    runs = getattr(session, "runs", None) or []
    return runs[-1] if runs else None


def _bounded_messages(payload: dict, *, content_limit: int) -> dict:
    """给 ``inspect_transcript`` 的结果加**单条内容截断**（路由层自带的能力）。

    ``truncated`` 的语义保持 ``inspect_transcript`` 的原义（``len(messages) > limit``，
    已剔除 tool 角色后）——前端文案不能写成「内容被截断」。

    工具调用的 ``arguments`` 与消息 ``content`` 同属「单条内容」，走**同一个**
    ``content_limit``：一个 Write 调用能带几 KB 正文，不截断就等于 bounded 是空话。

    ``content_truncated`` / ``arguments_truncated`` 都与上游（``manager`` 投影）的
    截断标志**取或**——上游有自己的上限（``TRANSCRIPT_ITEM_LIMIT``），它截过而本层
    预算更宽时不能再报「没截断」。只比较本层长度会**谎报完整**（issue #213 的第二例，
    与 #212 在 ``arguments`` 上修过的是同一个 bug）。

    ``summary_truncated`` 原样透传（summary scope 的返回不进本函数，不冲突）。
    """
    messages = []
    for message in payload.get("messages", []) or []:
        content = str(message.get("content") or "")
        projected = {
            "role": message.get("role"),
            "content": content[:content_limit],
            "content_truncated": bool(message.get("content_truncated"))
            or len(content) > content_limit,
        }
        calls = message.get("tool_calls")
        if calls:
            bounded_calls = []
            for call in calls:
                arguments = str(call.get("arguments") or "")
                bounded_calls.append({
                    "name": call.get("name"),
                    "arguments": arguments[:content_limit],
                    "arguments_truncated": bool(call.get("arguments_truncated"))
                    or len(arguments) > content_limit,
                })
            projected["tool_calls"] = bounded_calls
        messages.append(projected)
    payload["messages"] = messages
    payload["content_limit"] = content_limit
    return payload


def _reason_fields(state) -> dict:
    """reason 的**全文**出口（G17）。

    scheduler 侧的 reason（``budget exceeded (tokens)``、``workflow ended before the
    node became ready``、``3/12 foreach items did not complete``）**从不出现在任何
    subagent transcript 里**——对话只记 assistant/user 消息。所以快照截断到 400 之后，
    用户就没有任何地方能读到它了。
    """
    reason = state.reason if state is not None else None
    text = str(reason) if reason else ""
    return {
        "reason_full": text,
        "reason_length": len(text),
        # 本出口给的是**全文**，所以恒为 ``False``；保留这个键是为了让前端**不必**
        # 比长度——比长度会把「恰好等于上限」的 reason 误判成已截断（审阅员 B）。
        # 快照那条出口截断到 ``_SUMMARY_LIMIT``（400），父 agent 面是
        # ``_PARENT_FIELD_LIMIT``（200）——三处上限口径不同、用途不同，见 design D9(e)。
        "reason_truncated": False,
    }


def _item_drilldown_payload(
    manager, scheduler, node_id: str, subagent_id: str, run_id: str | None,
    *, limit: int, content_limit: int, include_tool_results: bool,
) -> dict:
    """候选项下钻：取**某一项**自己的 transcript（spec Scenario / D5.3）。

    没有这条路径，「点进单项」就是个空操作——前端拿到的是容器载荷（候选列表），
    原样重渲染，点了没反应。

    单项的身份由 ``subagent_id`` 决定（``index`` 只用于回显与前端缓存键）。容器
    节点在 manager 里是 N 条 ``(workflow_id, node_id)`` 相同的 session，所以**必须**
    由调用方指名是哪一个；这里不再按 node_id 反查——那正是「取到别的项」的来源。
    """
    index = None
    items = []
    state = scheduler._states.get(node_id) if scheduler is not None else None
    if state is not None:
        for position, slot in enumerate(state.item_runs):
            if getattr(slot, "subagent_id", None) == subagent_id:
                index = position
                break
        items = _foreach_candidates(manager, scheduler, state, content_limit)

    payload: dict = {
        "kind": "single",
        "node_id": node_id,
        "node_kind": state.node.kind if state is not None else None,
        "subagent_id": subagent_id,
        "run_id": run_id,
        "index": index,
        "messages": [],
        "truncated": False,
        "included_tool_results": include_tool_results,
        "limit": limit,
        "content_limit": content_limit,
        # 下钻给**完整**形态（Q5）：容器一次渲染 N 项才需要收窄，点进单项就是要看细节。
        "failure_evidence": _failure_evidence(_resolve_run(manager, subagent_id, run_id),
                                              full=True, content_limit=content_limit),
        **_reason_fields(state),
    }
    if index is not None and index < len(items):
        # 这一项的 task/reason 就是它在候选列表里的那份（同一数据源，不重算）。
        payload["task"] = items[index].get("task", "")
        payload["status"] = items[index].get("status")
        if items[index].get("reason"):
            payload["reason_full"] = items[index]["reason"]
            payload["reason_length"] = len(items[index]["reason"])
    try:
        raw = manager.inspect_transcript(
            subagent_id=subagent_id,
            scope="recent_messages",
            run_id=run_id,
            limit=min(max(int(limit) or 1, 1), TRANSCRIPT_MAX_LIMIT),
            include_tool_results=include_tool_results,
        )
    except KeyError:
        # 该 subagent 已不在内存（进程重启 / 会话被淘汰）：结构化降级，不 500。
        payload["kind"] = "none"
        payload["message"] = "该会话未在本进程加载"
        return payload
    payload.update(_bounded_messages(raw, content_limit=content_limit))
    payload.setdefault("status", raw.get("status"))
    return payload


def build_node_transcript_payload(
    manager,
    scheduler,
    node_id: str,
    *,
    limit: int = TRANSCRIPT_DEFAULT_LIMIT,
    offset: int = 0,
    content_limit: int = TRANSCRIPT_CONTENT_LIMIT,
    include_tool_results: bool = False,
    subagent_id: str | None = None,
    run_id: str | None = None,
) -> dict:
    """一个节点的只读 transcript 载荷（三态 union；D4/M3）。

    形态由**节点类型**决定，不是特例兜底：

    - ``single``     — 恰好 1 个对应 subagent（subagent / aggregate(llm) / 自动插层）
    - ``candidates`` — foreach 容器（N>1 个展开项各自独立 subagent）
    - ``none``       — 不产生 run 的节点（route / aggregate(collect) / 从未派发）

    候选集的**索引源是 ``item_states``（index 空间）**，不是 ``subagent_ids``：
    后者是稀疏数组（异常项走 ``continue`` 跳过 append），拿它当索引会让
    「12 项里被取消的 4 项」从列表里消失——而那正是用户最想知道的。``subagent_ids``
    只用于真实性校验。``index``/``task`` 从 run record 取，**不靠 name 反解**
    （``session.name`` 是 ``f"{node.id}-{index}"``，但候选顺序 ≠ item 序号：
    ``create_subagent`` 发生在 ``_acquire_slot()`` 之后，并发下顺序不定）。

    ``subagent_id`` 非空时走**候选项下钻**（``_item_drilldown_payload``）：取那一项
    自己的 transcript，而不是容器的候选列表。

    只读：不调 LLM、不写盘、不改执行状态。
    """
    if subagent_id:
        return _item_drilldown_payload(
            manager, scheduler, node_id, subagent_id, run_id,
            limit=min(max(int(limit) or 1, 1), TRANSCRIPT_MAX_LIMIT),
            content_limit=content_limit,
            include_tool_results=include_tool_results,
        )
    state = scheduler._states.get(node_id) if scheduler is not None else None
    if state is None:
        return {
            "kind": "none", "node_id": node_id, "node_kind": None,
            "message": "该节点不在当前执行计划里",
            # 节点根本不在计划里 = 该有 run 却解析不到（D1 的 unavailable）。
            "failure_evidence": _failure_evidence(
                None, state="unavailable",
                message="该节点不在当前执行计划里，拿不到失败证据。"),
            **_reason_fields(None),
        }

    node = state.node
    base = {"node_id": node_id, "node_kind": node.kind, **_reason_fields(state)}

    # foreach 容器：按 index 空间给候选集。
    if node.kind == "foreach" and state.items:
        total = len(state.item_states)
        candidates = _foreach_candidates(manager, scheduler, state, content_limit)
        if total <= 1:
            # N=1 的容器归 ``single``，不设特例分支（审阅员 B）。
            return _single_payload(manager, state, base, candidates, node,
                                   limit=limit, content_limit=content_limit,
                                   include_tool_results=include_tool_results)
        capped = min(max(int(limit) or 0, 1), CANDIDATE_MAX_LIMIT)
        start = max(int(offset) or 0, 0)
        page = candidates[start:start + capped]
        return {
            **base,
            "kind": "candidates",
            "total": total,
            "offset": start,
            "limit": capped,
            "has_more": start + len(page) < len(candidates),
            "candidates": page,
        }

    # 不产生 run 的节点：给该类型的**自有信息**，不是一句「无对话」。
    if node.kind == "route":
        return {
            **base,
            "kind": "none",
            "verdict": state.verdict,
            "targets": list(state.targets),
            "raw": str(state.raw or "")[:content_limit],
            # route 只做结构化匹配，**结构上**不产生 run（D1 的 not_applicable）。
            "failure_evidence": _failure_evidence(None, state="not_applicable"),
        }
    # 普通节点 / llm 聚合 / 自动插层走 ``subagent_id``（单数）：``subagent_ids``
    # 只被 ``_execute_foreach`` 填充。collect 聚合显式置 ``subagent_id = None``，
    # 所以「有没有 run」这一个判据同时覆盖了「未派发」与「纯逻辑节点」。
    if not state.subagent_id:
        is_collect = node.kind == "aggregate" and node.strategy == "collect"
        return {
            **base,
            "kind": "none",
            "summary": (state.summary or "")[:content_limit],
            "message": (
                "该节点是纯逻辑聚合，不产生对话" if is_collect
                else "该节点未执行（未派发或未产生 run）"
            ),
            # collect 聚合**结构上**不产生 run（D1 判据：not_applicable）；未派发的
            # 节点则属于「该有 run 却还没有」——两者对用户的含义完全不同。
            "failure_evidence": _failure_evidence(
                None,
                state="not_applicable" if is_collect else "unavailable",
                message=("该节点是纯逻辑聚合，不产生 run。" if is_collect
                         else "该节点尚未派发，暂时没有失败证据。"),
            ),
        }

    return _single_payload(manager, state, base, None, node,
                           limit=limit, content_limit=content_limit,
                           include_tool_results=include_tool_results)


def _single_payload(
    manager, state, base: dict, candidates, node,
    *, limit: int, content_limit: int, include_tool_results: bool,
) -> dict:
    """``single`` 形态：取该节点那一个 subagent 的 transcript 尾部。"""
    subagent_id = candidates[0]["subagent_id"] if candidates else state.subagent_id
    run = _resolve_run(manager, subagent_id, state.run_id)
    payload = {
        **base,
        "kind": "single",
        "subagent_id": subagent_id,
        "messages": [],
        "truncated": False,
        "included_tool_results": include_tool_results,
        "limit": limit,
        "content_limit": content_limit,
        # ``single`` 形态给**完整**证据（Q5）。
        "failure_evidence": _failure_evidence(run, full=True, content_limit=content_limit),
    }
    if subagent_id is None:
        return payload
    try:
        raw = manager.inspect_transcript(
            subagent_id=subagent_id,
            scope="recent_messages",
            limit=min(max(int(limit) or 1, 1), TRANSCRIPT_MAX_LIMIT),
            include_tool_results=include_tool_results,
        )
    except KeyError:
        # 该 subagent 已不在内存（进程重启 / 会话被淘汰）：结构化降级，不 500。
        payload["message"] = "该会话未在本进程加载"
        return payload
    payload.update(_bounded_messages(raw, content_limit=content_limit))
    payload["status"] = raw.get("status")
    return payload


def _foreach_candidates(manager, scheduler, state, content_limit: int) -> list[dict]:
    """按 **index 空间**生成候选（``item_states`` 是索引源）。

    每条的 ``subagent_id``/``run_id`` 从 ``item_runs`` 槽取（``_launch_run`` 在派发
    那一刻写回），``task`` 从 run record 取（渲染后的具体任务，不靠 name 反解）。
    """
    node = state.node
    candidates: list[dict] = []
    for index, recorded in enumerate(state.item_states):
        slot = state.item_runs[index] if index < len(state.item_runs) else None
        subagent_id = getattr(slot, "subagent_id", None)
        run_id = getattr(slot, "run_id", None)
        run = manager.find_run(subagent_id, run_id) if subagent_id and run_id else None
        task = (getattr(run, "task", "") or "") if run is not None else ""
        reason = (getattr(run, "reason", "") or "") if run is not None else ""
        summary = (getattr(run, "summary", "") or "") if run is not None else ""
        status = recorded
        if run is not None and run.status not in _TERMINAL_RUN_STATUSES:
            status = "running" if run.status == "running" else "queued"
        if not task:
            task = render_candidate_task(node, index)
        candidates.append({
            "index": index,
            # **不回落**到 ``subagent_ids[index]``：它是稀疏数组（异常项走
            # ``continue`` 不 append），下标 ≠ item 下标——回落会拿一个可能错位的
            # id 冒充（前端据此取数就会展示**别的项**的 transcript）。取不到就
            # 如实为空，前端显示「该项未派发」。
            "subagent_id": subagent_id,
            "run_id": run_id,
            "status": status,
            "label": f"#{index}",
            "summary": summary[:content_limit],
            "reason": reason[:content_limit],
            "task": task[:content_limit],
            # 容器一次渲染 N 项（默认 50、上限 200），所以每项只给**轻量**形态：
            # state/total/truncated 报真实值，条目至多 1 条、单条截到 preview 上限。
            # 完整证据在下钻（``_item_drilldown_payload``）与 ``single`` 形态。
            "failure_evidence": _failure_evidence(run, full=False, content_limit=content_limit),
        })
    return candidates


def render_candidate_task(node, index: int) -> str:
    """候选的兜底 task（run record 拿不到时，如被取消的项从未派发）。

    这里**只**能是模板原文 + 序号——渲染具体 item 需要 ``state`` 里的解析结果，
    而那个不在这条路径上。明确标注是模板，不假装是具体任务。
    """
    template = (node.task or "").strip()
    if not template:
        return f"#{index}"
    return f"{template}（第 {index} 项）"


class AgentSession:
    """Holds one AgentLoop instance and its message history."""

    def __init__(
        self,
        session_id: str,
        agent: AgentLoop,
        approval_handler: WebApprovalHandler | None = None,
        question_handler: WebQuestionHandler | None = None,
        *,
        followup_queue: FollowupQueue | None = None,
        followup_queue_enabled: bool = True,
        kind: str = KIND_CHAT,
    ):
        self.session_id = session_id
        self.agent = agent
        self.kind = kind
        self.followup_queue_enabled = bool(followup_queue_enabled)
        self.followup_queue = (
            followup_queue
            if followup_queue is not None
            else FollowupQueue(DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE)
        )
        self.followup_queue_suspended = False
        self.approval_handler = approval_handler or WebApprovalHandler(session_id)
        self.question_handler = question_handler or WebQuestionHandler(session_id)
        self.messages: list[Message] = []
        self.debug_turn = 0
        # 从持久化快照恢复的会话持有快照，仅在第一次 run 时传给 AgentLoop
        # 作为 resume_snapshot（AgentLoop 会把历史上下文灌回 messages）。
        self.resume_snapshot: SessionSnapshot | None = None
        # 会话归属的 workspace（issue #117）：决定 WorkspacePolicy 根与
        # SessionStore 归属；创建/恢复时设置，reset 沿用。
        self.workspace_root: Path | None = None
        # per-session run 互斥（issue #117 D8）：同一 session 并发 run 被拒，
        # 避免两个 WebSocket 并发驱动同一 AgentLoop 污染共享可变状态。
        self.run_lock: asyncio.Lock = asyncio.Lock()
        # workflow 图事件出口（change ``workflow-graph-visualization``，Q1 方案 A）：
        # session 级、跨 run 存活。在 ``_create_session`` 里装到该 session 的
        # ``SubAgentManager.graph_sink`` 上；ws 连上/重连时 ``rebind()``。
        self.graph_forwarder: GraphEventForwarder | None = None
        # run 事件出口（change ``web-reconnect-pending-interaction``，D3/D7）：
        # session 级、跨 run 存活，支持多连接广播与定点发送。ws 连上时 attach，
        # 断开只 detach 该连接、不终止 run。
        self.event_channel = SessionEventChannel(session_id)
        # 本会话**最近一次 run** 的出口（change ``web-agent-group-chat`` D4/D17）：
        # 由 ``_run_session_locked`` 在 run 结束时写入。读取方只在**自己发起并跑完**
        # 的 run 之后读它（同 session 的 run 由 ``run_lock`` 串行化），因此不会把
        # 陈旧内容当本轮产出——这一点是硬约束：``run_session`` 被 ``run_lock`` 拒时
        # 只发 ``run_in_progress`` 事件并返回，绝不刷新该字段。
        self.last_turn: TurnOutcome | None = None
        # 回合结束监听器（``(TurnOutcome, str) -> Awaitable[None]``，第二个参数是
        # 本回合的用户输入文本）：人设**单聊** scope 的记忆 review 挂在这里。
        # 群内会话的 review 由编排器的 ``review_sink`` 负责（那条路径在发言落日志
        # **之后**触发），避免同一次发言被排两次 review。
        self.turn_listeners: list = []
        # reasoning 回传降级标志（issue #256 D7）：**session 级、跨 run 存活**。
        # LLM 层用 ContextVar 表达「本 run 是否降级」，但每个用户回合都是新 task、
        # ContextVar 会重置，所以真值必须由 session 持有：run 开始时注入、结束时
        # 回收。作用域正确性是 Q8 明确要求的（「session 级」+ UI/debug 可见）。
        self.reasoning_disabled = False

    @property
    def current_mode(self) -> str:
        return self.agent.runtime_state.current_mode.value

    def init_messages(self, system_prompt: Optional[str] = None):
        if system_prompt:
            self.agent._user_system_prompt = system_prompt


@dataclass(frozen=True)
class WorkspaceRegistration:
    """``SessionManager.register_workspace`` 的结果（供 HTTP 响应投影）。"""

    path: Path
    created: bool  # 目录由本次调用 mkdir 创建
    persisted: bool  # 侧车文件新增了一条记录


class SessionManager:
    """Creates and manages AgentSession instances."""

    def __init__(
        self,
        debug_enabled: bool = False,
        mode: str | None = None,
        config: AsterwyndConfig | None = None,
        workspace_root: Path | None = None,
        allowed_workspaces: list[Path] | None = None,
        sidecar_path: Path | None = None,
        cost_ledger: CostLedger | None = None,
    ):
        self._sessions: dict[str, AgentSession] = {}
        self.debug_enabled = debug_enabled
        self.config = config or AsterwyndConfig()
        # 全局成本账本（change supervisor-s1-cost-gates）：Web 全部会话 / 子 agent
        # / 群聊记忆 review 共享同一个 ledger；日预算按 ledger.ts 的 UTC 日归集。
        self.cost_ledger = (
            cost_ledger
            if cost_ledger is not None
            else CostLedger(
                daily_usd_limit=self.config.cost_budget.daily_usd,
                reserve_usd_per_call=self.config.cost_budget.reserve_usd_per_call,
                ledger_path=default_ledger_path(),
            )
        )
        self.workspace_root = workspace_root
        # 主 workspace：CLI --workspace 或启动目录（CLI 同语义）。
        self.primary_workspace = (workspace_root or Path.cwd()).resolve()
        # allowlist 中 resolve 后存在的路径（已排除不存在项，create_app 打 warning）。
        self._allowlist = [w.resolve() for w in (allowed_workspaces or [])]
        # 有效 workspace 集合 = {主 workspace} ∪ allowlist，启动时一次性解析；
        # 之后可由 register_workspace 追加（hub「+ 添加」，同进程内立即生效）。
        self._workspace_set = {self.primary_workspace, *self._allowlist}
        # 新增 workspace 的落盘位置（None → 只注册不落盘，仅测试直连时出现）。
        self.sidecar_path = Path(sidecar_path) if sidecar_path is not None else None
        resolved_mode = mode or self.config.agent.default_mode.value
        self.initial_mode = parse_agent_mode(resolved_mode)
        # per-workspace SessionStore：key 为 resolve 后的绝对路径（issue #117 D3）。
        self._stores: dict[str, SessionStore] = {}

    def _store_for(self, workspace_root: Path | None) -> SessionStore:
        """按 workspace 解析 SessionStore，惰性创建。

        key 用 resolve() 规范化后的绝对路径（None → cwd.resolve()），避免同一
        目录因写法不同产生多个 store。
        """
        key = str((workspace_root or Path.cwd()).resolve())
        store = self._stores.get(key)
        if store is None:
            store = SessionStore(str(Path(key) / ".asterwynd" / "sessions"))
            self._stores[key] = store
        return store

    def resolve_workspace(self, workspace: str | Path | None) -> Path:
        """统一校验用户可控 workspace 输入（issue #117 D4）。

        None/空 → 主 workspace；否则 expanduser().resolve() 后校验落入有效
        集合，否则抛 ValueError（结构化拒绝）。覆盖 /api/sessions、/ws/new、
        /ws/{id}?workspace= 全部入口，防 .. 穿越 / 符号链接 / 尾部斜杠。
        """
        if workspace is None or workspace == "":
            return self.primary_workspace
        resolved = Path(str(workspace)).expanduser().resolve()
        if resolved not in self._workspace_set:
            raise ValueError("workspace_not_allowed")
        return resolved

    def register_workspace(self, workspace: str | Path) -> WorkspaceRegistration:
        """注册一个新的 workspace（hub「+ 添加」），同进程内立即生效并落盘侧车。

        顺序：校验 → 需要时 mkdir -p → 写侧车 → 计入有效集合。任一步失败即抛
        ``ValueError(<结构化错误码>)``，且**不**注册到运行期集合——落盘失败时
        只注册不持久会让用户重启后困惑，宁可整体失败（此时可能已建出目录）。

        拒绝：文件系统根 ``/`` 与系统敏感目录（``agent.workspace_policy`` 的
        ``is_sensitive_root``，与 CLI ``/workspace add`` 同判定）——以它们为根等于
        把整个文件系统交给该 workspace 的工具。

        错误码：``missing_path`` / ``workspace_path_invalid`` /
        ``workspace_must_be_absolute`` / ``workspace_sensitive_path`` /
        ``workspace_not_a_directory`` / ``workspace_create_failed`` /
        ``workspace_persist_failed``。已注册路径（主 workspace 或既有 allowlist）
        → 幂等返回 ``created=False, persisted=False``。
        """
        raw = str(workspace).strip()
        if not raw:
            raise ValueError("missing_path")
        try:
            candidate = Path(raw).expanduser()
        except (ValueError, OSError):
            raise ValueError("workspace_path_invalid") from None
        if not candidate.is_absolute():
            # 必须在 resolve() 前判断：resolve() 会把相对路径静默拼到 cwd 上。
            raise ValueError("workspace_must_be_absolute")
        try:
            resolved = candidate.resolve()
        except (ValueError, OSError):
            # 归一成结构化错误码，不透传 OS 文案（如 "embedded null character"）。
            raise ValueError("workspace_path_invalid") from None
        if resolved in self._workspace_set:
            return WorkspaceRegistration(resolved, created=False, persisted=False)
        # 与 CLI /workspace add 共用敏感根判定：/ 或 /etc 这类根等于全盘开放。
        if is_sensitive_root(resolved):
            raise ValueError("workspace_sensitive_path")
        if resolved.exists() and not resolved.is_dir():
            raise ValueError("workspace_not_a_directory")

        created = False
        if not resolved.exists():
            try:
                resolved.mkdir(parents=True, exist_ok=True)
            except OSError:
                logger.exception("创建 workspace 目录失败: %s", resolved)
                raise ValueError("workspace_create_failed") from None
            created = True
            # 目录创建后再规范化一次：父级可能是符号链接。
            resolved = resolved.resolve()

        persisted = False
        if self.sidecar_path is not None:
            try:
                persisted = append_sidecar_workspace(self.sidecar_path, resolved)
            except OSError:
                logger.exception("写入 workspace 侧车失败: %s", self.sidecar_path)
                raise ValueError("workspace_persist_failed") from None

        if resolved != self.primary_workspace:
            self._allowlist.append(resolved)
        self._workspace_set.add(resolved)
        logger.info("已注册 workspace: %s (created=%s, persisted=%s)", resolved, created, persisted)
        return WorkspaceRegistration(resolved, created=created, persisted=persisted)

    def create_session(self, llm, tools: Optional[list] = None) -> AgentSession:
        if self.config.mcp.servers:
            raise RuntimeError("create_session with MCP config requires create_session_async")
        return self._create_session(llm, tools=tools, mcp_manager=None)

    async def create_session_async(
        self,
        llm,
        tools: Optional[list] = None,
        *,
        mode: str | None = None,
        workspace_root: Path | None = None,
    ) -> AgentSession:
        """创建新 session，可指定 mode 与 workspace（issue #117 D2/D3）。

        mode/workspace 缺省回落 manager 初始 mode / 主 workspace。
        """
        mcp_manager = await build_mcp_manager(self.config)
        initial_mode = parse_agent_mode(mode) if mode else None
        return self._create_session(
            llm,
            tools=tools,
            mcp_manager=mcp_manager,
            initial_mode=initial_mode,
            workspace_root=workspace_root,
        )

    async def resume_session_async(
        self,
        session_id: str,
        llm,
        tools: Optional[list] = None,
        *,
        workspace: str | Path | None = None,
    ) -> Optional[AgentSession]:
        """按 id 恢复 session：内存命中直接复用，否则从持久化快照重建。

        workspace 显式传入（hub 列表 / URL ?workspace=）→ 用该 workspace 的
        store 恢复；未传 → 按确定顺序（主 → allowlist 配置序）搜索，首个命中
        即恢复。快照也不存在时返回 None，由调用方回退新建。返回的 session
        持有 ``resume_snapshot``，首次 run 时传给 AgentLoop 恢复上下文。

        归属闭环（issue #117 D3）：命中哪个 store，就用该 workspace 创建
        session（workspace_root / WorkspacePolicy / _store_for 均用命中值），
        保证恢复后的会话下次 run 仍落盘回原 workspace。
        """
        existing = self._sessions.get(session_id)
        if existing is not None:
            return existing
        if workspace is not None:
            ws = self.resolve_workspace(workspace)
            snapshot = self._store_for(ws).load(session_id)
            if snapshot is None:
                return None
            return await self._restore_snapshot(snapshot, ws, llm, tools)
        for ws in self._search_order():
            snapshot = self._store_for(ws).load(session_id)
            if snapshot is not None:
                logger.info("Resumed session %s from store %s", session_id, ws)
                return await self._restore_snapshot(snapshot, ws, llm, tools)
        return None

    async def _restore_snapshot(
        self,
        snapshot: SessionSnapshot,
        workspace_root: Path,
        llm,
        tools: Optional[list],
    ) -> AgentSession:
        mcp_manager = await build_mcp_manager(self.config)
        # 不预填 session.messages：恢复的历史由 AgentLoop 首次 run 时从
        # resume_snapshot 重建（_run 的 resume 分支），避免快照历史重复入参。
        # session_history 渲染由 build_history_payload 回退到 resume_snapshot。
        session = self._create_session(
            llm,
            tools=tools,
            mcp_manager=mcp_manager,
            initial_mode=snapshot.mode,
            resume_snapshot=snapshot,
            workspace_root=workspace_root,
        )
        logger.info("Resumed session %s from store", snapshot.session_id)
        return session

    def _search_order(self) -> list[Path]:
        """确定性搜索顺序：主 workspace → allowlist 配置序（去重）。"""
        order = [self.primary_workspace]
        for ws in self._allowlist:
            if ws not in order:
                order.append(ws)
        return order

    def list_workspaces(self) -> list[tuple[Path, bool]]:
        """有序 workspace 列表：(path, is_primary)，主 workspace 置顶 + allowlist。

        供 hub ``GET /api/workspaces`` 使用。
        """
        items = [(self.primary_workspace, True)]
        for ws in self._allowlist:
            if ws != self.primary_workspace:
                items.append((ws, False))
        return items

    def _create_session(
        self,
        llm,
        tools: Optional[list] = None,
        mcp_manager=None,
        *,
        initial_mode: Optional[AgentMode] = None,
        resume_snapshot: Optional[SessionSnapshot] = None,
        workspace_root: Path | None = None,
        session_id: Optional[str] = None,
        kind: str = KIND_CHAT,
        persona_memory=None,
        memory_config=None,
        quality_config=None,
        expose_question_tool: bool = True,
        fail_closed_pending: bool = False,
        system_prompt: Optional[str] = None,
    ) -> AgentSession:
        session_id = (
            resume_snapshot.session_id if resume_snapshot
            else (session_id or new_session_id())
        )
        # pending 交互超时（change web-reconnect-pending-interaction, Q1/D6）：
        # 走 ``WebConfig``，两项都必须可配置（正整数校验在 ``_parse_web_config``）。
        # 群内会话（Decision 9）走 fail-closed 出口：不建立交互式 pending。
        if fail_closed_pending:
            approval_handler = UnavailableApprovalHandler()
            question_handler = UnavailableQuestionHandler()
        else:
            approval_handler = WebApprovalHandler(
                session_id,
                timeout_seconds=self.config.web.approval_timeout_seconds,
            )
            question_handler = WebQuestionHandler(
                session_id,
                timeout_seconds=self.config.web.question_timeout_seconds,
            )
        # ``is not None`` 而非真值判断：``AgentMode`` 是枚举，显式传入的模式
        # 必须压过 manager 初始 mode（Decision 18 的人设模式走这条路径）。
        resolved_mode = initial_mode if initial_mode is not None else self.initial_mode
        run_config = AgentRunConfig(mode=resolved_mode)
        session_workspace = (
            (workspace_root or self.primary_workspace).resolve()
        )
        workspace_policy = WorkspacePolicy(
            workspace_root=session_workspace,
            command_denylist=self.config.tools.command_denylist,
            allowed_write_paths=self.config.tools.allowed_write_paths,
        )
        sandbox = build_sandbox_from_config(self.config)
        registry = build_default_tool_registry(
            policy=workspace_policy,
            mode_policy=ModePolicy(
                run_config,
                deny_tools_by_mode=self.config.deny_tools_by_mode(),
                permission_profiles_by_mode=self.config.permission_profiles_by_mode(),
            ),
            ignore_patterns=self.config.tools.ignore_patterns,
            code_intelligence_config=self.config.tools.code_intelligence,
            web_search_config=self.config.tools.web_search,
            browser_config=self.config.tools.browser,
            mcp_manager=mcp_manager,
            tools=tools,
            selection_config=self.config.tools.selection,
            read_output_config=self.config.tools.read,
            sandbox=sandbox,
            # 人设会话的记忆接线（Decision 7）：与 CLI 同款四参数忠实移植。
            # 只传 ``persistent_memory`` 会缺 LLM 去重判官（``llm is None`` 时
            # 工厂直接返回 None）与用户记忆配置（不传则回落 ``MemoryConfig()``），
            # 落成与 CLI **不同策略**的人设记忆。
            persistent_memory=persona_memory,
            memory_config=memory_config,
            quality_config=quality_config,
            llm=llm,
            cost_ledger=self.cost_ledger,
        )
        subagent_manager = SubAgentManager(
            llm=llm,
            config=self.config,
            workspace_policy=workspace_policy,
            parent_mode=run_config.mode,
            sandbox=sandbox,
            cost_ledger=self.cost_ledger,
        )
        if kind == KIND_CHAT:
            try:
                from agent.tools.builtin.deliberation import (
                    attach_deliberation_tools_if_enabled,
                )

                attach_deliberation_tools_if_enabled(
                    registry,
                    config=self.config,
                    manager=subagent_manager,
                    workspace_root=session_workspace,
                )
            except Exception:  # noqa: BLE001 - entry default off; never break session
                logger.debug("deliberation tools were not attached", exc_info=True)
        skill_runtime = SkillRuntime.from_roots(self.config.skills.roots)

        agent = AgentLoop(
            llm=llm,
            tool_registry=registry,
            hooks=HookManager([TracingHook()]),
            memory=MemoryManager(max_tokens=80_000),
            subagent_manager=subagent_manager,
            expose_subagent_tools=True,
            run_config=run_config,
            tool_result_display=self.config.tools.display,
            skill_runtime=skill_runtime,
            approval_handler=approval_handler,
            question_handler=question_handler,
            mcp_manager=mcp_manager,
            session_store=self._store_for(session_workspace),
            persistent_memory=persona_memory,
            expose_question_tool=expose_question_tool,
            session_kind=kind,
            cost_ledger=self.cost_ledger,
        )
        session = AgentSession(
            session_id,
            agent,
            approval_handler,
            question_handler,
            followup_queue=FollowupQueue(self.config.web.followup_queue_max_size),
            followup_queue_enabled=(
                self.config.web.followup_queue_enabled
                and kind != KIND_ROOM_MEMBER
            ),
            kind=kind,
        )
        session.workspace_root = session_workspace
        # manager 与 session 1:1（Q1）：给该 session 的 manager 装 session 级 sender。
        # sender 持有 session 而非某次 run 的 queue，因此 ``wait=false`` 的后台图在
        # 父 run 结束后仍能推快照（决策 3）。
        forwarder = GraphEventForwarder(session_id=session_id)
        session.graph_forwarder = forwarder
        subagent_manager.graph_sink = forwarder
        if resume_snapshot is not None:
            session.resume_snapshot = resume_snapshot
            # 人设指令优先于快照里的旧值（改了指令后下次进入应立即生效）。
            session.init_messages(system_prompt or resume_snapshot.user_system_prompt)
        else:
            session.init_messages(system_prompt)
        self._sessions[session_id] = session
        logger.info(f"Created session {session_id} workspace={session_workspace}")
        return session

    def get_session(self, session_id: str) -> Optional[AgentSession]:
        return self._sessions.get(session_id)

    def unload_session(self, session_id: str) -> bool:
        """把会话从**内存**里卸下但**保留落盘快照**（内部会话的 LRU 淘汰）。

        与 ``remove_session`` 的区别是 destructive 与否：这里**只丢内存引用**
        （``AgentSession`` 连同它的 ``AgentLoop`` / 工具注册表 / subagent 管理器
        一起变成垃圾），快照仍在 ``<workspace>/.asterwynd/sessions/<id>/``，下次
        使用按同一 id 恢复。

        **口径澄清（review I7）**：本方法**不**调用 ``mcp_manager.aclose()``——
        MCP 子进程要等对象被 GC 才随 ``_exit_stack`` 回收。因此会话数上限是
        「内存里活着的 ``AgentSession`` 数」上限，**不是**「MCP 子进程数」上限；
        ``remove_session`` 同样只丢引用（本 change 之前就是这样）。这一点已记入
        ``docs/known-debt.md``。
        """
        session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        session.followup_queue.clear()
        if session.graph_forwarder is not None:
            session.graph_forwarder.detach()
            session.graph_forwarder = None
        session.event_channel.detach_all()
        return True

    async def create_team_session_async(
        self,
        *,
        session_id: str,
        kind: str,
        llm,
        workspace_root: Path | None = None,
        persona_memory=None,
        memory_config=None,
        quality_config=None,
        system_prompt: Optional[str] = None,
        resume_snapshot: Optional[SessionSnapshot] = None,
        initial_mode: Optional[AgentMode] = None,
        tools: Optional[list] = None,
    ) -> AgentSession:
        """创建（或恢复）一个**内部会话**（人设单聊 / 群内会话）。

        id 由调用方给定（roster / 房间记录里的稳定映射），因此同 id 的快照会被
        恢复而不是新建。记忆接线与 pending 降级都按 ``kind`` 决定（Decision 7/9）。
        """
        mcp_manager = await build_mcp_manager(self.config)
        return self._create_session(
            llm,
            tools=tools,
            mcp_manager=mcp_manager,
            initial_mode=initial_mode,
            resume_snapshot=resume_snapshot,
            workspace_root=workspace_root,
            session_id=session_id,
            kind=kind,
            persona_memory=persona_memory,
            memory_config=memory_config,
            quality_config=quality_config,
            expose_question_tool=(kind != KIND_ROOM_MEMBER),
            fail_closed_pending=(kind == KIND_ROOM_MEMBER),
            system_prompt=system_prompt,
        )

    def remove_session(self, session_id: str, workspace: str | Path | None = None):
        session = self._sessions.pop(session_id, None)
        if session is not None:
            session.followup_queue.clear()
        # Q1：session 被移除（reset / hub DELETE）时摘掉 sender，避免后台 workflow
        # 继续往一个已死 session 的 ws 推事件。
        if session is not None and session.graph_forwarder is not None:
            session.graph_forwarder.detach()
            session.graph_forwarder = None
        # D8/M11：run 事件出口随 session 一起清理，否则旧 ws sender 仍被 session 引用。
        if session is not None:
            session.event_channel.detach_all()
        # workspace 显式传入（hub DELETE 端点，冷会话常态）→ 用该 workspace 的
        # store 删快照；缺省（reset 路径）→ 回退内存 session 的 workspace_root。
        if workspace is not None:
            ws = self.resolve_workspace(workspace)
            self._store_for(ws).remove(session_id)
        elif session is not None and session.workspace_root is not None:
            self._store_for(session.workspace_root).remove(session_id)
        else:
            self._store_for(self.primary_workspace).remove(session_id)

    async def set_mode(self, session: AgentSession, mode: str) -> dict:
        return await session.agent.set_mode(
            mode,
            source="web",
            session_id=session.session_id,
        )

    async def run_session(
        self,
        session: AgentSession,
        user_message: str,
        ws_send=None,
        ws_receive=None,
        images: list[dict] | None = None,
        *,
        handle: ConnectionHandle | None = None,
        progress: ProgressCallback | None = None,
        allow_queue: bool = True,
    ) -> None:
        """Run the agent with user message, streaming events via the session channel.

        同一 session 并发 run 互斥（issue #117 D8）。默认队列启用时（change
        supervisor-s0-seams），锁被占用时新到达的普通 chat 消息进入 session 级
        FIFO follow-up 队列；锁空闲时 ``allow_queue=True`` 按「残留 → 本次 →
        新消息」FIFO 排空，否则只执行本次消息一次（不读取/不排空既有等待队列）。

        ``handle`` 是发起本次 run 的连接（``websocket_endpoint`` 传入，已在
        session 的 ``event_channel`` 上 attach）。直接调用（测试/内嵌）时可只传
        ``ws_send``，此时临时造一个句柄挂在同一个出口上，run 结束后摘掉；两者都
        不传表示「本次 run 没有发起连接」，事件广播给出口上已有的连接（可能为空，
        广播退化为丢弃，不报错）。
        """
        channel = session.event_channel
        transient_handle: ConnectionHandle | None = None
        if handle is None and ws_send is not None:
            transient_handle = channel.attach(ConnectionHandle(ws_send, label="transient"))
            handle = transient_handle
        try:
            if session.run_lock.locked():
                if (
                    allow_queue
                    and session.followup_queue_enabled
                    and not session.followup_queue_suspended
                ):
                    message = _normalize_queue_message(user_message, images)
                    if message is None:
                        message = PendingUserMessage(content=user_message, images=())
                    await self._enqueue_followup(session, message, channel, handle)
                else:
                    await channel.send_to(handle, _run_in_progress_payload())
                return
            await session.run_lock.acquire()
            try:
                await self._run_session_under_lock(
                    session,
                    user_message,
                    channel,
                    handle,
                    ws_receive,
                    images,
                    progress=progress,
                    allow_queue=allow_queue,
                )
            finally:
                session.run_lock.release()
        finally:
            if transient_handle is not None:
                channel.detach(transient_handle)

    async def _stop_receiver(self, receiver_task: asyncio.Task | None) -> None:
        """Cancel and await a receiver task.

        Swallows the receiver's own ``CancelledError`` but re-raises when the
        *current* task is being cancelled (outer ``run_session`` cancel): the
        caller must not continue draining boundary items after cancellation.
        """
        if receiver_task is None:
            return
        if not receiver_task.done():
            receiver_task.cancel()
        try:
            await receiver_task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
        except Exception:  # noqa: BLE001
            logger.debug("interaction receiver ended with error", exc_info=True)

    async def _enqueue_followup(
        self,
        session: AgentSession,
        message: PendingUserMessage,
        channel: SessionEventChannel,
        handle: ConnectionHandle | None,
    ) -> bool:
        if not session.followup_queue.enqueue(message):
            await _send_receipt(channel, handle, {
                "type": "error",
                "data": {
                    "message": "follow-up message queue is full",
                    "code": "queue_full",
                },
            })
            return False
        await _send_receipt(channel, handle, {
            "type": "message_queued",
            "data": {
                "session_id": session.session_id,
                "position": len(session.followup_queue),
            },
        })
        return True

    async def _run_session_under_lock(
        self,
        session: AgentSession,
        user_message: str,
        channel: SessionEventChannel,
        handle: ConnectionHandle | None,
        ws_receive,
        images: list[dict] | None,
        *,
        progress: ProgressCallback | None,
        allow_queue: bool,
    ) -> None:
        single_run = (not allow_queue) or (not session.followup_queue_enabled)
        receiver_task: asyncio.Task | None = None
        if single_run:
            suspended = (not allow_queue) and session.followup_queue_enabled
            if suspended:
                # Set synchronously before creating the receiver / first await.
                session.followup_queue_suspended = True
            try:
                if ws_receive is not None:
                    receiver_task = asyncio.create_task(
                        self._receive_interactions(session, ws_receive, channel, handle)
                    )
                try:
                    await self._run_session_locked(
                        session, user_message, channel, handle, images,
                        progress=progress,
                    )
                finally:
                    await self._stop_receiver(receiver_task)
            finally:
                if suspended:
                    session.followup_queue_suspended = False
            return

        if ws_receive is not None:
            receiver_task = asyncio.create_task(
                self._receive_interactions(session, ws_receive, channel, handle)
            )
        pending_current = _normalize_queue_message(user_message, images)
        if pending_current is None:
            pending_current = PendingUserMessage(content=user_message, images=())
        try:
            await self._drain_followups(
                session,
                pending_current,
                channel,
                handle,
                receiver_task,
                progress=progress,
            )
        finally:
            await self._stop_receiver(receiver_task)

    async def _drain_followups(
        self,
        session: AgentSession,
        pending_current: PendingUserMessage,
        channel: SessionEventChannel,
        handle: ConnectionHandle | None,
        receiver_task: asyncio.Task | None,
        *,
        progress: ProgressCallback | None,
    ) -> None:
        """Drain follow-up queue under run_lock (change supervisor-s0-seams).

        Invariants:
        - every waiting message (residual, current caller message, newly
          queued) lives in ``session.followup_queue``;
        - admission / ``popleft`` / run start have **no await** between them,
          so nothing popped-and-unstarted can be lost on cancellation and the
          current caller message is always queued before the first await;
        - lock-free caller messages are not acked with ``message_queued``;
        - normal final closeout stops the receiver and drains boundary items
          until empty; the ``CancelledError`` branch stops the receiver and
          preserves the queue without starting further runs.
        """
        queue = session.followup_queue

        async def _run_item(item: PendingUserMessage) -> None:
            try:
                await self._run_session_locked(
                    session,
                    item.content,
                    channel,
                    handle,
                    list(item.images) if item.images else None,
                    progress=progress,
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - isolate one bad item, keep draining
                logger.exception(
                    "Queued session run failed unexpectedly; continuing drain"
                )
            await asyncio.sleep(0)

        while True:
            # All admission/popleft work is synchronous (no await).
            if pending_current is not None and queue.enqueue(
                pending_current, capacity_exempt=True
            ):
                pending_current = None
            item = queue.popleft()
            if item is not None and pending_current is not None:
                # Queue was at hard bound (max_size + 1); popleft freed a slot.
                queue.enqueue(pending_current, capacity_exempt=True)
                pending_current = None
            if item is None:
                # Let the receiver process already-ready frames before closing.
                await asyncio.sleep(0)
                if pending_current is not None and queue.enqueue(
                    pending_current, capacity_exempt=True
                ):
                    pending_current = None
                item = queue.popleft()
                if item is not None and pending_current is not None:
                    queue.enqueue(pending_current, capacity_exempt=True)
                    pending_current = None
                if item is None:
                    # Normal final closeout: stop receiver, then drain any
                    # boundary items that raced in during receiver shutdown.
                    await self._stop_receiver(receiver_task)
                    receiver_task = None
                    while True:
                        boundary = queue.popleft()
                        if boundary is None:
                            break
                        await _run_item(boundary)
                    return
            await _run_item(item)

    async def _receive_interactions(
        self,
        session: AgentSession,
        ws_receive,
        channel: SessionEventChannel,
        handle: ConnectionHandle | None,
    ) -> None:
        """消费本连接的消息直到断开；断开只退出本循环，不失败 pending（D2/D3）。

        断连检测点唯一（M2）：``websocket_endpoint`` 在 ``await run_session`` 期间
        不会调用 ``ws.receive_json()``，FastAPI 不会抛 ``WebSocketDisconnect``——这里
        的 ``await ws_receive()`` 抛异常就是唯一可靠的断连信号。

        **循环不因单条畸形消息退出**：``receive_json`` 对非 JSON 文本帧抛
        ``JSONDecodeError``，那不是「连接没了」。把两者混为一谈会把仍然活着的连接从
        出口摘掉，run 后续事件全丢（客户端界面停在半截）。因此解码失败只记录并继续
        下一条；只有 ``ws_receive`` 真的抛（连接层异常）才 detach 退出。

        运行中普通 ``chat`` 帧（change supervisor-s0-seams）：队列启用时入队并回
        ``message_queued``；队列禁用时保持旧忽略行为；``allow_queue=False`` 单次
        运行期间（``followup_queue_suspended``）显式回 ``run_in_progress``。
        """
        while True:
            try:
                raw = await ws_receive()
            except asyncio.CancelledError:
                raise
            except (
                json.JSONDecodeError,   # 文本帧不是合法 JSON
                UnicodeDecodeError,     # 文本帧不是合法 UTF-8
                KeyError,               # 二进制帧：starlette 文本模式取 message["text"]
            ) as exc:
                # 畸形帧 ≠ 断连：这条连接还活着，只是客户端发了一条我们没法当消息读的东西。
                logger.info("ignoring malformed frame from client: %s", exc)
                continue
            except Exception as exc:  # noqa: BLE001 - 断开不是用户放弃，绝不能 fail_pending
                logger.info("interaction receiver stopped: %s", exc)
                if handle is not None:
                    handle.detach()
                return
            if not isinstance(raw, dict):
                logger.info(
                    "ignoring non-object frame from client: %r", type(raw).__name__
                )
                continue
            if not await route_interaction_message(session, raw, channel, handle=handle):
                msg_type = raw.get("type")
                if msg_type == "chat":
                    if not session.followup_queue_enabled:
                        continue
                    message = _normalize_queue_message(
                        raw.get("content", ""), raw.get("images")
                    )
                    if message is None or message.content.startswith("/"):
                        continue
                    if session.followup_queue_suspended:
                        await _send_receipt(
                            channel, handle, _run_in_progress_payload()
                        )
                        continue
                    await self._enqueue_followup(session, message, channel, handle)
                    continue
                if msg_type in {"reset", "cancel"}:
                    if msg_type == "reset":
                        session.followup_queue.clear()
                    fail_pending_interactions(session, f"{msg_type} received")

    async def _run_session_locked(
        self,
        session: AgentSession,
        user_message: str,
        channel: SessionEventChannel,
        handle: ConnectionHandle | None,
        images: list[dict] | tuple[dict, ...] | None = None,
        *,
        progress: ProgressCallback | None = None,
    ) -> None:
        """``run_session`` 的锁内实现：实际驱动一次 AgentLoop run 与事件出口。"""
        queue: asyncio.Queue = asyncio.Queue()
        observer = ProgressObserver(progress) if progress is not None else None

        # reasoning 降级标志的注入（issue #256 D7）：真值存在 session 上（跨 run
        # 存活），每次 run 开始时注入当前上下文的 ContextVar —— 因为每个用户回合
        # 都是新 task，ContextVar 不注入就会重置成默认、等于没记。
        # 回写在 `run_agent` 的 finally（子 task 内），见那里的注释。
        set_reasoning_disabled(session.reasoning_disabled)

        run_id = new_run_id()
        image_count = (
            sum(1 for img in images if isinstance(img, dict)) if images else 0
        )
        web_trace = WebRunTrace(
            workspace_root=session.workspace_root or Path.cwd(),
            session_id=session.session_id,
            run_id=run_id,
            mode=session.current_mode,
            user_message=user_message,
            image_count=image_count,
        )
        if session.resume_snapshot is not None:
            # AgentLoop resume branch intentionally does not emit run_started;
            # record the trace chain header here without changing live events.
            web_trace.record_resume_header()
        done_event: dict | None = None

        async def on_event(event_type: str, data: dict):
            nonlocal done_event
            if observer is not None:
                await observer.on_loop_event(event_type, data)
            if event_type == "run_started":
                web_trace.on_loop_event(event_type, data)
            if event_type == "done":
                # Defer broadcasting done until AgentLoop.run returns (so its
                # finally pairing-repair steps land before completion) and the
                # trace file is persisted.
                done_event = {"type": event_type, "data": data}
                return
            await queue.put({"type": event_type, "data": data})

        # Wire question handler's event sender to the queue
        session.question_handler.set_event_sender(
            lambda event: queue.put_nowait(event)
        )

        # Add debug hook if debug is enabled
        if self.debug_enabled:
            session.debug_turn += 1
            debug_turn = session.debug_turn

            def emit_debug(event: dict):
                event = dict(event)
                event["turn"] = debug_turn
                queue.put_nowait(event)

            debug_hook = DebugHook(emit=emit_debug, force_enabled=True)
            session.agent.hooks.hooks.append(debug_hook)

        # Run agent in background, send queued events through websocket
        async def run_agent():
            nonlocal done_event
            agent_run_started = False
            try:
                # 新任务准入：在写用户消息 / 发出 run_started 之前做预算估算 +
                # reserve；余额不足直接拒绝且不产生半初始化副作用。
                if images:
                    from agent.message import TextBlock
                    from agent.uploads import (
                        create_image_message,
                        create_image_message_from_upload,
                    )
                    content_blocks: list = [TextBlock(text=user_message)] if user_message else []
                    for img in images:
                        if not isinstance(img, dict):
                            continue
                        upload_id = str(img.get("upload_id", "")).strip()
                        if upload_id:
                            content_blocks.append(
                                create_image_message_from_upload(upload_id)
                            )
                            continue
                        data_url = str(img.get("url", ""))
                        if data_url:
                            content_blocks.append(create_image_message(data_url))
                    user_msg = Message(
                        role="user",
                        content=content_blocks if content_blocks else user_message,
                    )
                else:
                    user_msg = Message(role="user", content=user_message)
                probe_messages = [*session.messages, user_msg]
                reservation = None
                reserve_fn = getattr(session.agent, "reserve_run_budget", None)
                if callable(reserve_fn):
                    reserve_kwargs: dict = {
                        "label": f"web_session:{session.session_id}",
                    }
                    # Resume 重建时真正送进模型的是快照历史 + 本轮输入；预扣
                    # 估算必须覆盖完整重建历史，否则剩余额度只够短输入时会先
                    # 通过预扣，随后在 AgentLoop._run 重建历史后于首轮 LLM 前
                    # 被拒，留下被拒绝的 user 消息并消费掉 resume_snapshot。
                    try:
                        reserve_params = inspect.signature(
                            reserve_fn
                        ).parameters
                        accepts_var_kw = any(
                            p.kind is inspect.Parameter.VAR_KEYWORD
                            for p in reserve_params.values()
                        )
                    except (TypeError, ValueError):
                        reserve_params = {}
                        accepts_var_kw = True
                    if accepts_var_kw or "resume_snapshot" in reserve_params:
                        reserve_kwargs["resume_snapshot"] = session.resume_snapshot
                    reservation = await reserve_fn(probe_messages, **reserve_kwargs)
                else:
                    ledger = getattr(session.agent, "cost_ledger", None)
                    budget_checker = getattr(ledger, "check_daily_budget", None)
                    if callable(budget_checker):
                        budget_checker(label=f"web_session:{session.session_id}")
                session.messages.append(user_msg)
                agent_run_started = True
                run_kwargs = dict(
                    on_event=on_event,
                    trace_recorder=web_trace.trace_recorder,
                    session_id=session.session_id,
                    run_id=run_id,
                    resume_snapshot=session.resume_snapshot,
                )
                if reservation is not None:
                    try:
                        accepts = (
                            "budget_reservation"
                            in inspect.signature(session.agent.run).parameters
                        )
                    except (TypeError, ValueError):
                        accepts = False
                    if accepts:
                        run_kwargs["budget_reservation"] = reservation
                    else:
                        releaser = getattr(
                            getattr(session.agent, "cost_ledger", None),
                            "release_daily_reservation",
                            None,
                        )
                        if callable(releaser):
                            releaser(reservation)
                await session.agent.run(session.messages, **run_kwargs)
            except asyncio.CancelledError:
                # AgentLoop.run's finally (pairing repair trace steps) already
                # ran before CancelledError propagated here.
                web_trace.finalize("cancelled")
                raise
            except Exception as exc:
                if isinstance(exc, DailyBudgetExceeded):
                    logger.warning("Session run rejected by budget: %s", exc)
                else:
                    logger.exception("Session run failed")
                error_data = {"message": f"{type(exc).__name__}: {exc}"}
                if isinstance(exc, DailyBudgetExceeded):
                    error_data["code"] = exc.code
                    error_data["reason"] = exc.to_dict()
                body = getattr(exc, HTTP_BODY_ATTRIBUTE, "")
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if isinstance(status, int):
                    # HTTP 错误即使 body 为空也保留状态码：群聊共享摘要仍可显示
                    # ``HTTP <status>``，同时不泄露任何 body。
                    error_data["status_code"] = status
                if isinstance(body, str) and body:
                    error_data["detail"] = _bounded_text(body)
                web_trace.finalize("error", error_data["message"])
                await queue.put({"type": "error", "data": error_data})
                await queue.put({
                    "type": "done",
                    "data": {
                        "content": "",
                        "stop_reason": "error",
                    },
                })
            else:
                content = ""
                if done_event is not None:
                    content = str((done_event.get("data") or {}).get("content") or "")
                web_trace.finalize("completed", content)
                if done_event is not None:
                    await queue.put(done_event)
            finally:
                # resume_snapshot 只消费一次：仅当 AgentLoop.run 确实被调用
                # （resume 分支已同步重建历史到 session.messages）后才清空；
                # 启动阶段图片/消息构造失败时必须保留快照，避免丢失恢复历史。
                if agent_run_started:
                    session.resume_snapshot = None
                # reasoning 降级状态回写（issue #256 D7）：**必须在这个子 task 内做**——
                # 置位发生在 LLM（同一子 task 的调用链），而 ContextVar 是单向的
                # （父写子可见、子写父不可见），放到 `_run_session_locked` 的
                # finally（父 task）会永远读到 False。session 是跨 task 共享对象，
                # 从这里写才能让「本会话持续禁用」在下一次 run 生效。
                # 只在**首次**降级时推事件（此后 session 已为 True，不再重复），
                # 满足 Q8 的「UI/debug 可见」。
                if is_reasoning_disabled() and not session.reasoning_disabled:
                    session.reasoning_disabled = True
                    await queue.put({
                        "type": "reasoning_disabled",
                        "data": {
                            "session_id": session.session_id,
                            "reason": "upstream rejected reasoning blocks; "
                                      "this session will stop sending them back",
                        },
                    })
                if not web_trace.finalized:
                    # Fallback for a normal return with no done event (fake
                    # agents) or paths that bypassed the else branch.
                    web_trace.finalize("completed", "")
                await queue.put(None)  # sentinel

        if observer is not None:
            session.agent.hooks.hooks.append(observer)
        agent_task = asyncio.create_task(run_agent())

        # 本回合的出口（Decision 4 的四态 + Decision 17 的「仅实际发言才触发」）：
        # 文本**只**取自本次 run 的 ``done`` 事件，绝不回退到「读 session 最后一条
        # assistant」——那条路径在并发被拒时会把陈旧内容当本轮产出。
        turn_text = ""
        turn_error = False
        turn_error_message = ""
        outer_cancelled = False
        try:
            # drain 永不退出、永远消费 queue（M2）：无绑定连接时事件被丢弃而不是
            # 无界堆积；单条连接 send 失败只摘该连接（channel.broadcast 内部处理），
            # SHALL NOT break、SHALL NOT cancel agent_task（D3）。
            while True:
                event = await queue.get()
                if event is None:
                    break
                event_type = event.get("type")
                if event_type == "done":
                    data = event.get("data") or {}
                    turn_text = str(data.get("content") or "")
                    if data.get("stop_reason") == "error":
                        turn_error = True
                elif event_type == "error":
                    turn_error = True
                    summary = _group_failure_summary(event.get("data") or {})
                    if summary:
                        # 不要用后续无状态码的 error 清空已得到的 HTTP 摘要。
                        turn_error_message = summary
                await channel.broadcast(event)
        except asyncio.CancelledError:
            outer_cancelled = True
            raise
        finally:
            # run 真正结束：pending 立即失败（既有语义，tasks 2.4）。断连走不到这里——
            # 断连只摘连接，run 继续跑到 sentinel。
            fail_pending_interactions(session, "session run ended")
            if not agent_task.done():
                agent_task.cancel()
            try:
                await agent_task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - 不让子 task 异常掩盖收尾
                logger.exception("Session run task failed unexpectedly")
            # Finalize AFTER agent_task settled so AgentLoop.run's finally
            # pairing-repair trace steps precede completion.
            if not web_trace.finalized:
                web_trace.finalize(
                    "cancelled" if outer_cancelled else "completed", ""
                )
            if observer is not None:
                # 覆盖正常结束/超时/取消/异常；必须在整个 run 的 finally 里摘除，
                # 不能只放在正常路径（否则后续 run 会重复触发）。
                session.agent.hooks.hooks = [
                    h for h in session.agent.hooks.hooks if h is not observer
                ]

        # Remove debug hook
        if self.debug_enabled:
            session.agent.hooks.hooks = [
                h for h in session.agent.hooks.hooks
                if not isinstance(h, DebugHook)
            ]

        # 回合出口落盘 + 通知监听者：**在 run 锁内**（`_run_session_locked` 由
        # `run_session` 在持锁状态下调用），所以读到的一定是本次 run 的产出。
        session.last_turn = TurnOutcome(
            status="failed" if turn_error else "text",
            text=turn_text,
            message=turn_error_message,
        )
        for listener in list(session.turn_listeners):
            try:
                await listener(session.last_turn, user_message)
            except Exception:  # noqa: BLE001 - 监听失败不得影响会话本身
                logger.exception("turn listener failed for session %s", session.session_id)



class WebSessionRunner:
    """``SessionRunner`` 的 web 实现（change ``web-agent-group-chat`` Decision 4）。

    契约的四条硬约束：

    - **返回值而非异常**：调用方（群聊编排器）不会因单个成员失败而中断整轮。
    - ``text`` **只来自本次 run**：读的是 ``session.last_turn``，而它只在
      ``_run_session_locked`` 的**锁内**被刷新。并发被拒时本方法在**读取之前**就
      返回 ``failed(run_in_progress)``，因此永远不会把上一次的产出当本轮发言。
    - 单轮超时按 ``timeout`` 出口返回；被拒 / 无产出映射为 ``failed``。
    - 静默由调用方给哨兵（``silent_marker``）时判定，判定依据仍是本次的文本。
    """

    def __init__(self, manager: SessionManager) -> None:
        self._manager = manager

    async def run(
        self,
        session_id: str,
        message: str,
        *,
        timeout: float | None = None,
        silent_marker: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> TurnOutcome:
        session = self._manager.get_session(session_id)
        if session is None:
            return TurnOutcome(
                status="failed", code="session_not_found",
                message=f"session {session_id} is not loaded",
            )
        if session.run_lock.locked():
            # 不要退化成「读 session 最后一条 assistant」：那条路径会把**陈旧内容**
            # 当本轮发言写进房间日志（design Decision 4 的关键约束）。
            return TurnOutcome(
                status="failed", code="run_in_progress",
                message="another run is already in progress",
            )
        effective_timeout = (
            DEFAULT_TURN_TIMEOUT_SECONDS if timeout is None else timeout
        )
        try:
            await asyncio.wait_for(
                self._manager.run_session(
                    session, message, progress=on_progress, allow_queue=False
                ),
                timeout=effective_timeout,
            )
        except (asyncio.TimeoutError, TimeoutError):
            return TurnOutcome(
                status="timeout",
                message=f"turn exceeded {effective_timeout:g}s",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 成员失败不中断整轮
            logger.exception("member run failed for %s", session_id)
            return TurnOutcome(
                status="failed", code=type(exc).__name__, message=str(exc)
            )

        outcome = session.last_turn
        if outcome is None:
            return TurnOutcome(
                status="failed", code="no_output",
                message="run produced no terminal event",
            )
        if outcome.status == "text" and silent_marker and is_silent(outcome.text, silent_marker):
            return TurnOutcome(status="silent")
        return outcome
