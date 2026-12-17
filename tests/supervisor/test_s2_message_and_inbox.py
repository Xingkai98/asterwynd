"""S2 irreversible point #1: Message.source, iteration-top inbox drain, worker inbox."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent.config import AsterwyndConfig
from agent.llm import LLMResponse, ToolCallDelta, Usage
from agent.loop import AgentLoop
from agent.message import (
    MESSAGE_SOURCE_INBOX,
    MESSAGE_SOURCE_TRIGGER,
    MESSAGE_SOURCE_USER,
    MESSAGE_SOURCE_WATCHDOG,
    Message,
)
from agent.run_config import AgentMode, AgentRunConfig
from agent.session import CURRENT_SCHEMA_VERSION, SessionSnapshot, SessionStore
from agent.subagent.manager import SubAgentManager
from agent.tools.base import Tool, tool_parameters
from agent.tools.registry import ToolRegistry
from tests.support.llm_harness import ScriptedLLM


def test_message_source_default_and_roundtrip():
    default = Message(role="user", content="hi")
    assert default.source == MESSAGE_SOURCE_USER
    assert "source" not in default.to_dict()
    assert Message.from_dict(default.to_dict()).source == MESSAGE_SOURCE_USER

    for source in (
        MESSAGE_SOURCE_INBOX,
        MESSAGE_SOURCE_TRIGGER,
        MESSAGE_SOURCE_WATCHDOG,
    ):
        msg = Message(role="user", content="injected", source=source)
        data = msg.to_dict()
        assert data["source"] == source
        assert Message.from_dict(data).source == source

    legacy = {"role": "user", "content": "old"}
    assert Message.from_dict(legacy).source == MESSAGE_SOURCE_USER


def test_session_store_roundtrip_preserves_message_source(tmp_path):
    store = SessionStore(str(tmp_path / "sessions"))
    snapshot = SessionSnapshot(
        schema_version=CURRENT_SCHEMA_VERSION,
        session_id="s-source",
        created_at="2026-12-16T00:00:00+00:00",
        updated_at="2026-12-16T00:00:00+00:00",
        messages=[
            Message(role="user", content="real user", source="user"),
            Message(role="user", content="inbox follow-up", source="inbox"),
            Message(role="user", content="cron trigger", source="trigger"),
            Message(role="user", content="watchdog nudge", source="watchdog"),
        ],
        mode=AgentMode.BUILD,
        todos=[],
        active_skills=[],
        run_id="r1",
        iteration=1,
    )
    assert store.save(snapshot) is True
    loaded = store.load("s-source")
    assert loaded is not None
    assert [m.source for m in loaded.messages] == [
        "user",
        "inbox",
        "trigger",
        "watchdog",
    ]


class _RecordingLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[list[Message]] = []

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.calls.append(list(messages))
        return self.responses.pop(0)


@tool_parameters(
    name="Echo",
    description="echo",
    parameters={"type": "object", "properties": {}, "required": []},
)
class _EchoTool(Tool):
    async def execute(self, **kwargs) -> str:
        return "echo!"


@pytest.mark.asyncio
async def test_inbox_injection_only_at_iteration_top_and_preserves_tool_pairing():
    llm = _RecordingLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[ToolCallDelta(id="c1", name="Echo", arguments="{}")],
                stop_reason="tool_calls",
            ),
            LLMResponse(content="done", stop_reason="end_turn"),
        ]
    )
    registry = ToolRegistry()
    registry.register(_EchoTool())
    queued = [
        {"content": "inbox steering message", "source": MESSAGE_SOURCE_INBOX}
    ]
    drain_calls = []

    def drain():
        drain_calls.append(len(queued))
        if not llm.calls:
            return []
        return [queued.pop(0)] if queued else []

    loop = AgentLoop(
        llm=llm,
        tool_registry=registry,
        run_config=AgentRunConfig(mode=AgentMode.BUILD),
        inbox_drainer=drain,
    )
    messages = [Message(role="user", content="start")]
    result = await loop.run(messages, session_id="s-inbox", run_id="r-inbox")
    assert result.content == "done"
    assert len(drain_calls) == 2

    first_call = llm.calls[0]
    second_call = llm.calls[1]
    assert not any(
        m.role == "user" and m.content == "inbox steering message" for m in first_call
    )
    roles = [m.role for m in second_call if m.role != "system"]
    assert roles == ["user", "assistant", "tool", "user"]
    assistant = next(m for m in second_call if m.role == "assistant")
    tool = next(m for m in second_call if m.role == "tool")
    assert assistant.tool_calls[0].id == tool.tool_call_id == "c1"
    injected = [m for m in second_call if m.role == "user" and m.source == "inbox"]
    assert len(injected) == 1
    assert injected[0].content == "inbox steering message"
    # The message list also carries the provenance after the run.
    assert any(
        m.role == "user" and m.source == "inbox" and m.content == "inbox steering message"
        for m in messages
    )


class _PausableScriptedLLM(ScriptedLLM):
    def __init__(self, responses):
        super().__init__(responses, model="pausable")
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        if self._first:
            self._first = False
            self.started.set()
            await self.gate.wait()
        return await super().chat(messages, tools, model)


@pytest.mark.asyncio
async def test_worker_busy_end_turn_inbox_is_promoted_to_followup_run():
    """Regression (S2 review HIGH): end_turn leaves no next iteration to drain.

    The queued message must still be handled deterministically after the active
    run terminates (not stranded in inbox with a completed Thread).
    """
    llm = _PausableScriptedLLM(
        [
            LLMResponse(content="first done", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(content="followup done", stop_reason="end_turn", usage=Usage(4, 2)),
        ]
    )
    manager = SubAgentManager(
        llm=llm,
        config=AsterwyndConfig(),
        parent_mode=AgentMode.BUILD,
        worker_inbox_enabled=True,
    )
    created = manager.create_subagent(name="worker")
    subagent_id = created["subagent_id"]
    first = await manager.run_subagent(subagent_id=subagent_id, task="first task", wait=False)
    assert first["status"] == "running"
    await asyncio.wait_for(llm.started.wait(), timeout=2)

    busy = await manager.run_subagent(
        subagent_id=subagent_id,
        task="follow-up while busy",
        wait=False,
        source="inbox",
        thread_id="t-1",
    )
    assert busy["status"] == "inbox_queued"
    assert busy["queued"] is True
    assert manager.inbox_size(subagent_id) == 1

    llm.gate.set()
    done = await manager.get_subagent_run(
        subagent_id=subagent_id,
        run_id=first["run_id"],
        wait=True,
        timeout_s=5,
    )
    assert done["status"] == "completed"
    session = manager._sessions[subagent_id]
    assert len(session.runs) == 2
    assert llm.call_count == 2
    followup = await manager.get_subagent_run(
        subagent_id=subagent_id,
        run_id=session.runs[-1].run_id,
        wait=True,
        timeout_s=5,
    )
    assert followup["status"] == "completed"
    assert followup["summary"] == "followup done"
    assert manager.inbox_size(subagent_id) == 0
    second_call = llm.calls[1].messages
    injected = [m for m in second_call if m.role == "user" and m.source == "inbox"]
    assert [m.content for m in injected] == ["follow-up while busy"]
    assert session.runs[0].depth == session.runs[1].depth == 1
    history = manager.drained_inbox_history()
    assert history and history[0]["source"] == "inbox"
    assert history[0]["thread_id"] == "t-1"


@pytest.mark.asyncio
async def test_worker_inbox_full_returns_queue_full_without_raising():
    llm = _PausableScriptedLLM([LLMResponse(content="done", stop_reason="end_turn")])
    manager = SubAgentManager(
        llm=llm,
        config=AsterwyndConfig(),
        parent_mode=AgentMode.BUILD,
        worker_inbox_enabled=True,
        worker_inbox_max_size=1,
    )
    subagent_id = manager.create_subagent(name="worker")["subagent_id"]
    await manager.run_subagent(subagent_id=subagent_id, task="first", wait=False)
    await asyncio.wait_for(llm.started.wait(), timeout=2)
    second = await manager.run_subagent(subagent_id=subagent_id, task="second", wait=False)
    assert second["status"] == "inbox_queued"
    third = await manager.run_subagent(subagent_id=subagent_id, task="third", wait=False)
    assert third["status"] == "queue_full"
    assert "worker inbox is full" in third["reason"]
    llm.gate.set()
    await manager.get_subagent_run(
        subagent_id=subagent_id, run_id=second["run_id"], wait=True, timeout_s=5
    )
    # ... and let the promoted follow-up run for the queued "second" finish.
    session = manager._sessions[subagent_id]
    if len(session.runs) > 1:
        await manager.get_subagent_run(
            subagent_id=subagent_id,
            run_id=session.runs[-1].run_id,
            wait=True,
            timeout_s=5,
        )
    assert manager.inbox_size(subagent_id) == 0


@pytest.mark.asyncio
async def test_busy_worker_still_raises_when_inbox_disabled():
    class SlowLLM:
        async def chat(self, messages, tools=None, model="gpt-4"):
            await asyncio.sleep(0.1)
            return LLMResponse(content="slow", stop_reason="end_turn")

    manager = SubAgentManager(
        llm=SlowLLM(),
        config=AsterwyndConfig(),
        parent_mode=AgentMode.BUILD,
        worker_inbox_enabled=False,
    )
    subagent_id = manager.create_subagent(name="worker")["subagent_id"]
    await manager.run_subagent(subagent_id=subagent_id, task="first", wait=False)
    with pytest.raises(RuntimeError, match="already has an active run"):
        await manager.run_subagent(subagent_id=subagent_id, task="second", wait=False)


@pytest.mark.asyncio
async def test_agent_loop_resume_preserves_snapshot_message_source():
    from agent.hooks.manager import HookManager

    snapshot = SessionSnapshot(
        schema_version=CURRENT_SCHEMA_VERSION,
        session_id="s-resume",
        created_at="2026-12-16T00:00:00+00:00",
        updated_at="2026-12-16T00:00:00+00:00",
        messages=[
            Message(role="user", content="injected before crash", source="inbox"),
            Message(role="assistant", content="ack"),
        ],
        mode=AgentMode.BUILD,
        todos=[],
        active_skills=[],
        run_id="r-old",
        iteration=1,
    )
    llm = _RecordingLLM([LLMResponse(content="resumed", stop_reason="end_turn")])
    loop = AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        run_config=AgentRunConfig(mode=AgentMode.BUILD),
    )
    messages: list[Message] = []
    result = await loop.run(
        messages,
        session_id="s-resume",
        run_id="r-new",
        resume_snapshot=snapshot,
    )
    assert result.content == "resumed"
    restored = [
        m for m in llm.calls[0] if m.role == "user" and m.content == "injected before crash"
    ]
    assert len(restored) == 1
    assert restored[0].source == "inbox"
    assert any(
        m.role == "user" and m.content == "injected before crash" and m.source == "inbox"
        for m in messages
    )
