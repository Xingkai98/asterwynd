# tests/agent/test_serving_epoch.py
"""Serving session prefix epoch: root-only bump, write-ahead, resume.

Change ``agentic-serving-cache`` (B). A owns the ``RequestMetadata`` wire
contract; B only fills the serving session id and epoch and persists the
root/session-owner epoch.
"""
import time

import pytest

from agent.llm import LLMResponse, ToolCallDelta
from agent.loop import AgentLoop
from agent.memory.manager import MemoryManager
from agent.message import Message, TextBlock
from agent.request_trace import (
    ServingSessionState,
    current_request_metadata,
    current_serving_session_state,
    reset_serving_session_state,
    set_serving_session_state,
)
from agent.run_config import AgentMode
from agent.session import CURRENT_SCHEMA_VERSION, SessionSnapshot, SessionStore
from agent.tools.base import Tool
from agent.tools.registry import ToolRegistry


class EchoTool(Tool):
    name = "Echo"
    description = "Echo back"
    parameters = {}

    async def execute(self, **kwargs) -> str:
        return "echo!"


class _CapturingLLM:
    provider_name = "fake"
    emit_metadata_headers = True
    model = "fake-model"

    def __init__(self):
        self.metadata = []

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.metadata.append(current_request_metadata())
        return LLMResponse(content="ok", stop_reason="end_turn")


class _CompactionLLM(_CapturingLLM):
    """First response issues a tool call so compaction's loop site is reached."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.metadata.append(current_request_metadata())
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                content="Using a tool.",
                tool_calls=[ToolCallDelta(id="c1", name="Echo", arguments="{}")],
                stop_reason="tool_calls",
            )
        return LLMResponse(content="done", stop_reason="end_turn")


def _messages(text: str = "A") -> list[Message]:
    return [
        Message(role="system", content=[TextBlock(text=text, cache=True)]),
        Message(role="user", content="hi"),
    ]


def _snapshot(store: SessionStore, session_id: str, epoch: int | None) -> SessionSnapshot:
    snapshot = SessionSnapshot(
        schema_version=CURRENT_SCHEMA_VERSION,
        session_id=session_id,
        created_at="2026-12-03T00:00:00+00:00",
        updated_at="2026-12-03T00:00:01+00:00",
        messages=[Message(role="user", content="old")],
        mode=AgentMode.BUILD,
        todos=[],
        active_skills=[],
        run_id="run-old",
        iteration=1,
        runtime_fingerprint={},
    )
    if epoch is not None:
        snapshot.serving_prefix_epoch = epoch
    assert store.save(snapshot) is True
    loaded = store.load(session_id)
    assert loaded is not None
    return loaded


def _loop(llm, *, store=None, artifact_scope_is_run=False, memory=None) -> AgentLoop:
    return AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        session_store=store,
        artifact_scope_is_run=artifact_scope_is_run,
        memory=memory,
    )


@pytest.mark.asyncio
async def test_root_run_installs_state_sends_epoch_and_resets():
    llm = _CapturingLLM()
    loop = _loop(llm)

    await loop.run(_messages(), session_id="sess-1")

    metadata = llm.metadata[0]
    assert metadata.session_id == "sess-1"
    assert metadata.prefix_epoch == 0  # fresh session; explicit 0 is emitted
    assert current_serving_session_state() is None  # reset after the run


@pytest.mark.asyncio
async def test_root_compaction_bumps_epoch_and_writes_ahead_sidecar(tmp_path):
    store = SessionStore(str(tmp_path / "sessions"))
    llm = _CompactionLLM()
    loop = _loop(
        llm,
        store=store,
        memory=MemoryManager(max_tokens=1, recent_window=2, compaction_gap=0),
    )
    loop.tool_registry.register(EchoTool())

    await loop.run([Message(role="user", content="x" * 200)], session_id="sess-1")

    assert [metadata.prefix_epoch for metadata in llm.metadata] == [0, 1]
    # Write-ahead sidecar is durable before the request that used epoch 1.
    assert store.load_serving_epoch("sess-1") == 1
    saved = store.load("sess-1")
    assert saved is not None and saved.serving_prefix_epoch == 1


@pytest.mark.asyncio
async def test_tool_turn_without_compaction_does_not_bump_epoch():
    llm = _CompactionLLM()
    loop = _loop(llm)
    loop.tool_registry.register(EchoTool())

    await loop.run([Message(role="user", content="hello")], session_id="sess-tool")

    # Tool results append user messages; the stable prefix group is unchanged.
    assert [metadata.prefix_epoch for metadata in llm.metadata] == [0, 0]


def test_root_group_change_bumps_epoch_only_after_the_first_request(tmp_path):
    store = SessionStore(str(tmp_path / "sessions"))
    loop = _loop(_CapturingLLM(), store=store)
    loop._serving_run_session_id = "sess-1"
    state = ServingSessionState(session_id="sess-1", owner_session_id="sess-1", epoch=3)
    token = set_serving_session_state(state)
    try:
        first, _ = loop._begin_serving_request(_messages("A"), None, False)
        repeat, _ = loop._begin_serving_request(_messages("A"), None, False)
        changed, _ = loop._begin_serving_request(_messages("B"), None, False)
    finally:
        reset_serving_session_state(token)

    assert first.prefix_epoch == 3  # first request never bumps
    assert repeat.prefix_epoch == 3  # stable prefix: no bump
    assert changed.prefix_epoch == 4
    assert changed.prefix_group != first.prefix_group
    assert state.epoch == 4
    assert store.load_serving_epoch("sess-1") == 4


def test_subagent_never_bumps_epoch_or_writes_sidecar(tmp_path):
    store = SessionStore(str(tmp_path / "sessions"))
    child = _loop(_CapturingLLM(), store=store, artifact_scope_is_run=True)
    child._serving_run_session_id = "sub-1"
    state = ServingSessionState(session_id="sess-1", owner_session_id="sess-1", epoch=4)
    token = set_serving_session_state(state)
    try:
        child._note_serving_compaction()  # subagent compaction must not bump
        first, _ = child._begin_serving_request(_messages("A"), None, False)
        changed, _ = child._begin_serving_request(_messages("B"), None, False)
    finally:
        reset_serving_session_state(token)

    assert first.session_id == "sess-1"  # inherits the parent serving session
    assert [first.prefix_epoch, changed.prefix_epoch] == [4, 4]
    assert first.prefix_group != changed.prefix_group  # new group, same epoch
    assert state.epoch == 4
    assert store.load_serving_epoch("sess-1") is None


def test_siblings_alternating_groups_do_not_grow_epoch():
    first_loop = _loop(_CapturingLLM(), artifact_scope_is_run=True)
    second_loop = _loop(_CapturingLLM(), artifact_scope_is_run=True)
    first_loop._serving_run_session_id = "sub-a"
    second_loop._serving_run_session_id = "sub-b"
    state = ServingSessionState(session_id="sess-1", owner_session_id="sess-1", epoch=4)
    token = set_serving_session_state(state)
    try:
        for _ in range(5):
            first, _ = first_loop._begin_serving_request(_messages("A"), None, False)
            second, _ = second_loop._begin_serving_request(_messages("B"), None, False)
            assert first.prefix_epoch == 4
            assert second.prefix_epoch == 4
    finally:
        reset_serving_session_state(token)
    assert state.epoch == 4


@pytest.mark.asyncio
async def test_resume_takes_max_of_snapshot_sidecar_and_wall_clock(tmp_path):
    store = SessionStore(str(tmp_path / "sessions"))
    snapshot = _snapshot(store, "sess-1", epoch=3)
    store.save_serving_epoch("sess-1", 4)
    llm = _CapturingLLM()
    loop = _loop(llm, store=store)

    before_ms = int(time.time() * 1000)
    await loop.run(
        [Message(role="user", content="resume")],
        session_id="sess-1",
        run_id="run-new",
        resume_snapshot=snapshot,
    )

    epoch = llm.metadata[0].prefix_epoch
    assert epoch >= 4  # engine may already have observed 4
    assert epoch >= before_ms  # wall-clock high water, never regressing
    saved = store.load("sess-1")
    assert saved is not None and saved.serving_prefix_epoch == epoch


@pytest.mark.asyncio
async def test_old_snapshot_without_epoch_field_uses_wall_clock_high_water(tmp_path):
    store = SessionStore(str(tmp_path / "sessions"))
    # Simulate a pre-change snapshot on disk: no serving_prefix_epoch key.
    snapshot = _snapshot(store, "sess-2", epoch=None)
    assert snapshot.serving_prefix_epoch == 0
    llm = _CapturingLLM()
    loop = _loop(llm, store=store)

    before_ms = int(time.time() * 1000)
    await loop.run(
        [Message(role="user", content="resume")],
        session_id="sess-2",
        run_id="run-new",
        resume_snapshot=snapshot,
    )

    assert llm.metadata[0].prefix_epoch >= before_ms


@pytest.mark.asyncio
async def test_metadata_disabled_keeps_durable_epoch_in_snapshot(tmp_path):
    # A run with metadata headers disabled must not zero the durable epoch.
    store = SessionStore(str(tmp_path / "sessions"))
    snapshot = _snapshot(store, "sess-3", epoch=9)
    llm = _CapturingLLM()
    llm.emit_metadata_headers = False
    loop = _loop(llm, store=store)

    await loop.run(
        [Message(role="user", content="resume")],
        session_id="sess-3",
        run_id="run-new",
        resume_snapshot=snapshot,
    )

    # No serving metadata handle is constructed at all when disabled.
    assert llm.metadata == [None]
    saved = store.load("sess-3")
    assert saved is not None and saved.serving_prefix_epoch == 9


class _ConcurrentLLM:
    provider_name = "fake"
    emit_metadata_headers = True
    model = "fake-model"

    def __init__(self):
        self.metadata = []

    async def chat(self, messages, tools=None, model="gpt-4"):
        import asyncio

        await asyncio.sleep(0.01)
        self.metadata.append(current_request_metadata())
        return LLMResponse(content="ok", stop_reason="end_turn")


@pytest.mark.asyncio
async def test_concurrent_siblings_do_not_cross_write_serving_state():
    import asyncio

    first_llm = _ConcurrentLLM()
    second_llm = _ConcurrentLLM()
    first_loop = _loop(first_llm, artifact_scope_is_run=True)
    second_loop = _loop(second_llm, artifact_scope_is_run=True)
    first_loop._serving_run_session_id = "sub-a"
    second_loop._serving_run_session_id = "sub-b"
    state = ServingSessionState(session_id="sess-1", owner_session_id="sess-1", epoch=4)
    token = set_serving_session_state(state)
    try:
        await asyncio.gather(
            first_loop._call_llm(_messages("A")),
            second_loop._call_llm(_messages("B")),
        )
    finally:
        reset_serving_session_state(token)

    assert [metadata.prefix_epoch for metadata in first_llm.metadata] == [4]
    assert [metadata.prefix_epoch for metadata in second_llm.metadata] == [4]
    assert first_llm.metadata[0].session_id == "sess-1"
    assert second_llm.metadata[0].session_id == "sess-1"
    assert state.epoch == 4
    assert not hasattr(state, "last_group")  # last_group is per-loop state
