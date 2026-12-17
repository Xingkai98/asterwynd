"""S3 end-to-end read-only Trigger flows (cron/fs/Fast-Slow/injection/evidence)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent.config import (
    AsterwyndConfig,
    SupervisorConfig,
    TriggerRuleConfig,
    TriggerSourceConfig,
    TriggersConfig,
)
from agent.cost_tracker import CostLedger
from agent.llm import LLMResponse, ToolCallDelta, Usage
from agent.supervisor.service import SupervisorService
from agent.triggers.errors import TriggersDisabledError
from agent.triggers.models import TriggerEvent
from agent.triggers.runtime import TriggerRuntime
from agent.triggers.self_write import SelfWriteRegistry
from agent.triggers.sources import FsTriggerSource
from agent.triggers.store import TriggerStateStore
from tests.support.llm_harness import ScriptedLLM


def _router_llm_thread(task: str, *, goal: str | None = None):
    return ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="route-1",
                        name="DispatchWorker",
                        arguments=json.dumps(
                            {"goal": goal or task, "task": task},
                            ensure_ascii=False,
                        ),
                    )
                ],
                stop_reason="tool_calls",
            ),
            LLMResponse(content="routed", stop_reason="end_turn", usage=Usage(3, 2)),
        ],
        model="router-mini",
    )


def _service(
    tmp_path,
    *,
    router_llm,
    worker_llm,
    config=None,
):
    return SupervisorService(
        workspace_root=tmp_path,
        llm=worker_llm,
        config=config
        or AsterwyndConfig(supervisor=SupervisorConfig(enabled=True)),
        cost_ledger=CostLedger(),
        router_llm=router_llm,
        worker_llm=worker_llm,
    )


def _triggers(**kwargs) -> TriggersConfig:
    kwargs.setdefault("enabled", True)
    return TriggersConfig(**kwargs)


@pytest.mark.asyncio
async def test_cron_source_drives_slow_path_bot_trace_and_thread_summary(tmp_path):
    router_llm = _router_llm_thread("定时检查工作区")
    worker_llm = ScriptedLLM(
        [
            LLMResponse(
                content="cron work complete",
                stop_reason="end_turn",
                usage=Usage(10, 5),
            )
        ],
        model="worker-model",
    )
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    config = _triggers(
        default_bot_id=bot.id,
        sources=(
            TriggerSourceConfig(
                id="daily-check",
                type="cron",
                bot_id=bot.id,
                schedule="*/5 * * * *",
                prompt="定时检查工作区",
            ),
        ),
    )
    runtime = TriggerRuntime(service, config=config)
    due = datetime(2026, 12, 16, 12, 5, tzinfo=timezone.utc).timestamp()

    result = await runtime.run_once(now=due, wait=True, timeout_s=5)
    assert result["status"] == "ok"
    assert result["counts"]["slow"] == 1
    assert result["counts"]["fast"] == 0
    assert result["dispatched"] == 1
    event_result = result["results"][0]
    assert event_result["source"] == "cron"
    assert event_result["route_decision"] == "slow"
    assert event_result["route"] == "router"
    thread_id = event_result["thread_id"]
    assert thread_id
    assert event_result["waited_status"] == "completed"

    # Bot/Thread/Worker got the trigger as a trigger-sourced message, never user.
    assert router_llm.call_count == 2
    router_user = [
        m for m in router_llm.calls[0].messages if m.role == "user"
    ]
    assert router_user and router_user[0].source == "trigger"
    assert "定时检查工作区" in str(router_user[0].content)
    worker_initial = [
        m for m in worker_llm.calls[0].messages if m.role == "user"
    ][0]
    assert worker_initial.content == "定时检查工作区"
    assert worker_initial.source == "trigger"

    entries = service.threads.entries(thread_id)
    trigger_entries = [e for e in entries if e.speaker == "trigger"]
    assert len(trigger_entries) == 1
    assert trigger_entries[0].text == "定时检查工作区"
    assert any(
        e.speaker.startswith("worker:") and e.text.startswith("[completed] cron work complete")
        for e in entries
    )
    meta = service.threads.get_thread(thread_id)
    trace_ref = meta.worker["trace_refs"][0]
    trace_path = tmp_path / trace_ref
    assert trace_path.is_file()
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["steps"][1]["type"] == "user_message"
    assert trace["steps"][1]["data"]["content"] == "定时检查工作区"
    assert trace["steps"][-1]["type"] == "completion"

    evidence = TriggerStateStore_read(tmp_path)
    routed = [
        e
        for e in evidence
        if e.get("source") == "cron"
        and e.get("source_id") == "daily-check"
        and e.get("summary") == "routed"
    ]
    assert len(routed) == 1
    assert routed[0]["route"] == "slow"
    assert routed[0]["thread_id"] == thread_id
    assert routed[0]["read_only_source"] is True
    assert routed[0]["evidence"]["schedule"] == "*/5 * * * *"

    # Same time bucket -> no new event, no Router/Worker calls.
    again = await runtime.run_once(now=due + 10, wait=True, timeout_s=5)
    assert again["polled"] == 0
    assert router_llm.call_count == 2
    assert worker_llm.call_count == 1


def TriggerStateStore_read(tmp_path):
    from agent.triggers.store import TriggerStateStore

    return TriggerStateStore(tmp_path).read_evidence()


@pytest.mark.asyncio
async def test_fs_source_fast_path_same_thread_second_event_skips_router(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    watched = docs / "a.md"
    watched.write_text("v1", encoding="utf-8")
    router_llm = ScriptedLLM([], model="router-unused")
    worker_llm = ScriptedLLM(
        [
            LLMResponse(content="first fs done", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(content="second fs done", stop_reason="end_turn", usage=Usage(5, 2)),
        ],
        model="worker-model",
    )
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="watch docs")
    config = _triggers(
        default_bot_id=bot.id,
        sources=(
            TriggerSourceConfig(
                id="docs-watch",
                type="fs",
                bot_id=bot.id,
                paths=("docs",),
                prompt="变化 {op}: {path}",
            ),
        ),
        rules=(
            TriggerRuleConfig(
                id="docs-to-thread",
                source="fs",
                source_id="docs-watch",
                path_prefix="docs/",
                bot_id=bot.id,
                thread_id=thread.id,
            ),
        ),
    )
    runtime = TriggerRuntime(service, config=config)

    baseline = await runtime.run_once(now=1000, wait=True, timeout_s=5)
    assert baseline["polled"] == 0 and baseline["dispatched"] == 0

    watched.write_text("v2", encoding="utf-8")
    first = await runtime.run_once(now=1001, wait=True, timeout_s=5)
    assert first["counts"]["fast"] == 1
    first_result = first["results"][0]
    assert first_result["route_decision"] == "fast"
    assert first_result["route"] == "fast"
    assert first_result["thread_id"] == thread.id
    assert first_result["waited_status"] == "completed"
    assert router_llm.call_count == 0
    assert worker_llm.call_count == 1
    first_worker_user = [
        m for m in worker_llm.calls[0].messages if m.role == "user"
    ][0]
    assert first_worker_user.source == "trigger"
    assert first_worker_user.content == "变化 modified: docs/a.md"

    watched.write_text("v3", encoding="utf-8")
    second = await runtime.run_once(now=1002, wait=True, timeout_s=5)
    assert second["counts"]["fast"] == 1
    second_result = second["results"][0]
    assert second_result["route_decision"] == "fast"
    assert second_result["thread_id"] == thread.id
    assert second_result["waited_status"] == "completed"
    # Second event on the same thread never calls Router.
    assert router_llm.call_count == 0
    assert worker_llm.call_count == 2

    entries = service.threads.entries(thread.id)
    trigger_entries = [e for e in entries if e.speaker == "trigger"]
    assert [e.text for e in trigger_entries] == [
        "变化 modified: docs/a.md",
        "变化 modified: docs/a.md",
    ]
    worker_entries = [e for e in entries if e.speaker.startswith("worker:")]
    assert [e.text.split("]", 1)[0] for e in worker_entries] == [
        "[completed",
        "[completed",
    ]
    assert "first fs done" in worker_entries[0].text
    assert "second fs done" in worker_entries[1].text
    assert all("trace:" in e.text for e in worker_entries)
    meta = service.threads.get_thread(thread.id)
    assert len(meta.worker["run_ids"]) == 2
    assert len(meta.worker["trace_refs"]) == 2
    for trace_ref in meta.worker["trace_refs"]:
        trace_path = tmp_path / trace_ref
        assert trace_path.is_file()
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        assert trace["steps"][1]["type"] == "user_message"
        assert trace["steps"][1]["data"]["content"] == "变化 modified: docs/a.md"
        assert trace["steps"][-1]["type"] == "completion"

    evidence = TriggerStateStore_read(tmp_path)
    fs_routed = [
        e
        for e in evidence
        if e.get("source") == "fs" and e.get("summary") == "routed"
    ]
    assert len(fs_routed) == 2
    assert all(e["route"] == "fast" for e in fs_routed)
    assert all(e["evidence"]["path"] == "docs/a.md" for e in fs_routed)


@pytest.mark.asyncio
async def test_fs_self_write_is_suppressed_with_evidence_and_external_retriggers(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    watched = docs / "input.md"
    watched.write_text("input v1", encoding="utf-8")
    router_llm = ScriptedLLM([], model="router-unused")
    worker_llm = ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="write-1",
                        name="Write",
                        arguments=json.dumps(
                            {"path": "docs/generated.md", "content": "agent output"}
                        ),
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(5, 2),
            ),
            LLMResponse(content="wrote generated", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="edit-1",
                        name="Edit",
                        arguments=json.dumps(
                            {
                                "path": "docs/input.md",
                                "old_string": "input v2",
                                "new_string": "input v2-agent",
                            }
                        ),
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(5, 2),
            ),
            LLMResponse(content="edited input", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(
                content="external again handled",
                stop_reason="end_turn",
                usage=Usage(5, 2),
            ),
        ],
        model="worker-model",
    )
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="watch docs")
    config = _triggers(
        default_bot_id=bot.id,
        sources=(
            TriggerSourceConfig(
                id="docs-watch",
                type="fs",
                bot_id=bot.id,
                paths=("docs",),
                prompt="变化 {op}: {path}",
            ),
        ),
        rules=(
            TriggerRuleConfig(
                id="docs-to-thread",
                source="fs",
                source_id="docs-watch",
                path_prefix="docs/",
                bot_id=bot.id,
                thread_id=thread.id,
            ),
        ),
    )
    runtime = TriggerRuntime(service, config=config)
    assert (await runtime.run_once(now=1000, wait=True, timeout_s=5))["dispatched"] == 0

    # External change triggers Worker; Worker writes docs/generated.md via Write.
    watched.write_text("input v2", encoding="utf-8")
    first = await runtime.run_once(now=1001, wait=True, timeout_s=5)
    assert first["counts"]["fast"] == 1
    run_id = first["results"][0]["run_id"]
    assert run_id
    assert worker_llm.call_count == 2
    assert (docs / "generated.md").read_text(encoding="utf-8") == "agent output"
    registry_entries = json.loads(
        (tmp_path / ".asterwynd" / "supervisor" / "triggers" / "self_writes.json").read_text(
            encoding="utf-8"
        )
    )["entries"]
    assert any(
        entry["relative_path"] == "docs/generated.md"
        and entry["actor_run_id"] == run_id
        and entry["tool"] == "Write"
        for entry in registry_entries
    )

    # Next poll sees the agent's own Write -> self-write suppressed, no new run.
    suppressed = await runtime.run_once(now=1002, wait=True, timeout_s=5)
    assert suppressed["dispatched"] == 0
    assert suppressed["counts"]["self_write_suppressed"] == 1
    assert len(suppressed["suppressed"]) == 1
    suppressed_record = suppressed["suppressed"][0]
    assert suppressed_record["summary"] == "self_write_suppressed"
    assert suppressed_record["reason"] == "self_write"
    assert suppressed_record["evidence"]["path"] == "docs/generated.md"
    assert suppressed_record["evidence"]["op"] == "created"
    assert suppressed_record["actor_run_id"] == run_id
    assert suppressed_record["evidence"]["actor_run_id"] == run_id
    assert suppressed_record["evidence"]["tool"] == "Write"
    assert worker_llm.call_count == 2
    assert router_llm.call_count == 0
    entries_before = service.threads.entries(thread.id)
    assert len(entries_before) == 2  # trigger + completed summary

    # External change to the generated file is not suppressed and re-triggers.
    # Also the Worker now Edits docs/input.md; its own Edit is suppressed too.
    (docs / "generated.md").write_text("external overwrite", encoding="utf-8")
    second = await runtime.run_once(now=1003, wait=True, timeout_s=5)
    assert second["counts"]["fast"] == 1
    edit_run_id = second["results"][0]["run_id"]
    assert edit_run_id
    assert worker_llm.call_count == 4  # Edit tool call + final response
    assert (docs / "input.md").read_text(encoding="utf-8") == "input v2-agent"
    # Worker's Edit write is suppressed on the next poll.
    edit_suppressed = await runtime.run_once(now=1004, wait=True, timeout_s=5)
    assert edit_suppressed["dispatched"] == 0
    assert edit_suppressed["counts"]["self_write_suppressed"] == 1
    edit_record = edit_suppressed["suppressed"][0]
    assert edit_record["actor_run_id"] == edit_run_id
    assert edit_record["evidence"]["path"] == "docs/input.md"
    assert edit_record["evidence"]["op"] == "modified"
    assert edit_record["evidence"]["tool"] == "Edit"
    assert worker_llm.call_count == 4

    # One more external change is processed normally.
    watched.write_text("input v3", encoding="utf-8")
    third = await runtime.run_once(now=1005, wait=True, timeout_s=5)
    assert third["counts"]["fast"] == 1
    assert worker_llm.call_count == 5
    assert third["results"][0]["waited_status"] == "completed"

    evidence = TriggerStateStore_read(tmp_path)
    assert any(
        e.get("summary") == "self_write_suppressed"
        and e.get("actor_run_id") == run_id
        and e.get("evidence", {}).get("path") == "docs/generated.md"
        and e.get("evidence", {}).get("actor_run_id") == run_id
        for e in evidence
    )
    assert any(
        e.get("summary") == "self_write_suppressed"
        and e.get("evidence", {}).get("path") == "docs/input.md"
        and e.get("evidence", {}).get("tool") == "Edit"
        for e in evidence
    )


class _GatedToolWorkerLLM:
    """First call waits on a gate then returns a tool_call; later calls record input."""

    def __init__(self, responses: list[LLMResponse]):
        self.responses = list(responses)
        self.calls: list[list] = []
        self.first_started = asyncio.Event()
        self.gate = asyncio.Event()
        self.model = "worker-model"

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.calls.append(list(messages))
        if len(self.calls) == 1:
            self.first_started.set()
            await self.gate.wait()
        if len(self.calls) == 2 and not any(
            m.role == "user" and m.source == "inbox" for m in messages
        ):
            # Make the second response depend on the injected trigger message
            # so the test proves the injection actually took effect.
            return LLMResponse(
                content="missing injected trigger",
                stop_reason="end_turn",
                usage=Usage(1, 1),
            )
        return self.responses.pop(0)

    async def close(self) -> None:
        return None

    @property
    def call_count(self) -> int:
        return len(self.calls)


@pytest.mark.asyncio
async def test_running_worker_trigger_injection_visible_next_iteration_and_queue_limit(tmp_path):
    sample = tmp_path / "sample.txt"
    sample.write_text("sample\n", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    watched = docs / "a.md"
    watched.write_text("v1", encoding="utf-8")
    router_llm = ScriptedLLM([], model="router-unused")
    worker_llm = _GatedToolWorkerLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="read-1",
                        name="Read",
                        arguments=json.dumps({"path": "sample.txt"}),
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(5, 2),
            ),
            LLMResponse(
                content="finished after injected trigger",
                stop_reason="end_turn",
                usage=Usage(5, 2),
            ),
        ]
    )
    service = _service(
        tmp_path,
        router_llm=router_llm,
        worker_llm=worker_llm,
        config=AsterwyndConfig(
            supervisor=SupervisorConfig(enabled=True, max_inbox_items=1)
        ),
    )
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="busy trigger thread")
    config = _triggers(
        default_bot_id=bot.id,
        sources=(
            TriggerSourceConfig(
                id="docs-watch",
                type="fs",
                bot_id=bot.id,
                paths=("docs",),
                prompt="文件变化 {op}: {path}",
            ),
        ),
        rules=(
            TriggerRuleConfig(
                id="docs-to-thread",
                source="fs",
                source_id="docs-watch",
                path_prefix="docs/",
                bot_id=bot.id,
                thread_id=thread.id,
            ),
        ),
    )
    runtime = TriggerRuntime(service, config=config)
    await runtime.run_once(now=1000, wait=False)

    # Event 1 starts the Worker and blocks in its first LLM call.
    watched.write_text("v2", encoding="utf-8")
    first = await runtime.run_once(now=1001, wait=False)
    assert first["counts"]["fast"] == 1
    assert first["results"][0]["status"] == "running"
    await asyncio.wait_for(worker_llm.first_started.wait(), timeout=3)
    first_worker_user = [
        m for m in worker_llm.calls[0] if m.role == "user"
    ][0]
    assert first_worker_user.source == "trigger"
    assert first_worker_user.content == "文件变化 modified: docs/a.md"

    # Event 2 while busy -> bounded inbox queue.
    watched.write_text("v3", encoding="utf-8")
    second = await runtime.run_once(now=1002, wait=False)
    assert second["results"][0]["status"] == "inbox_queued"
    assert second["results"][0]["queued"] is True
    assert second["results"][0]["inbox_position"] == 1

    # Event 3 while inbox is full (max_inbox_items=1) -> explicit queue_full.
    watched.write_text("v4", encoding="utf-8")
    third = await runtime.run_once(now=1003, wait=False)
    assert third["results"][0]["status"] == "queue_full"
    assert third["results"][0]["queued"] is False
    assert third["counts"]["worker_queue_full"] == 1
    subagent_id = service.threads.get_thread(thread.id).worker["subagent_id"]
    assert service.subagent_manager.inbox_size(subagent_id) == 1

    # Release first LLM call: it returns a tool_call; next iteration drains inbox
    # at the top, after the tool_call/tool_result pair, as source=inbox.
    worker_llm.gate.set()
    waited = await service.wait_for_thread(thread.id, timeout_s=5)
    assert waited["status"] == "completed"
    assert worker_llm.call_count == 2
    assert router_llm.call_count == 0

    second_call_messages = worker_llm.calls[1]
    injected = [
        m for m in second_call_messages if m.role == "user" and m.source == "inbox"
    ]
    assert len(injected) == 1
    assert "docs/a.md" in injected[0].content
    # Rejected event 3 was not injected (queue_full preserved existing queue only).
    assert all("v4" not in str(m.content) for m in second_call_messages if m.role == "user")
    # tool_call / tool_result pairing stayed adjacent and valid.
    assistant_idx = next(
        i
        for i, m in enumerate(second_call_messages)
        if m.role == "assistant" and m.tool_calls
    )
    assistant_msg = second_call_messages[assistant_idx]
    tool_msg = second_call_messages[assistant_idx + 1]
    assert tool_msg.role == "tool"
    assert tool_msg.tool_call_id == assistant_msg.tool_calls[0].id
    # Injected message appears after the tool result.
    injected_idx = second_call_messages.index(injected[0])
    assert injected_idx > assistant_idx + 1

    entries = service.threads.entries(thread.id)
    trigger_entries = [e for e in entries if e.speaker == "trigger"]
    assert len(trigger_entries) == 3  # all three events logged; event 3 marked queue_full
    assert any(e.kind == "system" and "queue_full" in e.text for e in entries)
    completed_entries = [
        e
        for e in entries
        if (e.speaker or "").startswith("worker:") and e.text.startswith("[completed]")
    ]
    assert len(completed_entries) == 1
    assert "finished after injected trigger" in completed_entries[0].text
    evidence = TriggerStateStore_read(tmp_path)
    assert any(e.get("summary") == "queued" for e in evidence)
    assert any(e.get("summary") == "queue_full" for e in evidence)


@pytest.mark.asyncio
async def test_trigger_dedupe_and_actor_self_stimulus_suppression(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    watched = docs / "a.md"
    watched.write_text("v1", encoding="utf-8")
    router_llm = ScriptedLLM([], model="router-unused")
    worker_llm = ScriptedLLM(
        [
            LLMResponse(content="dedupe run done", stop_reason="end_turn", usage=Usage(5, 2)),
        ],
        model="worker-model",
    )
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="dedupe thread")
    config = _triggers(
        default_bot_id=bot.id,
        sources=(
            TriggerSourceConfig(
                id="docs-watch",
                type="fs",
                bot_id=bot.id,
                paths=("docs",),
                prompt="变化 {op}: {path}",
            ),
        ),
        rules=(
            TriggerRuleConfig(
                id="docs-to-thread",
                source="fs",
                source_id="docs-watch",
                path_prefix="docs/",
                bot_id=bot.id,
                thread_id=thread.id,
            ),
        ),
    )
    runtime = TriggerRuntime(service, config=config)
    await runtime.run_once(now=1000, wait=False)

    event = TriggerEvent(
        source="fs",
        source_id="docs-watch",
        event_type="fs_change",
        dedupe_key="same-event-key",
        text="dedupe task",
        bot_id=bot.id,
        evidence={"path": "docs/manual.md", "op": "created"},
    )
    first = await runtime.dispatch_event(event, wait=True, timeout_s=5)
    assert first["status"] in {"running", "completed"}
    assert first["route"] == "fast"
    assert first["canonical_dedupe_key"] == "trigger:fs:docs-watch:same-event-key"
    assert router_llm.call_count == 0
    assert worker_llm.call_count == 1
    run_id = state_run_id = service.threads.get_thread(thread.id).worker["run_id"]
    assert run_id

    calls_before = (router_llm.call_count, worker_llm.call_count)
    duplicate = await runtime.dispatch_event(
        TriggerEvent(
            source="fs",
            source_id="docs-watch",
            event_type="fs_change",
            dedupe_key="same-event-key",
            text="dedupe task again",
            bot_id=bot.id,
            evidence={"path": "docs/manual.md", "op": "created"},
        ),
        wait=True,
        timeout_s=5,
    )
    assert duplicate["status"] == "duplicate"
    assert duplicate["route"] == "dedupe"
    assert duplicate["thread_id"] == thread.id
    assert (router_llm.call_count, worker_llm.call_count) == calls_before

    suppressed = await runtime.dispatch_event(
        TriggerEvent(
            source="fs",
            source_id="docs-watch",
            event_type="fs_change",
            dedupe_key="actor-event",
            text="self generated event",
            bot_id=bot.id,
            actor_run_id=state_run_id,
            evidence={"path": "docs/manual.md", "op": "modified"},
        ),
        wait=True,
        timeout_s=5,
    )
    assert suppressed["status"] == "suppressed"
    assert suppressed["reason"] == "actor_self_stimulus"
    assert suppressed["route"] == "suppression"
    assert (router_llm.call_count, worker_llm.call_count) == calls_before
    evidence = TriggerStateStore_read(tmp_path)
    assert any(
        e.get("summary") == "duplicate" and e.get("source_id") == "docs-watch"
        for e in evidence
    )
    assert any(
        e.get("summary") == "suppressed"
        and e.get("reason") == "actor_self_stimulus"
        and e.get("source_id") == "docs-watch"
        for e in evidence
    )


@pytest.mark.asyncio
async def test_first_trigger_slow_path_then_same_thread_fast_path_router_count_unchanged(tmp_path):
    router_llm = _router_llm_thread("initial free-form task")
    worker_llm = ScriptedLLM(
        [
            LLMResponse(content="first slow done", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(content="second fast done", stop_reason="end_turn", usage=Usage(5, 2)),
        ],
        model="worker-model",
    )
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    config = _triggers(default_bot_id=bot.id)
    runtime = TriggerRuntime(service, config=config)

    first = await runtime.dispatch_event(
        TriggerEvent(
            source="cron",
            source_id="manual",
            event_type="cron_due",
            dedupe_key="evt-1",
            text="initial free-form task",
            bot_id=bot.id,
        ),
        wait=True,
        timeout_s=5,
    )
    assert first["route_decision"] == "slow"
    assert first["route"] == "router"
    assert router_llm.call_count == 2
    thread_id = first["thread_id"]
    assert thread_id
    assert first["waited_status"] == "completed"

    second = await runtime.dispatch_event(
        TriggerEvent(
            source="cron",
            source_id="manual",
            event_type="cron_due",
            dedupe_key="evt-2",
            text="same thread follow-up",
            bot_id=bot.id,
            thread_id=thread_id,
        ),
        wait=True,
        timeout_s=5,
    )
    assert second["route_decision"] == "fast"
    assert second["route"] == "fast"
    assert second["thread_id"] == thread_id
    assert second["waited_status"] == "completed"
    assert router_llm.call_count == 2  # second event never invoked Router
    assert worker_llm.call_count == 2
    entries = service.threads.entries(thread_id)
    assert [e.text for e in entries if e.speaker == "trigger"] == [
        "initial free-form task",
        "same thread follow-up",
    ]


@pytest.mark.asyncio
async def test_trigger_readonly_boundaries_and_disabled_rollback(tmp_path):
    router_llm = ScriptedLLM([], model="router-unused")
    worker_llm = ScriptedLLM([], model="worker-model")
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="gate thread")
    original_gate = thread.gate

    disabled = _triggers(enabled=False)
    with pytest.raises(TriggersDisabledError):
        TriggerRuntime(service, config=disabled)

    config = _triggers()
    runtime = TriggerRuntime(service, config=config)
    for action in ("approve", "write", "cancel", "steer"):
        result = await runtime.dispatch_event(
            TriggerEvent(
                source="fs",
                source_id="manual",
                event_type="fs_change",
                dedupe_key=f"bad-{action}",
                text="do forbidden",
                bot_id=bot.id,
                thread_id=thread.id,
                explicit_action=action,
            )
        )
        assert result["outcome"] == "rejected"
        assert result["reason"] == "readonly_source_action_forbidden"
        assert result["status"] == "rejected"

    suppressed_forbidden = await runtime.dispatch_event(
        TriggerEvent(
            source="fs",
            source_id="manual",
            event_type="fs_self_write",
            dedupe_key="suppressed-bad-action",
            text="self-write marker with forbidden action",
            bot_id=bot.id,
            explicit_action="approve",
            suppressed=True,
            suppression_reason="self_write",
        )
    )
    assert suppressed_forbidden["outcome"] == "rejected"
    assert suppressed_forbidden["reason"] == "readonly_source_action_forbidden"

    non_readonly = await runtime.dispatch_event(
        TriggerEvent(
            source="fs",
            source_id="manual",
            event_type="fs_change",
            dedupe_key="nr",
            text="bad source",
            bot_id=bot.id,
            read_only=False,
        )
    )
    assert non_readonly["outcome"] == "rejected"
    assert non_readonly["reason"] == "readonly_source_violation"

    reserved = await runtime.dispatch_event(
        TriggerEvent(
            source="ci",
            source_id="ci",
            event_type="ci_result",
            dedupe_key="ci",
            text="ci event",
            bot_id=bot.id,
        )
    )
    assert reserved["outcome"] == "rejected"
    assert reserved["reason"] == "source_not_implemented"

    missing_bot = await runtime.dispatch_event(
        TriggerEvent(
            source="cron",
            source_id="manual",
            event_type="cron_due",
            dedupe_key="nb",
            text="no bot",
        )
    )
    assert missing_bot["outcome"] == "rejected"
    assert missing_bot["reason"] == "missing_bot_id"

    empty_text = await runtime.dispatch_event(
        TriggerEvent(
            source="cron",
            source_id="manual",
            event_type="cron_due",
            dedupe_key="empty",
            text="   ",
            bot_id=bot.id,
        )
    )
    assert empty_text["outcome"] == "rejected"
    assert empty_text["reason"] == "empty_event_text"

    assert router_llm.call_count == 0
    assert worker_llm.call_count == 0
    assert service.threads.get_thread(thread.id).gate == original_gate
    evidence = TriggerStateStore_read(tmp_path)
    rejected = [e for e in evidence if e.get("summary") == "rejected"]
    assert len(rejected) >= 8
    assert {e.get("reason") for e in rejected} >= {
        "readonly_source_action_forbidden",
        "readonly_source_violation",
        "source_not_implemented",
        "missing_bot_id",
        "empty_event_text",
    }


@pytest.mark.asyncio
async def test_trigger_rule_conflict_goes_slow_path(tmp_path):
    router_llm = ScriptedLLM(
        [LLMResponse(content="router handled conflict", stop_reason="end_turn", usage=Usage(2, 1))],
        model="router-mini",
    )
    worker_llm = ScriptedLLM([], model="worker-model")
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    thread_a = service.threads.create_thread(bot.id, goal="a")
    thread_b = service.threads.create_thread(bot.id, goal="b")
    config = _triggers(
        default_bot_id=bot.id,
        rules=(
            TriggerRuleConfig(
                id="rule-a",
                source="fs",
                source_id="docs-watch",
                path_prefix="docs/",
                bot_id=bot.id,
                thread_id=thread_a.id,
            ),
            TriggerRuleConfig(
                id="rule-b",
                source="fs",
                source_id="docs-watch",
                path_prefix="docs/",
                bot_id=bot.id,
                thread_id=thread_b.id,
            ),
        ),
    )
    runtime = TriggerRuntime(service, config=config)
    result = await runtime.dispatch_event(
        TriggerEvent(
            source="fs",
            source_id="docs-watch",
            event_type="fs_change",
            dedupe_key="conflict-1",
            text="conflicting rules",
            bot_id=bot.id,
            evidence={"path": "docs/a.md", "op": "modified"},
        ),
        wait=False,
    )
    assert result["route_decision"] == "slow"
    assert result["route"] == "router"
    assert router_llm.call_count == 1
    assert result["matched_rules"] == ["rule-a", "rule-b"]
    assert worker_llm.call_count == 0


@pytest.mark.asyncio
async def test_fs_dedupe_keys_unique_cycles_not_swallowed_by_service(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    target = docs / "a.md"
    target.write_text("v1", encoding="utf-8")
    router_llm = ScriptedLLM([], model="router-unused")
    worker_llm = ScriptedLLM(
        [
            LLMResponse(content=f"done {index}", stop_reason="end_turn", usage=Usage(2, 1))
            for index in range(6)
        ],
        model="worker-model",
    )
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="fs dedupe cycles")
    config = _triggers(
        default_bot_id=bot.id,
        sources=(
            TriggerSourceConfig(
                id="docs-watch",
                type="fs",
                bot_id=bot.id,
                paths=("docs",),
                prompt="变化 {op}: {path}",
            ),
        ),
        rules=(
            TriggerRuleConfig(
                id="docs-to-thread",
                source="fs",
                source_id="docs-watch",
                path_prefix="docs/",
                bot_id=bot.id,
                thread_id=thread.id,
            ),
        ),
    )
    runtime = TriggerRuntime(service, config=config)
    assert (await runtime.run_once(now=1000, wait=True, timeout_s=5))["dispatched"] == 0

    steps = [
        lambda: target.unlink(),
        lambda: target.write_text("v1", encoding="utf-8"),
        lambda: target.unlink(),
        lambda: target.write_text("v1", encoding="utf-8"),
        lambda: target.write_text("v2", encoding="utf-8"),
        lambda: target.write_text("v1", encoding="utf-8"),
    ]
    results = []
    for index, action in enumerate(steps, 1):
        action()
        res = await runtime.run_once(now=1000 + index, wait=True, timeout_s=5)
        assert res["dispatched"] == 1
        event_result = res["results"][0]
        assert event_result["status"] != "duplicate"
        assert event_result["route"] == "fast"
        assert event_result["waited_status"] == "completed"
        results.append(event_result)

    assert worker_llm.call_count == 6
    assert router_llm.call_count == 0
    keys = [item["dedupe_key"] for item in results]
    assert len(set(keys)) == 6
    entries = service.threads.entries(thread.id)
    assert len([entry for entry in entries if entry.speaker == "trigger"]) == 6
    completed = [
        entry
        for entry in entries
        if (entry.speaker or "").startswith("worker:")
        and entry.text.startswith("[completed]")
    ]
    assert len(completed) == 6


@pytest.mark.asyncio
async def test_supervisor_worker_self_write_recorded_without_trigger_runtime(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "input.md").write_text("v1", encoding="utf-8")
    state_store = TriggerStateStore(tmp_path)
    fs_config = TriggerSourceConfig(
        id="docs-watch", type="fs", bot_id="b1", paths=("docs",)
    )
    baseline = FsTriggerSource(
        fs_config,
        workspace_root=tmp_path,
        state_store=state_store,
        self_writes=SelfWriteRegistry(tmp_path),
    )
    assert baseline.poll(1000) == []

    router_llm = ScriptedLLM([], model="router-unused")
    worker_llm = ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="web-write-1",
                        name="Write",
                        arguments=json.dumps(
                            {
                                "path": "docs/service-written.md",
                                "content": "written by supervisor send",
                            }
                        ),
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(4, 2),
            ),
            LLMResponse(content="wrote service file", stop_reason="end_turn", usage=Usage(4, 2)),
        ],
        model="worker-model",
    )
    # Triggers config stays default-disabled: observer mounting must come from
    # SupervisorService itself, not from TriggerRuntime.
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="service send")
    result = await service.send_message(
        bot.id, "write from supervisor send", thread_id=thread.id, wait=True, timeout_s=5
    )
    assert result["waited"]["status"] == "completed"
    run_id = service.threads.get_thread(thread.id).worker["run_id"]
    assert run_id
    assert (docs / "service-written.md").read_text(encoding="utf-8") == "written by supervisor send"
    registry_entries = json.loads(
        (tmp_path / ".asterwynd" / "supervisor" / "triggers" / "self_writes.json").read_text(
            encoding="utf-8"
        )
    )["entries"]
    assert any(
        entry["relative_path"] == "docs/service-written.md"
        and entry["actor_run_id"] == run_id
        and entry["tool"] == "Write"
        for entry in registry_entries
    )

    runtime = TriggerRuntime(
        service,
        config=_triggers(
            default_bot_id=bot.id,
            sources=(
                TriggerSourceConfig(
                    id="docs-watch",
                    type="fs",
                    bot_id=bot.id,
                    paths=("docs",),
                    prompt="变化 {op}: {path}",
                ),
            ),
            rules=(
                TriggerRuleConfig(
                    id="docs-to-thread",
                    source="fs",
                    source_id="docs-watch",
                    path_prefix="docs/",
                    bot_id=bot.id,
                    thread_id=thread.id,
                ),
            ),
        ),
    )
    polled = await runtime.run_once(now=1001, wait=True, timeout_s=5)
    assert polled["dispatched"] == 0
    assert polled["counts"]["self_write_suppressed"] == 1
    assert polled["suppressed"][0]["actor_run_id"] == run_id
    assert worker_llm.call_count == 2
    assert router_llm.call_count == 0


@pytest.mark.asyncio
async def test_cron_missed_minute_and_dispatch_failure_retry(tmp_path, monkeypatch):
    router_llm = ScriptedLLM([], model="router-unused")
    worker_llm = ScriptedLLM([], model="worker-model")
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    config = _triggers(
        default_bot_id=bot.id,
        sources=(
            TriggerSourceConfig(
                id="daily",
                type="cron",
                bot_id=bot.id,
                schedule="*/5 * * * *",
                prompt="定时 {scheduled_for}",
            ),
        ),
    )
    runtime = TriggerRuntime(service, config=config)
    calls: list[dict] = []

    async def fake_send_message(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        if len(calls) == 1:
            raise RuntimeError("transient dispatch failure")
        return {
            "status": "routed",
            "route": "fast",
            "thread_id": "t-fake",
            "run_id": "r-fake",
        }

    monkeypatch.setattr(service, "send_message", fake_send_message)
    t_1204 = datetime(2026, 12, 16, 12, 4, tzinfo=timezone.utc).timestamp()
    first = await runtime.run_once(now=t_1204, wait=False)
    assert first["polled"] == 0

    t_1206 = datetime(2026, 12, 16, 12, 6, 10, tzinfo=timezone.utc).timestamp()
    second = await runtime.run_once(now=t_1206, wait=False)
    assert second["polled"] == 1
    assert second["results"][0]["dedupe_key"] == "2026-12-16T12:05Z"
    assert second["results"][0]["status"] == "error"
    assert second["counts"]["errors"] == 1
    assert len(calls) == 1

    # Transient dispatch failure released the cron pending bucket -> retried.
    third = await runtime.run_once(now=t_1206, wait=False)
    assert third["polled"] == 1
    assert third["results"][0]["dedupe_key"] == "2026-12-16T12:05Z"
    assert third["results"][0]["status"] == "routed"
    assert len(calls) == 2

    # Acked after success -> same minute no longer re-emits.
    fourth = await runtime.run_once(now=t_1206, wait=False)
    assert fourth["polled"] == 0
    assert len(calls) == 2
