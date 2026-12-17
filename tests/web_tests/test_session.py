# tests/web/test_session.py
"""Unit tests for SessionManager and DebugHook with fake LLM."""
import asyncio
import os
import pytest
from unittest.mock import MagicMock

from agent.approval import ApprovalDecisionStatus
from agent.loop import AgentLoop
from agent.message import Message
from agent.llm import LLMResponse, ToolCallDelta
from agent.tools.base import Tool, tool_parameters
from agent.tools.registry import ToolRegistry
from agent.hooks.manager import HookManager
from agent.run_config import AgentMode
from agent.tool_permissions import ToolCapability, ToolPermission, ToolRiskLevel

from web.session import (
    AgentSession,
    ConnectionHandle,
    SessionManager,
    WebApprovalHandler,
)
from web.debug_hook import DebugHook, debug_enabled
from tests.support.llm_harness import ScriptedLLM, stream_script


@tool_parameters(name="Echo", description="Echo tool", parameters={"type": "object", "properties": {}, "required": []})
class EchoTool(Tool):
    name = "Echo"
    description = "Echo tool"
    parameters = {}

    async def execute(self, **kwargs) -> str:
        return "echo!"


@tool_parameters(name="HighRisk", description="High risk", parameters={"type": "object", "properties": {}, "required": []})
class HighRiskTool(Tool):
    name = "HighRisk"
    description = "High risk"
    parameters = {}
    permission = ToolPermission(
        capabilities=frozenset({ToolCapability.COMMAND_EXECUTE}),
        risk_level=ToolRiskLevel.HIGH,
    )

    async def execute(self, **kwargs) -> str:
        return "approved high risk"


def make_session(agent):
    session = AgentSession("test-session", agent)
    session.init_messages()
    return session


@pytest.mark.asyncio
async def test_create_session():
    """Session manager creates a session with unique ID."""
    mock_llm = ScriptedLLM([LLMResponse(content="Hello")])
    manager = SessionManager()
    session = manager.create_session(mock_llm, tools=[EchoTool()])
    assert len(session.session_id) == 12
    # System prompt is now injected dynamically by ContextBuilder at LLM call
    # time, not stored as a static message in session.messages.
    assert session.messages == []


@pytest.mark.asyncio
async def test_create_session_uses_normalized_mode():
    """Session manager normalizes mode when constructing AgentLoop."""
    mock_llm = ScriptedLLM([LLMResponse(content="Hello")])
    manager = SessionManager(mode="read-only")
    session = manager.create_session(mock_llm, tools=[EchoTool()])

    assert session.agent.run_config.mode is AgentMode.READ_ONLY


@pytest.mark.asyncio
async def test_chat_simple_text_response():
    """Mock LLM returns text → run_session yields llm_response and done events."""
    mock_llm = ScriptedLLM([LLMResponse(content="Hello, user!")])
    manager = SessionManager()
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=ToolRegistry(),
        hooks=HookManager(),
    ))

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "hi", ws_send=collect)

    event_types = [e["type"] for e in events]
    assert "run_started" in event_types
    assert "llm_response" in event_types
    assert "done" in event_types
    # Verify llm_response has content
    llm_resp = next(e for e in events if e["type"] == "llm_response")
    assert llm_resp["data"]["content"] == "Hello, user!"


@pytest.mark.asyncio
async def test_run_session_forwards_assistant_delta_and_streamed_response():
    manager = SessionManager()
    session = make_session(AgentLoop(
        llm=ScriptedLLM([stream_script("Hel", "lo")], stream=True),
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
    ))

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "hi", ws_send=collect)

    event_types = [event["type"] for event in events]
    assert event_types == [
        "run_started",
        "assistant_delta",
        "assistant_delta",
        "assistant_stream_complete",
        "llm_response",
        "done",
    ]
    assert [event["data"].get("delta") for event in events if event["type"] == "assistant_delta"] == ["Hel", "lo"]
    llm_response = next(event for event in events if event["type"] == "llm_response")
    assert llm_response["data"]["streamed"] is True


@pytest.mark.asyncio
async def test_run_session_emits_error_event_when_agent_run_fails():
    manager = SessionManager()
    session = make_session(AgentLoop(
        llm=ScriptedLLM([RuntimeError("provider unavailable")]),
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
    ))

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "hi", ws_send=collect)

    error = next(e for e in events if e["type"] == "error")
    done = events[-1]
    assert error["data"]["message"] == "RuntimeError: provider unavailable"
    assert done["type"] == "done"
    assert done["data"]["stop_reason"] == "error"


@pytest.mark.asyncio
async def test_run_session_forwards_planning_events():
    """Planning state updates are forwarded through the WebSocket event queue."""
    class PlanningLLM:
        def __init__(self):
            self.loop = None

        async def chat(self, messages, tools=None, model="gpt-4"):
            await self.loop.set_plan(["Read docs"])
            await self.loop.update_plan_item("item-1", "in_progress")
            return LLMResponse(content="planned")

    mock_llm = PlanningLLM()
    manager = SessionManager()
    agent = AgentLoop(
        llm=mock_llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
    )
    mock_llm.loop = agent
    session = make_session(agent)

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "hi", ws_send=collect)

    planning_events = [
        event for event in events
        if event["type"] == "planning_state_updated"
    ]
    assert len(planning_events) == 2
    assert planning_events[-1]["data"]["summary"]["current_item"]["id"] == "item-1"


@pytest.mark.asyncio
async def test_chat_with_tool_calls():
    """Mock LLM returns tool_calls → run_session yields tool events."""
    mock_llm = ScriptedLLM([
        LLMResponse(
            content=None,
            tool_calls=[ToolCallDelta(id="c1", name="Echo", arguments="{}")],
            stop_reason="tool_calls",
        ),
        LLMResponse(content="Done after tool", stop_reason="end_turn"),
    ])
    registry = ToolRegistry()
    registry.register(EchoTool())
    manager = SessionManager()
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=registry, hooks=HookManager(),
    ))

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "echo test", ws_send=collect)

    event_types = [e["type"] for e in events]
    assert "llm_response" in event_types
    assert "tool_call" in event_types
    assert "tool_result" in event_types or any(
        e["type"] == "llm_response" and e["data"].get("tool_calls")
        for e in events
    )
    assert "done" in event_types


@pytest.mark.asyncio
async def test_run_session_accepts_web_approval_response_for_high_risk_tool():
    mock_llm = ScriptedLLM([
        LLMResponse(
            content=None,
            tool_calls=[ToolCallDelta(id="c1", name="HighRisk", arguments="{}")],
            stop_reason="tool_calls",
        ),
        LLMResponse(content="Done after tool", stop_reason="end_turn"),
    ])
    registry = ToolRegistry()
    registry.register(HighRiskTool())
    manager = SessionManager()
    agent = AgentLoop(
        llm=mock_llm,
        tool_registry=registry,
        hooks=HookManager(),
    )
    session = make_session(agent)
    agent.approval_handler = session.approval_handler
    events = []
    incoming = asyncio.Queue()

    async def collect(event):
        events.append(event)
        if event["type"] == "approval_request":
            await incoming.put({
                "type": "approval_response",
                "approval_id": event["data"]["approval_id"],
                "decision": "approved",
            })

    async def receive():
        return await incoming.get()

    await manager.run_session(
        session,
        "run high risk",
        ws_send=collect,
        ws_receive=receive,
    )

    event_types = [event["type"] for event in events]
    assert "approval_request" in event_types
    assert any(
        event["type"] == "approval_response"
        and event["data"]["status"] == "approved"
        for event in events
    )
    tool_result = next(event for event in events if event["type"] == "tool_result")
    # D12: full text no longer rides the event; the display metadata (incl. preview)
    # and the stable tool_call_id do.
    assert "result" not in tool_result["data"]
    assert tool_result["data"]["tool_call_id"] == "c1"
    assert "approved high risk" in tool_result["data"]["display"]["preview"]


@pytest.mark.asyncio
async def test_web_approval_handler_isolates_sessions():
    first = WebApprovalHandler("session-1")
    second = WebApprovalHandler("session-2")
    request = _web_approval_request("approval-1")

    pending = asyncio.create_task(first.request_approval(request))
    await asyncio.sleep(0)

    assert second.submit_response("approval-1", "approved") is False
    assert first.submit_response("approval-1", "approved") is True
    response = await pending
    assert response.status.value == "approved"


@pytest.mark.asyncio
async def test_web_approval_handler_fail_pending_returns_unavailable():
    handler = WebApprovalHandler("session-1")
    pending = asyncio.create_task(handler.request_approval(_web_approval_request("approval-1")))
    await asyncio.sleep(0)

    handler.fail_pending("session reset")
    response = await pending

    assert response.status.value == "unavailable"
    assert response.reason == "session reset"


def _web_approval_request(approval_id: str):
    from agent.approval import ApprovalRequest

    return ApprovalRequest(
        approval_id=approval_id,
        tool_call_id="call-1",
        tool_name="HighRisk",
        mode="build",
        capability=["command_execute"],
        risk="high",
        origin="builtin",
        reason="test",
        profile_name="build_default",
        redacted_args={},
        args_summary="{}",
        session_id="session-1",
        run_id="run-1",
    )


@pytest.mark.asyncio
async def test_tool_result_event_includes_display_metadata_for_long_result():
    @tool_parameters(name="LongTool", description="Long tool", parameters={"type": "object", "properties": {}, "required": []})
    class LongTool(Tool):
        name = "LongTool"
        description = "Long tool"
        parameters = {}

        async def execute(self, **kwargs) -> str:
            return "x" * 5000

    mock_llm = ScriptedLLM([
        LLMResponse(
            content=None,
            tool_calls=[ToolCallDelta(id="c1", name="LongTool", arguments="{}")],
            stop_reason="tool_calls",
        ),
        LLMResponse(content="Done after tool", stop_reason="end_turn"),
    ])
    registry = ToolRegistry()
    registry.register(LongTool())
    manager = SessionManager()
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=registry, hooks=HookManager(),
    ))

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "long test", ws_send=collect)

    tool_result = next(e for e in events if e["type"] == "tool_result")
    display = tool_result["data"]["display"]
    # D12: no full text on the event; the frontend fetches it on Expand by
    # tool_call_id. The display metadata (preview/counts) still travels.
    assert "result" not in tool_result["data"]
    assert tool_result["data"]["tool_call_id"] == "c1"
    assert display["collapsed"] is True
    assert display["char_count"] == 5000
    assert display["preview"] == "x" * 1200

    # The on-demand endpoint returns the verbatim full text for that id.
    from web.session import resolve_tool_result

    payload = resolve_tool_result(session, "c1")
    assert payload["missing"] is False
    assert payload["content"] == "x" * 5000


@pytest.mark.asyncio
async def test_chat_max_iterations():
    """Loop stops at max_iterations."""
    mock_llm = ScriptedLLM([
        LLMResponse(
            content=None,
            tool_calls=[ToolCallDelta(id="c1", name="Echo", arguments="{}")],
            stop_reason="tool_calls",
        ),
    ] * 10)
    registry = ToolRegistry()
    registry.register(EchoTool())
    agent = AgentLoop(
        llm=mock_llm, tool_registry=registry, hooks=HookManager(),
        max_iterations=2,
    )
    session = make_session(agent)

    events = []

    async def collect(e):
        events.append(e)

    manager = SessionManager()
    await manager.run_session(session, "test", ws_send=collect)

    done_events = [e for e in events if e["type"] == "done"]
    assert len(done_events) == 1
    assert done_events[0]["data"]["stop_reason"] == "max_iterations"


@pytest.mark.asyncio
async def test_session_message_history():
    """Messages accumulate correctly across turns."""
    mock_llm = ScriptedLLM([LLMResponse(content="Response 1"), LLMResponse(content="Response 2")])
    manager = SessionManager()
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=ToolRegistry(), hooks=HookManager(),
    ))

    async def collect(e):
        pass

    await manager.run_session(session, "msg 1", ws_send=collect)
    assert len([m for m in session.messages if m.role == "user"]) >= 1

    await manager.run_session(session, "msg 2", ws_send=collect)
    user_msgs = [m for m in session.messages if m.role == "user"]
    assert len(user_msgs) >= 2


@pytest.mark.asyncio
async def test_session_messages_include_assistant_response():
    """run_session 后 session.messages 应包含 assistant 最终回复。
    Regression test for: loop.py 返回前未 append 导致多轮对话失忆。
    """
    mock_llm = ScriptedLLM([LLMResponse(content="Response 1")])
    manager = SessionManager()
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=ToolRegistry(), hooks=HookManager(),
    ))

    async def collect(e):
        pass

    await manager.run_session(session, "msg 1", ws_send=collect)

    assistant_msgs = [m for m in session.messages if m.role == "assistant"]
    assert len(assistant_msgs) >= 1, "assistant response should be in session.messages"
    assert assistant_msgs[-1].content == "Response 1"


@pytest.mark.asyncio
async def test_session_message_history_with_tool():
    """多轮对话含工具调用时，assistant 回复应完整记录。"""
    mock_llm = ScriptedLLM([
        LLMResponse(
            content=None,
            tool_calls=[ToolCallDelta(id="c1", name="Echo", arguments="{}")],
            stop_reason="tool_calls",
        ),
        LLMResponse(content="Done after tool", stop_reason="end_turn"),
        LLMResponse(content="Second response", stop_reason="end_turn"),
    ])
    registry = ToolRegistry()
    registry.register(EchoTool())
    manager = SessionManager()
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=registry, hooks=HookManager(),
    ))

    async def collect(e):
        pass

    await manager.run_session(session, "echo test", ws_send=collect)
    await manager.run_session(session, "second msg", ws_send=collect)

    assistant_msgs = [m for m in session.messages if m.role == "assistant"]
    assert len(assistant_msgs) >= 2, f"Expected >=2 assistant msgs, got {len(assistant_msgs)}"
    assert assistant_msgs[-1].content == "Second response"


@pytest.mark.asyncio
async def test_debug_events_emitted():
    """DebugHook emits structured debug events when enabled."""
    mock_llm = ScriptedLLM([LLMResponse(content="Hello")])
    manager = SessionManager(debug_enabled=True)
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=ToolRegistry(), hooks=HookManager(),
    ))

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "hi", ws_send=collect)

    debug_events = [e for e in events if e["type"] == "debug"]
    phases = [e["phase"] for e in debug_events]
    assert "before_iteration" in phases
    assert "after_llm_call" in phases
    assert "on_completion" in phases


@pytest.mark.asyncio
async def test_debug_events_contain_full_messages():
    """before_iteration event contains the full message snapshot."""
    mock_llm = ScriptedLLM([LLMResponse(content="Hello")])
    manager = SessionManager(debug_enabled=True)
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=ToolRegistry(), hooks=HookManager(),
    ))

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "hi", ws_send=collect)

    before_iter = [e for e in events if e["type"] == "debug" and e["phase"] == "before_iteration"]
    assert len(before_iter) >= 1
    msgs = before_iter[0]["data"]["messages"]
    # before_iteration now fires with contextualized messages (including
    # ContextBuilder output: SystemPrompt, ASTER.md, memory, skills, etc.).
    assert len(msgs) >= 2  # system (context block) + user
    for msg in msgs:
        assert "role" in msg
        assert "content" in msg
    system_msgs = [m for m in msgs if m["role"] == "system"]
    assert len(system_msgs) >= 1
    assert len(system_msgs[0]["content"]) > 0


@pytest.mark.asyncio
async def test_debug_events_include_incrementing_turns_across_chat_runs():
    mock_llm = ScriptedLLM([LLMResponse(content="One"), LLMResponse(content="Two")])
    manager = SessionManager(debug_enabled=True)
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=ToolRegistry(), hooks=HookManager(),
    ))

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "first", ws_send=collect)
    await manager.run_session(session, "second", ws_send=collect)

    before_iter_events = [
        e for e in events
        if e["type"] == "debug" and e["phase"] == "before_iteration"
    ]
    assert [e["turn"] for e in before_iter_events] == [1, 2]
    assert [e["iteration"] for e in before_iter_events] == [0, 0]


@pytest.mark.asyncio
async def test_debug_disabled_no_events():
    """When debug is disabled, no debug events are emitted."""
    mock_llm = ScriptedLLM([LLMResponse(content="Hello")])
    manager = SessionManager(debug_enabled=False)
    session = make_session(AgentLoop(
        llm=mock_llm, tool_registry=ToolRegistry(), hooks=HookManager(),
    ))

    events = []

    async def collect(e):
        events.append(e)

    await manager.run_session(session, "hi", ws_send=collect)

    debug_events = [e for e in events if e["type"] == "debug"]
    assert len(debug_events) == 0


@pytest.mark.asyncio
async def test_debug_hook_standalone():
    """DebugHook correctly captures iteration state as a standalone Hook."""
    events = []

    def emit(e):
        events.append(e)

    hook = DebugHook(emit=emit)
    assert hook._enabled == debug_enabled()

    messages = [Message(role="system", content="test prompt"), Message(role="user", content="hello")]
    await hook.before_iteration(0, messages)
    assert len(events) >= (1 if hook._enabled else 0)

    if hook._enabled:
        assert events[0]["phase"] == "before_iteration"
        assert events[0]["data"]["messages"][0]["content"] == "test prompt"


def test_debug_enabled_with_env():
    """debug_enabled() respects ASTERWYND_DEBUG env var."""
    # Save
    old = os.environ.get("ASTERWYND_DEBUG", "")
    try:
        os.environ["ASTERWYND_DEBUG"] = "enabled"
        assert debug_enabled() is True
        os.environ["ASTERWYND_DEBUG"] = "1"
        assert debug_enabled() is True
        os.environ["ASTERWYND_DEBUG"] = "true"
        assert debug_enabled() is True
        os.environ["ASTERWYND_DEBUG"] = "0"
        assert debug_enabled() is False
        del os.environ["ASTERWYND_DEBUG"]
        assert debug_enabled() is False
    finally:
        os.environ["ASTERWYND_DEBUG"] = old


@pytest.mark.asyncio
async def test_run_session_survives_ws_send_failure_after_disconnect():
    """ws 关闭后 ws_send 抛异常时，run_session 应正常返回、不抛、不悬空（issue #193）。

    新语义（change web-reconnect-pending-interaction D3/D9）：send 失败不再 ``break``
    掉 drain，而是只摘掉该连接——run **继续跑完**，agent 调用次数与无断连时一致，
    run 正常结束后释放锁。断言从「断连即收尾」升级为「断连不打断 run」。
    """
    mock_llm = ScriptedLLM([
        stream_script(LLMResponse(content="Hello, user!", stop_reason="end_turn")),
    ])
    manager = SessionManager()
    registry = ToolRegistry()
    session = AgentSession(
        session_id="ws-disconnect",
        agent=AgentLoop(
            llm=mock_llm,
            tool_registry=registry,
            hooks=HookManager(),
        ),
        approval_handler=WebApprovalHandler("ws-disconnect"),
        question_handler=None,
    )
    session.init_messages()

    sent = []

    async def fail_after_first(event):
        sent.append(event)
        raise RuntimeError("Unexpected ASGI message 'websocket.send'")

    # 不应抛异常：ws_send 失败应被吞掉，run 继续跑到 sentinel 后正常收尾。
    await manager.run_session(session, "hi", ws_send=fail_after_first)

    assert len(sent) >= 1
    # run 正常跑完（未被断连打断）：agent 走完了脚本里的全部调用。
    assert mock_llm.call_count == 1
    # 正常结束（未悬空）：锁已释放，可再次 run。
    assert not session.run_lock.locked()
    # 失败的连接已被摘掉，不残留在出口上。
    assert session.event_channel.handles == ()


@pytest.mark.asyncio
async def test_run_session_continues_after_send_failure_and_broadcasts_to_survivor():
    """一条连接 send 失败不影响另一条：run 继续跑并把后续事件广播给存活连接。"""
    mock_llm = ScriptedLLM([
        stream_script(LLMResponse(content="Hello, user!", stop_reason="end_turn")),
    ])
    manager = SessionManager()
    session = AgentSession(
        session_id="ws-multi",
        agent=AgentLoop(llm=mock_llm, tool_registry=ToolRegistry(), hooks=HookManager()),
        approval_handler=WebApprovalHandler("ws-multi"),
        question_handler=None,
    )
    session.init_messages()

    survivor_events: list[dict] = []

    async def dead_send(event):
        raise RuntimeError("Unexpected ASGI message 'websocket.send'")

    async def survivor_send(event):
        survivor_events.append(event)

    # 死连接先绑定；run_session 的 ``handle`` 指向它，但广播会同时投给存活连接。
    dead_handle = session.event_channel.attach(ConnectionHandle(dead_send, label="dead"))
    session.event_channel.attach(ConnectionHandle(survivor_send, label="survivor"))

    await manager.run_session(session, "hi", ws_receive=None, handle=dead_handle)

    assert mock_llm.call_count == 1
    assert not session.run_lock.locked()
    # 死连接被摘掉，存活连接完整收到 run 的事件流。
    assert [h.label for h in session.event_channel.handles] == ["survivor"]
    assert any(e["type"] == "done" for e in survivor_events), survivor_events


@pytest.mark.asyncio
async def test_drain_keeps_consuming_after_all_connections_detached():
    """drain 永远消费 queue（M2）：没有观察者时事件被丢弃，run 仍跑到收尾。

    审阅 Issue 3 修正：原版用 ``ScriptedLLM`` 一口气跑完，断言对「drain 是否提前
    退出」不敏感（把 drain 改回「无观察者即 break」测试照样绿）。这里从**第一条事件
    起**出口就是空的（run_session 不传 ws_send/handle），并且 LLM 会阻塞到测试放行——
    提前退出的 drain 会在 run_started 处 break 并 cancel 掉 agent_task，run 就永远
    到不了 ``finished``。
    """
    release = asyncio.Event()
    llm = _GatedLLM(release)
    manager = SessionManager()
    session = AgentSession(
        session_id="ws-nobody",
        agent=AgentLoop(llm=llm, tool_registry=ToolRegistry(), hooks=HookManager()),
        approval_handler=WebApprovalHandler("ws-nobody"),
        question_handler=None,
    )
    session.init_messages()
    assert session.event_channel.handles == ()

    run_task = asyncio.create_task(manager.run_session(session, "hi"))
    # run 已经开始（agent_task 已被调度、锁已持有）但还没跑完。
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    assert session.run_lock.locked()
    assert not llm.finished.is_set()

    release.set()
    await asyncio.wait_for(run_task, timeout=5.0)

    # run 跑完了：drain 没有因为「没人收」就退出并 cancel 掉 agent_task。
    assert llm.finished.is_set(), "drain 在无观察者时提前退出，run 被打断"
    assert llm.call_count == 1
    assert not session.run_lock.locked()


@pytest.mark.asyncio
async def test_event_channel_broadcast_without_connections_is_noop():
    """出口没有绑定连接时广播是安全空操作（run 不在且无人连接时不得报错）。"""
    from web.session import SessionEventChannel

    channel = SessionEventChannel("s-empty")
    assert await channel.broadcast({"type": "done"}) == 0
    assert await channel.send_to(None, {"type": "done"}) is False


@pytest.mark.asyncio
async def test_event_channel_detach_one_keeps_others():
    """摘掉一条连接不影响其他连接继续收事件（D7）。"""
    from web.session import ConnectionHandle, SessionEventChannel

    channel = SessionEventChannel("s-multi")
    first_seen: list[dict] = []
    second_seen: list[dict] = []

    async def first_send(event):
        first_seen.append(event)

    async def second_send(event):
        second_seen.append(event)

    first = channel.attach(ConnectionHandle(first_send, label="first"))
    channel.attach(ConnectionHandle(second_send, label="second"))
    await channel.broadcast({"type": "a"})
    first.detach()
    await channel.broadcast({"type": "b"})

    assert [e["type"] for e in first_seen] == ["a"]
    assert [e["type"] for e in second_seen] == ["a", "b"]
    assert len(channel) == 1


@pytest.mark.asyncio
async def test_receive_disconnect_does_not_fail_pending():
    """断连（ws_receive 抛异常）不再 fail_pending（D2）。"""
    manager = SessionManager()
    session = AgentSession(
        session_id="ws-pending",
        agent=AgentLoop(
            llm=ScriptedLLM([LLMResponse(content="ok")]),
            tool_registry=ToolRegistry(),
            hooks=HookManager(),
        ),
    )
    session.init_messages()

    request = _web_approval_request("approval-1")
    pending = asyncio.create_task(session.approval_handler.request_approval(request))
    await asyncio.sleep(0)

    async def broken_receive():
        raise RuntimeError("websocket disconnected")

    await manager._receive_interactions(
        session, broken_receive, session.event_channel, None
    )

    # pending 仍然有效：future 未 resolve，可补发、可作答。
    assert session.approval_handler.pending_approval_id == "approval-1"
    assert session.approval_handler.submit_response("approval-1", "approved") is True
    assert (await pending).status is ApprovalDecisionStatus.APPROVED


@pytest.mark.asyncio
async def test_reset_during_run_fails_pending_but_run_continues():
    """D8：run 期间 reset 立即失败 pending，但不会终止 run（run 仍跑完、锁仍释放）。"""
    class GatedLLM(ScriptedLLM):
        """第一次调用卡在 gate 上，让「run 仍在执行」成为确定状态而不是抢时序。"""

        def __init__(self, responses):
            super().__init__(responses)
            self.gate = asyncio.Event()
            self.started = asyncio.Event()

        async def chat(self, messages, tools=None, model="gpt-4"):
            self.started.set()
            await self.gate.wait()
            return await super().chat(messages, tools, model)

    mock_llm = GatedLLM([LLMResponse(content="finished anyway", stop_reason="end_turn")])
    manager = SessionManager()
    session = AgentSession(
        session_id="ws-reset",
        agent=AgentLoop(llm=mock_llm, tool_registry=ToolRegistry(), hooks=HookManager()),
    )
    session.init_messages()

    incoming: asyncio.Queue = asyncio.Queue()

    async def receive():
        return await incoming.get()

    run_task = asyncio.create_task(
        manager.run_session(session, "hi", ws_receive=receive)
    )
    await asyncio.wait_for(mock_llm.started.wait(), timeout=2.0)
    assert session.run_lock.locked()

    # run 期间建立 pending，再投 reset：pending 立即失败（既有语义）。
    request = _web_approval_request("approval-reset")
    pending = asyncio.create_task(session.approval_handler.request_approval(request))
    await asyncio.sleep(0)
    await incoming.put({"type": "reset"})
    response = await asyncio.wait_for(pending, timeout=1.0)
    assert response.status is ApprovalDecisionStatus.UNAVAILABLE
    assert response.reason == "reset received"

    mock_llm.gate.set()
    await asyncio.wait_for(run_task, timeout=5.0)
    # run 没有被 reset 终止：跑完并释放锁。
    assert mock_llm.call_count == 1
    assert not session.run_lock.locked()


# ---------------------------------------------------------------------------
# pending 交互跨连接存活（change web-reconnect-pending-interaction, tasks 1.x/5.1）
# ---------------------------------------------------------------------------


def _web_question(question_id: str = "q-1") -> "Question":
    from agent.question import Question

    return Question(
        question_id=question_id,
        title="选择分支",
        body="要走哪条路？",
        options=["a", "b"],
    )


@pytest.mark.asyncio
async def test_web_approval_handler_keeps_replayable_payload():
    """tasks 1.2：pending 审批保留 ``to_event_data()`` 载荷，访问器一次返回 (id, payload)。"""
    handler = WebApprovalHandler("session-1")
    request = _web_approval_request("approval-1")
    pending = asyncio.create_task(handler.request_approval(request))
    await asyncio.sleep(0)

    snapshot = handler.pending_approval_payload()
    assert snapshot is not None
    approval_id, payload = snapshot
    assert approval_id == "approval-1"
    assert payload == request.to_event_data()

    handler.submit_response("approval-1", "approved")
    await pending
    # 作答后（future 已 done）不再处于 pending 集合 → 不补发。
    assert handler.pending_approval_payload() is None


@pytest.mark.asyncio
async def test_web_question_handler_keeps_replayable_payload():
    """tasks 1.1：pending 提问保留载荷；访问器原子返回 (question_id, payload)。"""
    from web.session import WebQuestionHandler

    handler = WebQuestionHandler("session-1")
    question = _web_question("q-1")
    pending = asyncio.create_task(handler.ask_question(question))
    await asyncio.sleep(0)

    snapshot = handler.pending_question_payload()
    assert snapshot is not None
    question_id, payload = snapshot
    assert question_id == "q-1"
    assert payload == question.to_event_data()

    handler.submit_answer("q-1", "a")
    await pending
    assert handler.pending_question_payload() is None


@pytest.mark.asyncio
async def test_pending_payload_accessors_return_none_when_idle():
    """无 pending 时访问器返回 None（防补发凭空造卡片）。"""
    from web.session import WebQuestionHandler

    assert WebApprovalHandler("s").pending_approval_payload() is None
    assert WebQuestionHandler("s").pending_question_payload() is None


@pytest.mark.asyncio
async def test_web_approval_handler_times_out_fail_closed():
    """tasks 1.3：审批超时一律 fail-closed（UNAVAILABLE），不再无限等待（Q1）。"""
    handler = WebApprovalHandler("session-1", timeout_seconds=0.05)

    response = await handler.request_approval(_web_approval_request("approval-1"))

    assert response.approval_id == "approval-1"
    assert response.status is ApprovalDecisionStatus.UNAVAILABLE
    assert "timed out" in response.reason
    # 超时后槽位释放，下一个审批可以建立。
    assert handler.pending_approval_payload() is None


@pytest.mark.asyncio
async def test_web_question_handler_times_out():
    """tasks 1.3：提问超时走配置值，返回 [Error: ... timed out ...]。"""
    from web.session import WebQuestionHandler

    handler = WebQuestionHandler("session-1", timeout_seconds=0.05)

    answer = await handler.ask_question(_web_question("q-1"))

    assert answer.question_id == "q-1"
    assert answer.answer.startswith("[Error:")
    assert "timed out" in answer.answer
    assert handler.pending_question_payload() is None


@pytest.mark.asyncio
async def test_handler_timeout_does_not_reset_on_disconnect():
    """tasks 1.3 / 5.1：超时是「总等待时长」，连接断开不重置计时。

    用「先等一段时间再重连/无重连」的最短路径固化：pending 建立后即使没人作答，
    到期即失败，不会因为「期间发生过一次未知的断连」而延长。
    """
    handler = WebApprovalHandler("session-1", timeout_seconds=0.05)
    pending = asyncio.create_task(handler.request_approval(_web_approval_request("approval-1")))
    await asyncio.sleep(0.02)
    # 断连语义在这个 change 里退化为「什么都不做」（不 fail、不重置计时）。
    await asyncio.sleep(0.05)

    response = await pending
    assert response.status is ApprovalDecisionStatus.UNAVAILABLE

class _GatedLLM(ScriptedLLM):
    """在 run 中途阻塞的 LLM：把「run 仍在执行」变成确定状态而不是抢时序。"""

    def __init__(self, release: asyncio.Event, response: str = "finished"):
        super().__init__([LLMResponse(content=response, stop_reason="end_turn")])
        self._release = release
        self.started = asyncio.Event()
        self.finished = asyncio.Event()

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.started.set()
        await self._release.wait()
        response = await super().chat(messages, tools, model)
        self.finished.set()
        return response


# ── 历史补发携带 reasoning（issue #256 D9）─────────────────────────────

def test_build_history_payload_includes_reasoning():
    """重连补发的 session_history 必须携带 reasoning，否则重连后折叠区消失。"""
    from web.session import build_history_payload
    from agent.message import Message, ReasoningBlock

    session = AgentSession("s-reason", None)
    session.messages = [
        Message(role="user", content="读文件"),
        Message(role="assistant", content="已读", reasoning=[
            ReasoningBlock(text="先看文件A", opaque="sig-A"),
        ]),
    ]

    payload = build_history_payload(session)
    msgs = payload["data"]["messages"]

    assert msgs[1]["reasoning"] == "先看文件A", "历史补发丢了 reasoning"
    # opaque 不外发（前端只消费可展示文本）
    assert "sig-A" not in str(msgs[1])


def test_build_history_payload_without_reasoning_is_none():
    """无 reasoning 的消息该字段为 None（前端据此不渲染折叠区）。"""
    from web.session import build_history_payload
    from agent.message import Message

    session = AgentSession("s-noreason", None)
    session.messages = [Message(role="assistant", content="直接回答")]

    payload = build_history_payload(session)
    assert payload["data"]["messages"][0]["reasoning"] is None


def test_build_history_payload_projects_tool_calls_for_tool_rows():
    """历史补发必须带 ``tool_call_id`` 与 assistant 的 ``tool_calls``（id/name）。

    change ``harness-style-web-transcript``（grill Q6）：``role: "tool"`` 的消息只有
    ``tool_call_id``，工具名只存在于前一条 assistant 消息的 ``tool_calls`` 里。少了这份
    投影，重连后每个工具结果都渲染成无法分辨的「工具结果」行。

    只发 id/name 是刻意的：``arguments`` 量级不可控（``Write`` 的内容可达数 MB），而
    历史补发在重连首屏的关键路径上。
    """
    from agent.llm import ToolCallDelta
    from agent.message import Message, tool_result_message
    from web.session import build_history_payload

    session = AgentSession("s-tools", None)
    session.messages = [
        Message(role="user", content="跑测试"),
        Message(
            role="assistant",
            content="",
            tool_calls=[ToolCallDelta(id="t1", name="Bash", arguments='{"cmd": "pytest -q"}')],
        ),
        tool_result_message("t1", '{"exit_code": 0, "stdout": "ok"}'),
    ]

    messages = build_history_payload(session)["data"]["messages"]

    assert messages[1]["tool_calls"] == [{"id": "t1", "name": "Bash"}]
    assert messages[2]["tool_call_id"] == "t1"
    # 参数不外发（量级不可控），只发「哪个调用」。
    assert "arguments" not in str(messages[1]["tool_calls"])
    # 无工具调用的消息不产出空列表/空串噪声（前端按 falsy 判断）。
    assert messages[0]["tool_calls"] is None
    assert messages[0]["tool_call_id"] is None


# ── reasoning 降级标志的 session 级语义（issue #256 D7 / 审阅 S-1）─────

@pytest.mark.asyncio
async def test_reasoning_disabled_written_back_from_real_run_path():
    """降级标志必须经**真实 run 路径**回写到 session（issue #256 S-1）。

    Round 2 审阅证伪的形态：回写曾放在 `_run_session_locked` 的 finally（父
    task），而 LLM 的置位发生在 `run_agent` 子 task —— ContextVar 单向
    （父写子可见、子写父不可见），父 task 永远读到 False。测试必须走真实
    `SessionManager.run_session`，否则「删掉回写」这种变异不会被捕获。
    """
    from agent.anthropic_llm import _reasoning_disabled

    class _DegradingAgent:
        """模拟 LLM 命中 reasoning 400 时置位 ContextVar 的行为。"""
        class _RS:
            current_mode = type("M", (), {"value": "build"})()
        runtime_state = _RS()

        async def run(self, messages, on_event=None, session_id=None, resume_snapshot=None, trace_recorder=None, run_id=None):
            # 真实路径下这里在 run_agent 子 task 内执行
            _reasoning_disabled.set(True)

    manager = SessionManager()
    session = AgentSession("s-d7-real", _DegradingAgent())
    session.init_messages()

    await manager.run_session(session, "hi")

    assert session.reasoning_disabled is True, "回写未从子 task 到达 session"


@pytest.mark.asyncio
async def test_reasoning_disabled_injected_into_next_run():
    """session 上的降级标志必须在后续 run 注入上下文（跨 run 生效）。"""
    from agent.anthropic_llm import _reasoning_disabled

    seen = {}

    class _SpyAgent:
        class _RS:
            current_mode = type("M", (), {"value": "build"})()
        runtime_state = _RS()

        async def run(self, messages, on_event=None, session_id=None, resume_snapshot=None, trace_recorder=None, run_id=None):
            seen["injected"] = _reasoning_disabled.get()

    manager = SessionManager()
    session = AgentSession("s-d7-inject", _SpyAgent())
    session.init_messages()
    session.reasoning_disabled = True   # 上一轮留下的降级

    await manager.run_session(session, "hi")

    assert seen["injected"] is True, "降级标志未注入到下一次 run"


@pytest.mark.asyncio
async def test_reasoning_disabled_emits_visible_event_once():
    """首次降级时推 reasoning_disabled 事件（Q8：UI/debug 可见），且只推一次。"""
    from agent.anthropic_llm import _reasoning_disabled

    class _DegradingAgent:
        class _RS:
            current_mode = type("M", (), {"value": "build"})()
        runtime_state = _RS()

        async def run(self, messages, on_event=None, session_id=None, resume_snapshot=None, trace_recorder=None, run_id=None):
            _reasoning_disabled.set(True)

    manager = SessionManager()
    session = AgentSession("s-d7-event", _DegradingAgent())
    session.init_messages()

    events = []
    async def collect(e):
        events.append(e)

    await manager.run_session(session, "hi", ws_send=collect)
    types = [e["type"] for e in events]
    assert types.count("reasoning_disabled") == 1, f"应恰好一次可见事件: {types}"
    assert session.reasoning_disabled is True


# ---------------------------------------------------------------------------
# change supervisor-s0-seams: follow-up queue + Web run trace persistence
# ---------------------------------------------------------------------------

import json


class _FirstCallGatedLLM(ScriptedLLM):
    """Block the first chat call until ``gate`` is set (deterministic active run)."""

    def __init__(self, responses):
        super().__init__(responses)
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        if self._first:
            self._first = False
            self.started.set()
            await self.gate.wait()
        return await super().chat(messages, tools, model)


def _queue_session(llm, tmp_path, *, max_size: int = 20, enabled: bool = True,
                   tools=None, session_id: str = "s-queue"):
    from web.followup_queue import FollowupQueue

    registry = ToolRegistry()
    for tool in tools or []:
        registry.register(tool)
    agent = AgentLoop(
        llm=llm,
        tool_registry=registry,
        hooks=HookManager(),
    )
    session = AgentSession(session_id, agent)
    session.init_messages()
    session.workspace_root = tmp_path
    session.followup_queue = FollowupQueue(max_size)
    session.followup_queue_enabled = enabled
    return session


def _recorder():
    events: list[dict] = []

    async def collect(event: dict):
        events.append(event)

    return events, collect


async def _wait_until(predicate, timeout: float = 2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    assert predicate()


def _trace_files(tmp_path):
    traces = tmp_path / ".asterwynd" / "traces"
    return sorted(traces.glob("*.json")) if traces.exists() else []


@pytest.mark.asyncio
async def test_queue_concurrent_run_session_fifo_and_no_extra_llm_calls(tmp_path):
    llm = _FirstCallGatedLLM([
        LLMResponse(content="A"),
        LLMResponse(content="B"),
        LLMResponse(content="C"),
    ])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path)
    ev1, c1 = _recorder()
    ev2, c2 = _recorder()
    ev3, c3 = _recorder()

    task = asyncio.create_task(manager.run_session(session, "first", ws_send=c1))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)

    await manager.run_session(session, "second", ws_send=c2)
    await manager.run_session(session, "third", ws_send=c3)
    assert len(session.followup_queue) == 2
    q2 = [e for e in ev2 if e["type"] == "message_queued"]
    q3 = [e for e in ev3 if e["type"] == "message_queued"]
    assert [e["data"]["position"] for e in q2] == [1]
    assert [e["data"]["position"] for e in q3] == [2]

    llm.gate.set()
    await asyncio.wait_for(task, timeout=5.0)

    assert llm.call_count == 3
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    assert users == ["first", "second", "third"]
    assert [e["type"] for e in ev1].count("done") == 3
    assert not [e for e in ev1 if e["type"] == "error"]
    assert [m.content for m in session.messages if m.role == "user"] == [
        "first", "second", "third",
    ]
    assert len(_trace_files(tmp_path)) == 3


@pytest.mark.asyncio
async def test_queue_full_targeted_error_and_queue_unchanged(tmp_path):
    llm = _FirstCallGatedLLM([LLMResponse(content="A"), LLMResponse(content="B")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=1)
    ev1, c1 = _recorder()
    ev2, c2 = _recorder()
    ev3, c3 = _recorder()

    task = asyncio.create_task(manager.run_session(session, "first", ws_send=c1))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)

    await manager.run_session(session, "second", ws_send=c2)
    await manager.run_session(session, "third", ws_send=c3)
    assert [e["type"] for e in ev2] == ["message_queued"]
    err = [e for e in ev3 if e["type"] == "error"]
    assert len(err) == 1 and err[0]["data"]["code"] == "queue_full"
    assert len(session.followup_queue) == 1

    llm.gate.set()
    await asyncio.wait_for(task, timeout=5.0)

    assert llm.call_count == 2
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    assert users == ["first", "second"]
    assert "third" not in [m.content for m in session.messages if m.role == "user"]


@pytest.mark.asyncio
async def test_disabled_queue_rejects_with_run_in_progress(tmp_path):
    llm = _FirstCallGatedLLM([LLMResponse(content="A")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, enabled=False)
    ev1, c1 = _recorder()
    ev2, c2 = _recorder()

    task = asyncio.create_task(manager.run_session(session, "first", ws_send=c1))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    await manager.run_session(session, "second", ws_send=c2)
    assert [e["type"] for e in ev2] == ["error"]
    assert ev2[0]["data"]["code"] == "run_in_progress"
    assert len(session.followup_queue) == 0

    llm.gate.set()
    await asyncio.wait_for(task, timeout=5.0)
    assert llm.call_count == 1


@pytest.mark.asyncio
async def test_residual_full_queue_new_call_drains_without_queue_full(tmp_path):
    from web.followup_queue import FollowupQueue, PendingUserMessage

    llm = ScriptedLLM([LLMResponse(content="r1"), LLMResponse(content="m3")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=1)
    session.followup_queue = FollowupQueue(1)
    assert session.followup_queue.enqueue(PendingUserMessage(content="r1"))
    events, collect = _recorder()

    await manager.run_session(session, "m3", ws_send=collect)

    assert not [e for e in events if e["type"] == "error"]
    assert llm.call_count == 2
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    assert users == ["r1", "m3"]
    assert len(session.followup_queue) == 0


@pytest.mark.asyncio
async def test_lockfree_call_is_not_acked_with_message_queued(tmp_path):
    from web.followup_queue import FollowupQueue, PendingUserMessage

    llm = ScriptedLLM([LLMResponse(content="r1"), LLMResponse(content="m2")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=3)
    session.followup_queue = FollowupQueue(3)
    session.followup_queue.enqueue(PendingUserMessage(content="r1"))
    events, collect = _recorder()

    await manager.run_session(session, "m2", ws_send=collect)
    assert not [e for e in events if e["type"] == "message_queued"]
    assert llm.call_count == 2


@pytest.mark.asyncio
async def test_busy_position_includes_waiting_current(tmp_path):
    from web.followup_queue import FollowupQueue, PendingUserMessage

    llm = _FirstCallGatedLLM([
        LLMResponse(content="r1"),
        LLMResponse(content="m3"),
        LLMResponse(content="m4"),
    ])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=5)
    session.followup_queue = FollowupQueue(5)
    session.followup_queue.enqueue(PendingUserMessage(content="r1"))
    ev1, c1 = _recorder()
    ev2, c2 = _recorder()

    task = asyncio.create_task(manager.run_session(session, "m3", ws_send=c1))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    await _wait_until(lambda: len(session.followup_queue) == 1)
    await manager.run_session(session, "m4", ws_send=c2)
    queued = [e for e in ev2 if e["type"] == "message_queued"]
    assert queued[0]["data"]["position"] == 2

    llm.gate.set()
    await asyncio.wait_for(task, timeout=5.0)
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    assert users == ["r1", "m3", "m4"]


@pytest.mark.asyncio
async def test_allow_queue_false_single_run_suspends_new_chat_and_keeps_residual(tmp_path):
    from web.followup_queue import FollowupQueue, PendingUserMessage

    llm = _FirstCallGatedLLM([LLMResponse(content="done")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=2)
    session.followup_queue = FollowupQueue(2)
    session.followup_queue.enqueue(PendingUserMessage(content="residual"))
    ev1, c1 = _recorder()
    ev2, c2 = _recorder()
    incoming: asyncio.Queue = asyncio.Queue()

    async def receive():
        return await incoming.get()

    task = asyncio.create_task(manager.run_session(
        session, "slash-run", ws_send=c1, ws_receive=receive, allow_queue=False,
    ))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)

    # Same-connection receiver rejects chat while suspended; ping still works.
    await incoming.put({"type": "chat", "content": "same-conn"})
    await _wait_until(lambda: any(e["type"] == "error" for e in ev1))
    same_err = next(e for e in ev1 if e["type"] == "error")
    assert same_err["data"]["code"] == "run_in_progress"
    assert not [e for e in ev1 if e["type"] == "message_queued"]
    await incoming.put({"type": "ping"})
    await _wait_until(lambda: any(e["type"] == "pong" for e in ev1))

    # Another connection's lock-occupied branch also rejects (no queueing).
    await manager.run_session(session, "other-conn", ws_send=c2)
    assert [e["type"] for e in ev2] == ["error"]
    assert ev2[0]["data"]["code"] == "run_in_progress"
    assert len(session.followup_queue) == 1

    llm.gate.set()
    await asyncio.wait_for(task, timeout=5.0)
    assert llm.call_count == 1
    assert len(session.followup_queue) == 1
    users = [m.content for m in session.messages if m.role == "user"]
    assert users == ["slash-run"]


@pytest.mark.asyncio
async def test_room_member_session_disables_followup_queue(tmp_path):
    from agent.config import AsterwyndConfig, WebConfig

    manager = SessionManager(
        config=AsterwyndConfig(web=WebConfig(followup_queue_max_size=7))
    )
    chat_session = manager._create_session(ScriptedLLM())
    room_session = manager._create_session(ScriptedLLM(), kind="room_member")
    assert chat_session.kind == "chat"
    assert chat_session.followup_queue_enabled is True
    assert chat_session.followup_queue.max_size == 7
    assert room_session.kind == "room_member"
    assert room_session.followup_queue_enabled is False


@pytest.mark.asyncio
async def test_reset_during_residual_clears_waiting_current_and_new_messages_do_not_overtake(tmp_path):
    from web.followup_queue import FollowupQueue, PendingUserMessage

    llm = _FirstCallGatedLLM([LLMResponse(content="r1"), LLMResponse(content="m4")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=4)
    session.followup_queue = FollowupQueue(4)
    session.followup_queue.enqueue(PendingUserMessage(content="r1"))
    session.followup_queue.enqueue(PendingUserMessage(content="r2"))
    ev, collect = _recorder()
    incoming: asyncio.Queue = asyncio.Queue()

    async def receive():
        return await incoming.get()

    task = asyncio.create_task(manager.run_session(
        session, "m3", ws_send=collect, ws_receive=receive,
    ))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    await _wait_until(lambda: len(session.followup_queue) == 2)

    await incoming.put({"type": "reset"})
    await _wait_until(lambda: len(session.followup_queue) == 0)
    await incoming.put({"type": "chat", "content": "m4"})
    await _wait_until(lambda: len(session.followup_queue) == 1)

    llm.gate.set()
    await asyncio.wait_for(task, timeout=5.0)
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    assert users == ["r1", "m4"]
    queued = [e for e in ev if e["type"] == "message_queued"]
    assert queued and queued[-1]["data"]["position"] == 1


@pytest.mark.asyncio
async def test_drain_cancel_preserves_queue_and_next_drain_fifo(tmp_path):
    from web.followup_queue import FollowupQueue

    llm = _FirstCallGatedLLM([LLMResponse(content="A"), LLMResponse(content="B")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=1)
    session.followup_queue = FollowupQueue(1)
    ev1, c1 = _recorder()
    ev2, c2 = _recorder()

    task = asyncio.create_task(manager.run_session(session, "m1", ws_send=c1))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    await manager.run_session(session, "m2", ws_send=c2)
    assert len(session.followup_queue) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(session.followup_queue) == 1

    ev3, c3 = _recorder()
    await manager.run_session(session, "m3", ws_send=c3)
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    # First call was cancelled before ScriptedLLM recorded it; m2/m3 run now.
    assert users == ["m2", "m3"]
    assert not [e for e in ev3 if e["type"] == "error"]


@pytest.mark.asyncio
async def test_receiver_ping_still_works_and_boundary_receipt_survives_cancel(tmp_path):
    import web.session as session_mod
    from web.session import ConnectionHandle, SessionEventChannel, _send_receipt

    delivered: list[dict] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_send(payload: dict):
        started.set()
        await release.wait()
        delivered.append(payload)

    channel = SessionEventChannel("s-receipt")
    handle = channel.attach(ConnectionHandle(slow_send, label="slow"))

    async def runner():
        await _send_receipt(channel, handle, {
            "type": "message_queued",
            "data": {"session_id": "s-receipt", "position": 1},
        })

    task = asyncio.create_task(runner())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done(), "must wait for shielded send before propagating cancellation"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert delivered and delivered[0]["type"] == "message_queued"


@pytest.mark.asyncio
async def test_normal_closeout_drains_boundary_items_after_receiver_stops(tmp_path):
    from web.followup_queue import PendingUserMessage
    from web.session import SessionEventChannel

    llm = ScriptedLLM([LLMResponse(content="initial"), LLMResponse(content="boundary")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path)
    channel = SessionEventChannel("s-closeout")

    async def receiver_that_enqueues_on_cancel():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            session.followup_queue.enqueue(PendingUserMessage(content="boundary"))
            raise

    receiver_task = asyncio.create_task(receiver_that_enqueues_on_cancel())
    await manager._drain_followups(
        session,
        PendingUserMessage(content="initial"),
        channel,
        None,
        receiver_task,
        progress=None,
    )
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    assert users == ["initial", "boundary"]
    assert len(session.followup_queue) == 0


@pytest.mark.asyncio
async def test_web_run_trace_includes_required_steps_and_completion_last(tmp_path):
    llm = ScriptedLLM([
        LLMResponse(
            content=None,
            tool_calls=[ToolCallDelta(id="c1", name="Echo", arguments="{}")],
            stop_reason="tool_calls",
        ),
        LLMResponse(content="done"),
    ])
    registry = ToolRegistry()
    registry.register(EchoTool())
    manager = SessionManager()
    agent = AgentLoop(
        llm=llm,
        tool_registry=registry,
        hooks=HookManager(),
    )
    session = AgentSession("s-trace", agent)
    session.init_messages()
    session.workspace_root = tmp_path
    events, collect = _recorder()

    await manager.run_session(session, "run echo", ws_send=collect)

    assert events[-1]["type"] == "done"
    files = _trace_files(tmp_path)
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert files[0].name == f"{data['run_id']}.json"
    assert data["session_id"] == "s-trace"
    assert data["schema_version"] == "1.1"
    types = [step["type"] for step in data["steps"]]
    assert types[0] == "run_started"
    assert types[1] == "user_message"
    assert types[-1] == "completion"
    for required in ("llm_iteration", "tool_call", "tool_result"):
        assert required in types
    assert data["steps"][-1]["data"]["status"] == "completed"


@pytest.mark.asyncio
async def test_error_run_trace_has_completion_error(tmp_path):
    llm = ScriptedLLM([RuntimeError("boom")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path)
    events, collect = _recorder()
    await manager.run_session(session, "fail", ws_send=collect)
    assert any(e["type"] == "error" for e in events)
    files = _trace_files(tmp_path)
    assert len(files) == 1
    steps = json.loads(files[0].read_text(encoding="utf-8"))["steps"]
    assert steps[-1]["type"] == "completion"
    assert steps[-1]["data"]["status"] == "error"
    assert "RuntimeError: boom" in steps[-1]["data"]["content"]


@pytest.mark.asyncio
async def test_cancelled_run_trace_completion_last_before_pairing_repair_check(tmp_path):
    class SlowTool(Tool):
        name = "SlowTool"
        description = "blocks until cancelled"
        parameters = {}

        def __init__(self):
            self.started = asyncio.Event()

        async def execute(self, **kwargs) -> str:
            self.started.set()
            await asyncio.Event().wait()
            return "never"

    tool = SlowTool()
    tool_parameters(
        name="SlowTool",
        description="blocks",
        parameters={"type": "object", "properties": {}, "required": []},
    )(SlowTool)
    llm = ScriptedLLM([LLMResponse(
        content=None,
        tool_calls=[ToolCallDelta(id="c1", name="SlowTool", arguments="{}")],
        stop_reason="tool_calls",
    )])
    registry = ToolRegistry()
    registry.register(tool)
    manager = SessionManager()
    agent = AgentLoop(
        llm=llm,
        tool_registry=registry,
        hooks=HookManager(),
    )
    session = AgentSession("s-cancel", agent)
    session.init_messages()
    session.workspace_root = tmp_path
    events, collect = _recorder()

    task = asyncio.create_task(manager.run_session(session, "cancel me", ws_send=collect))
    await asyncio.wait_for(tool.started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    files = _trace_files(tmp_path)
    assert len(files) == 1
    steps = json.loads(files[0].read_text(encoding="utf-8"))["steps"]
    assert steps[-1]["type"] == "completion"
    assert steps[-1]["data"]["status"] == "cancelled"
    repair_indexes = [
        i for i, s in enumerate(steps) if s["type"] == "tool_pairing_repaired"
    ]
    assert repair_indexes, [s["type"] for s in steps]
    assert max(repair_indexes) < len(steps) - 1


@pytest.mark.asyncio
async def test_trace_write_failure_does_not_affect_run(tmp_path, monkeypatch):
    import web.session_trace as st

    def boom(target, text):
        raise OSError("disk full")

    monkeypatch.setattr(st, "_atomic_write_text", boom)
    llm = ScriptedLLM([LLMResponse(content="ok")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path)
    events, collect = _recorder()
    await manager.run_session(session, "hi", ws_send=collect)
    assert any(e["type"] == "done" for e in events)
    assert not any(e["type"] == "error" for e in events)
    assert session.last_turn is not None and session.last_turn.text == "ok"
    assert _trace_files(tmp_path) == []

    # Subsequent run still works.
    llm.responses.append(LLMResponse(content="ok2"))
    events2, collect2 = _recorder()
    await manager.run_session(session, "hi2", ws_send=collect2)
    assert any(e["type"] == "done" for e in events2)


@pytest.mark.asyncio
async def test_resume_run_trace_has_header_without_live_run_started(tmp_path):
    from agent.run_config import AgentMode
    from agent.session import CURRENT_SCHEMA_VERSION, SessionSnapshot

    snapshot = SessionSnapshot(
        schema_version=CURRENT_SCHEMA_VERSION,
        session_id="s-resume-trace",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        messages=[Message(role="user", content="old")],
        mode=AgentMode.BUILD,
        todos=[],
        active_skills=[],
        run_id="run-old",
        iteration=0,
        user_system_prompt="",
        runtime_fingerprint={},
    )
    llm = ScriptedLLM([LLMResponse(content="resumed")])
    manager = SessionManager()
    session = manager._create_session(
        llm,
        tools=[],
        resume_snapshot=snapshot,
        workspace_root=tmp_path,
    )
    events, collect = _recorder()
    await manager.run_session(session, "next", ws_send=collect)
    assert "run_started" not in [e["type"] for e in events]
    files = _trace_files(tmp_path)
    assert len(files) == 1
    steps = json.loads(files[0].read_text(encoding="utf-8"))["steps"]
    types = [s["type"] for s in steps]
    assert types[0] == "run_started"
    assert types[1] == "user_message"
    assert types.count("run_started") == 1
    assert types.count("user_message") == 1
    assert types[-1] == "completion"


@pytest.mark.asyncio
async def test_bad_image_in_queue_error_trace_and_continues_to_next_item(tmp_path):
    from web.followup_queue import FollowupQueue

    llm = _FirstCallGatedLLM([LLMResponse(content="first"), LLMResponse(content="good")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=3)
    session.followup_queue = FollowupQueue(3)
    ev1, c1 = _recorder()
    ev2, c2 = _recorder()
    ev3, c3 = _recorder()

    task = asyncio.create_task(manager.run_session(session, "first", ws_send=c1))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    await manager.run_session(
        session, "bad", ws_send=c2, images=[{"upload_id": "../bad"}]
    )
    await manager.run_session(session, "good", ws_send=c3)
    llm.gate.set()
    await asyncio.wait_for(task, timeout=5.0)

    assert llm.call_count == 2
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    assert users == ["first", "good"]
    error_events = [e for e in ev1 if e["type"] == "error"]
    assert error_events and "ValueError" in error_events[0]["data"]["message"]
    files = _trace_files(tmp_path)
    assert len(files) == 3
    statuses = []
    for f in files:
        steps = json.loads(f.read_text(encoding="utf-8"))["steps"]
        statuses.append((steps[1]["data"]["content"], steps[-1]["data"]["status"]))
    assert ("bad", "error") in statuses
    assert ("first", "completed") in statuses
    assert ("good", "completed") in statuses


# ---------------------------------------------------------------------------
# review round 1 follow-ups (B1/B2/B3 regressions)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_receiver_outer_cancel_propagates_and_no_boundary_run(tmp_path):
    """B1: cancel during normal closeout's receiver stop must propagate; no boundary run."""
    from web.followup_queue import PendingUserMessage
    from web.session import SessionEventChannel

    llm = ScriptedLLM([LLMResponse(content="initial"), LLMResponse(content="boundary")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path)
    channel = SessionEventChannel("s-b1")
    receiver_entered_cleanup = asyncio.Event()

    async def slow_receiver():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            session.followup_queue.enqueue(PendingUserMessage(content="boundary"))
            receiver_entered_cleanup.set()
            await asyncio.sleep(0.05)
            raise

    receiver_task = asyncio.create_task(slow_receiver())
    drain_task = asyncio.create_task(manager._drain_followups(
        session,
        PendingUserMessage(content="initial"),
        channel,
        None,
        receiver_task,
        progress=None,
    ))
    await asyncio.wait_for(receiver_entered_cleanup.wait(), timeout=2.0)
    drain_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await drain_task
    assert llm.call_count == 1, "boundary item must not run after outer cancellation"
    users = [m.content for call in llm.calls for m in call.messages if m.role == "user"]
    assert "boundary" not in users
    assert len(session.followup_queue) == 1
    assert session.followup_queue.popleft().content == "boundary"


@pytest.mark.asyncio
async def test_resume_snapshot_preserved_after_image_setup_error(tmp_path):
    """B2: bad image setup failure must not clear resume_snapshot before AgentLoop consumes it."""
    from agent.message import Message
    from agent.run_config import AgentMode
    from agent.session import CURRENT_SCHEMA_VERSION, SessionSnapshot

    snapshot = SessionSnapshot(
        schema_version=CURRENT_SCHEMA_VERSION,
        session_id="s-resume-b2",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        messages=[Message(role="user", content="old-history")],
        mode=AgentMode.BUILD,
        todos=[],
        active_skills=[],
        run_id="run-old",
        iteration=0,
        user_system_prompt="",
        runtime_fingerprint={},
    )
    llm = ScriptedLLM([LLMResponse(content="next-ok")])
    manager = SessionManager()
    session = manager._create_session(
        llm,
        tools=[],
        resume_snapshot=snapshot,
        workspace_root=tmp_path,
    )
    ev1, c1 = _recorder()
    await manager.run_session(
        session, "bad", ws_send=c1, images=[{"upload_id": "../bad"}]
    )
    assert any(e["type"] == "error" for e in ev1)
    assert session.resume_snapshot is not None

    ev2, c2 = _recorder()
    await manager.run_session(session, "next-message", ws_send=c2)
    assert any(e["type"] == "done" for e in ev2)
    assert llm.call_count == 1
    contents = [m.content for m in llm.calls[0].messages if m.role == "user"]
    joined = "\n".join(str(c) for c in contents)
    assert "old-history" in joined, f"resume history lost: {joined!r}"
    # Snapshot consumed once AgentLoop actually ran.
    assert session.resume_snapshot is None


@pytest.mark.asyncio
async def test_hard_bound_multiple_cancel_never_grows_and_next_drain_runs(tmp_path):
    """B3/ADV-13: repeated cancels keep queue <= max_size+1 and preserve items."""
    from web.followup_queue import FollowupQueue

    llm = _FirstCallGatedLLM([LLMResponse(content="A"), LLMResponse(content="B")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=1)
    session.followup_queue = FollowupQueue(1)

    task = asyncio.create_task(manager.run_session(session, "m1", ws_send=_recorder()[1]))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    await manager.run_session(session, "m2", ws_send=_recorder()[1])
    assert len(session.followup_queue) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(session.followup_queue) == 1
    assert len(session.followup_queue) <= session.followup_queue.max_size + 1

    # A new call while residual exists runs residual then current, within bound.
    ev, collect = _recorder()
    await manager.run_session(session, "m3", ws_send=collect)
    assert len(session.followup_queue) == 0
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    assert users == ["m2", "m3"]


@pytest.mark.asyncio
async def test_current_admitted_before_residual_run_cancel_preserves_current(tmp_path):
    """popleft->run has no await; cancel during residual run keeps current in queue."""
    from web.followup_queue import FollowupQueue, PendingUserMessage

    llm = _FirstCallGatedLLM([LLMResponse(content="r1"), LLMResponse(content="m2")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=2)
    session.followup_queue = FollowupQueue(2)
    session.followup_queue.enqueue(PendingUserMessage(content="r1"))

    task = asyncio.create_task(manager.run_session(session, "m2", ws_send=_recorder()[1]))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    # r1 was popped+running; current m2 was admitted before the await.
    assert len(session.followup_queue) == 1
    assert session.followup_queue.popleft().content == "m2"
    session.followup_queue.enqueue(PendingUserMessage(content="m2"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(session.followup_queue) == 1

    await manager.run_session(session, "m3", ws_send=_recorder()[1])
    users = [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]
    assert users == ["m2", "m3"]


@pytest.mark.asyncio
async def test_remove_and_unload_session_clear_followup_queue(tmp_path):
    from web.followup_queue import PendingUserMessage

    manager = SessionManager(workspace_root=tmp_path)
    session = manager._create_session(ScriptedLLM())
    session.followup_queue.enqueue(PendingUserMessage(content="a"))
    assert manager.unload_session(session.session_id) is True
    assert len(session.followup_queue) == 0

    session2 = manager._create_session(ScriptedLLM())
    session2.followup_queue.enqueue(PendingUserMessage(content="b"))
    manager.remove_session(session2.session_id)
    assert len(session2.followup_queue) == 0


@pytest.mark.asyncio
async def test_cancel_frame_keeps_queue_while_reset_clears(tmp_path):
    from web.followup_queue import PendingUserMessage
    from web.session import SessionEventChannel

    manager = SessionManager()
    session = _queue_session(ScriptedLLM(), tmp_path)
    session.followup_queue.enqueue(PendingUserMessage(content="keep"))
    incoming: asyncio.Queue = asyncio.Queue()

    async def receive():
        return await incoming.get()

    receiver = asyncio.create_task(manager._receive_interactions(
        session, receive, SessionEventChannel("s"), None
    ))
    await incoming.put({"type": "cancel"})
    await asyncio.sleep(0.02)
    assert len(session.followup_queue) == 1
    await incoming.put({"type": "reset"})
    await _wait_until(lambda: len(session.followup_queue) == 0)
    receiver.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receiver


@pytest.mark.asyncio
async def test_allow_queue_false_receiver_routes_question_answer(tmp_path):
    from agent.question import Question

    llm = _FirstCallGatedLLM([LLMResponse(content="done")])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path)
    incoming: asyncio.Queue = asyncio.Queue()

    async def receive():
        return await incoming.get()

    q = Question(question_id="q1", title="Q", body="B?", options=["a", "b"])
    answer_task = asyncio.create_task(session.question_handler.ask_question(q))
    run_task = asyncio.create_task(manager.run_session(
        session, "slash-run", ws_receive=receive, allow_queue=False,
    ))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    await incoming.put({
        "type": "user_answer",
        "question_id": "q1",
        "answer": "a",
    })
    answer = await asyncio.wait_for(answer_task, timeout=2.0)
    assert answer.answer == "a"
    llm.gate.set()
    await asyncio.wait_for(run_task, timeout=5.0)


@pytest.mark.asyncio
async def test_no_done_fake_agent_does_not_fabricate_done_and_finalizes_once(tmp_path):
    from agent.anthropic_llm import _reasoning_disabled

    class _NoDoneAgent:
        class _RS:
            current_mode = type("M", (), {"value": "build"})()

        runtime_state = _RS()
        hooks = HookManager()

        async def run(self, messages, on_event=None, session_id=None,
                      resume_snapshot=None, trace_recorder=None, run_id=None):
            _reasoning_disabled.set(True)

    manager = SessionManager()
    session = AgentSession("s-nodone", _NoDoneAgent())
    session.init_messages()
    session.workspace_root = tmp_path
    events, collect = _recorder()
    await manager.run_session(session, "hi", ws_send=collect)
    types = [e["type"] for e in events]
    assert "done" not in types
    assert types.count("reasoning_disabled") == 1
    files = _trace_files(tmp_path)
    assert len(files) == 1
    steps = json.loads(files[0].read_text(encoding="utf-8"))["steps"]
    assert [s["type"] for s in steps].count("completion") == 1
    assert steps[-1]["data"]["status"] == "completed"


@pytest.mark.asyncio
async def test_early_cancel_still_writes_cancelled_trace(tmp_path):
    """Cancellation before any LLM iteration still yields a cancelled trace."""
    class _CancelImmediatelyAgent:
        class _RS:
            current_mode = type("M", (), {"value": "build"})()

        runtime_state = _RS()
        hooks = HookManager()

        def __init__(self):
            self.started = asyncio.Event()

        async def run(self, messages, on_event=None, session_id=None,
                      resume_snapshot=None, trace_recorder=None, run_id=None):
            self.started.set()
            await asyncio.Event().wait()

    manager = SessionManager()
    agent = _CancelImmediatelyAgent()
    session = AgentSession("s-early", agent)
    session.init_messages()
    session.workspace_root = tmp_path
    task = asyncio.create_task(manager.run_session(session, "early", ws_send=_recorder()[1]))
    await asyncio.wait_for(agent.started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    files = _trace_files(tmp_path)
    assert len(files) == 1
    steps = json.loads(files[0].read_text(encoding="utf-8"))["steps"]
    assert steps[0]["type"] == "run_started"
    assert steps[1]["type"] == "user_message"
    assert steps[-1]["type"] == "completion"
    assert steps[-1]["data"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_receiver_created_once_for_all_drained_runs(tmp_path, monkeypatch):
    llm = _FirstCallGatedLLM([
        LLMResponse(content="one"),
        LLMResponse(content="two"),
        LLMResponse(content="three"),
    ])
    manager = SessionManager()
    session = _queue_session(llm, tmp_path, max_size=5)
    calls = {"n": 0}
    original = manager._receive_interactions

    async def counting_receiver(*args, **kwargs):
        calls["n"] += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(manager, "_receive_interactions", counting_receiver)
    incoming: asyncio.Queue = asyncio.Queue()

    async def receive():
        return await incoming.get()

    task = asyncio.create_task(manager.run_session(
        session, "one", ws_receive=receive, ws_send=_recorder()[1],
    ))
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)
    await manager.run_session(session, "two", ws_send=_recorder()[1])
    await manager.run_session(session, "three", ws_send=_recorder()[1])
    llm.gate.set()
    await asyncio.wait_for(task, timeout=5.0)
    assert calls["n"] == 1
    assert llm.call_count == 3
