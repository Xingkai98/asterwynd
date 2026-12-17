"""S2 end-to-end demo + Fast/Slow paths + inbox/dedupe/cancel/timeout/budget."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent.config import AsterwyndConfig, CostBudgetConfig, SupervisorConfig
from agent.cost_tracker import CostLedger
from agent.llm import LLMResponse, ToolCallDelta, Usage
from agent.run_config import AgentMode
from agent.supervisor.service import SupervisorService
from tests.support.llm_harness import ScriptedLLM


def _router_llm_thread(task: str, *, goal: str | None = None, thread_id: str | None = None):
    args = {"goal": goal or task, "task": task}
    if thread_id:
        args["thread_id"] = thread_id
    return ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="route-1",
                        name="DispatchWorker",
                        arguments=json.dumps(args, ensure_ascii=False),
                    )
                ],
                stop_reason="tool_calls",
            ),
            LLMResponse(content="routed", stop_reason="end_turn", usage=Usage(3, 2)),
        ],
        model="router-mini",
    )


def _service(tmp_path, *, router_llm, worker_llm, config=None, ledger=None):
    return SupervisorService(
        workspace_root=tmp_path,
        llm=worker_llm,
        config=config or AsterwyndConfig(supervisor=SupervisorConfig(enabled=True)),
        cost_ledger=ledger or CostLedger(),
        router_llm=router_llm,
        worker_llm=worker_llm,
    )


class _GatedWorkerLLM(ScriptedLLM):
    def __init__(self, responses):
        super().__init__(responses, model="worker-model")
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        if self._first:
            self._first = False
            self.started.set()
            await self.gate.wait()
        return await super().chat(messages, tools, model)


class _SlowLLM:
    def __init__(self):
        self.calls = 0

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.calls += 1
        await asyncio.sleep(5)
        return LLMResponse(content="late", stop_reason="end_turn")


@pytest.mark.asyncio
async def test_demo_slow_path_dispatch_worker_thread_summary_trace_and_result_ref(tmp_path):
    """Demo: 修 test_x -> Router creates Thread -> 1 Worker runs -> summary<=100 + trace."""
    sample = tmp_path / "sample.txt"
    sample.write_text("line-one\nline-two\n", encoding="utf-8")
    long_summary = "RESULT " + ("A" * 400) + " TAIL_SECRET"
    router_llm = _router_llm_thread("修 test_x", goal="修 test_x")
    worker_llm = ScriptedLLM(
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
                usage=Usage(10, 5),
            ),
            LLMResponse(
                content=long_summary,
                stop_reason="end_turn",
                usage=Usage(20, 10),
            ),
        ],
        model="worker-model",
    )
    ledger = CostLedger()
    service = _service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm, ledger=ledger
    )
    bot = service.create_bot(name="main", persona="personal assistant", system_prompt="be brief")

    result = await service.send_message(bot.id, "修 test_x", source="user")
    assert result["route"] == "router"
    assert result["status"] == "routed"
    thread_id = result["thread_id"]
    assert thread_id
    dispatched = result["dispatched"]
    run_id = dispatched["run_id"]
    subagent_id = dispatched["subagent_id"]

    waited = await service.wait_for_thread(thread_id, timeout_s=5)
    assert waited["status"] == "completed"
    assert waited["thread"]["goal"] == "修 test_x"

    # Worker actually ran in the project with build tools (not Router's 9-tool read-only set)
    worker_tools = {t["function"]["name"] for t in worker_llm.calls[0].tools}
    assert {"Read", "Edit", "Write"} <= worker_tools
    router_tools = {t["function"]["name"] for t in router_llm.calls[0].tools}
    assert "DispatchWorker" in router_tools and "Read" not in router_tools
    assert service.subagent_manager._sessions[subagent_id].mode is AgentMode.BUILD

    # Thread log: user entry + bounded worker summary + trace link (not full result)
    entries = service.threads.entries(thread_id)
    assert entries[0].text == "修 test_x"
    worker_entries = [e for e in entries if e.speaker == f"worker:{subagent_id}"]
    assert len(worker_entries) == 1
    entry_text = worker_entries[0].text
    assert entry_text.startswith("[completed] ")
    assert f".asterwynd/traces/{run_id}.json" in entry_text
    summary_part = entry_text.split("] ", 1)[1].split(" | trace:", 1)[0]
    assert len(summary_part) <= 100
    assert "TAIL_SECRET" not in entry_text
    assert long_summary not in entry_text

    # Trace file: replayable run_started -> user_message -> tool_call/tool_result -> completion
    trace_path = tmp_path / ".asterwynd" / "traces" / f"{run_id}.json"
    assert trace_path.is_file()
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    step_types = [s["type"] for s in trace["steps"]]
    assert step_types[0] == "run_started"
    assert step_types[1] == "user_message"
    assert "tool_call" in step_types and "tool_result" in step_types
    assert step_types[-1] == "completion"
    assert trace["steps"][-1]["data"]["status"] == "completed"
    assert trace["run_id"] == run_id

    # result_ref holds the full result; ReadArtifact can page it.
    meta = service.threads.get_thread(thread_id)
    result_ref = meta.worker["result_refs"][0]
    assert result_ref.startswith("artifact://agent/worker-")
    artifact = service.read_artifact(result_ref, offset=0, limit=10000)
    assert artifact["content"] == long_summary
    assert meta.budget["used"] == {"tokens": 45, "runs": 1}
    assert meta.worker["run_ids"] == [run_id]
    assert meta.worker["trace_refs"] == [f".asterwynd/traces/{run_id}.json"]

    # S1 ledger: worker and router calls are recorded on the shared ledger.
    session_ids = {e["session_id"] for e in ledger._entries}
    assert subagent_id in session_ids
    assert f"router:{bot.id}" in session_ids
    assert not list(tmp_path.rglob("router_state.json"))


@pytest.mark.asyncio
async def test_fast_path_second_message_and_rule_route_skip_router(tmp_path):
    router_llm = _router_llm_thread("first task")
    worker_llm = ScriptedLLM(
        [
            LLMResponse(content="first done", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(content="second done", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(content="third done", stop_reason="end_turn", usage=Usage(5, 2)),
        ],
        model="worker-model",
    )
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")

    first = await service.send_message(bot.id, "first task")
    thread_id = first["thread_id"]
    await service.wait_for_thread(thread_id, timeout_s=5)
    assert router_llm.call_count == 2  # Router loop: tool call + final response

    second = await service.send_message(bot.id, "second task", thread_id=thread_id)
    assert second["route"] == "fast"
    assert second["thread_id"] == thread_id
    await service.wait_for_thread(thread_id, timeout_s=5)
    assert router_llm.call_count == 2  # Fast Path made zero Router LLM calls

    third = await service.send_message(bot.id, f"/thread {thread_id} third task")
    assert third["route"] == "fast"
    assert third["thread_id"] == thread_id
    await service.wait_for_thread(thread_id, timeout_s=5)
    assert router_llm.call_count == 2

    meta = service.threads.get_thread(thread_id)
    assert len(meta.worker["run_ids"]) == 3
    entries = service.threads.entries(thread_id)
    texts = [e.text for e in entries]
    assert "second task" in texts and "third task" in texts
    assert sum(1 for t in texts if t.startswith("[completed] second done")) == 1
    assert sum(1 for t in texts if t.startswith("[completed] third done")) == 1


@pytest.mark.asyncio
async def test_same_bot_fast_path_busy_worker_end_turn_promotes_inbox(tmp_path):
    """Regression (S2 review HIGH): end_turn + busy inbox must not lose the message."""
    router_llm = ScriptedLLM([], model="router-unused")
    worker_llm = _GatedWorkerLLM(
        [
            LLMResponse(content="first done", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(content="finished with inbox", stop_reason="end_turn", usage=Usage(5, 2)),
        ]
    )
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="concurrent thread")

    first = await service.send_message(bot.id, "first long task", thread_id=thread.id)
    assert first["route"] == "fast"
    await asyncio.wait_for(worker_llm.started.wait(), timeout=3)

    queued = await service.send_message(
        bot.id, "follow up while busy", thread_id=thread.id
    )
    assert queued["status"] == "inbox_queued"
    assert queued["queued"] is True
    assert queued["inbox_position"] == 1
    assert service.subagent_manager.inbox_size(first["subagent_id"]) == 1

    worker_llm.gate.set()
    waited = await service.wait_for_thread(thread.id, timeout_s=5)
    assert waited["status"] == "completed"
    assert service.subagent_manager.inbox_size(first["subagent_id"]) == 0
    assert router_llm.call_count == 0  # Fast Path thread hit never calls Router

    assert worker_llm.call_count == 2
    second_call = worker_llm.calls[1].messages
    injected = [m for m in second_call if m.role == "user" and m.source == "inbox"]
    assert [m.content for m in injected] == ["follow up while busy"]
    entries = service.threads.entries(thread.id)
    texts = [e.text for e in entries]
    assert "first long task" in texts and "follow up while busy" in texts
    assert any(t.startswith("[completed] first done") for t in texts)
    assert any(t.startswith("[completed] finished with inbox") for t in texts)
    meta = service.threads.get_thread(thread.id)
    assert len(meta.worker["run_ids"]) == 2
    assert len(meta.worker["trace_refs"]) == 2
    assert meta.budget["used"]["runs"] == 2


@pytest.mark.asyncio
async def test_dedupe_actor_suppression_and_restart_persistence(tmp_path):
    router_llm = _router_llm_thread("fix x")
    worker_llm = ScriptedLLM(
        [LLMResponse(content="fixed x", stop_reason="end_turn", usage=Usage(6, 2))],
        model="worker-model",
    )
    service = _service(tmp_path, router_llm=router_llm, worker_llm=worker_llm)
    bot = service.create_bot(name="main", persona="p1", system_prompt="s1")

    first = await service.send_message(
        bot.id, "fix x", source="trigger", dedupe_key="ci-77"
    )
    thread_id = first["thread_id"]
    await service.wait_for_thread(thread_id, timeout_s=5)
    worker_initial = [m for m in worker_llm.calls[0].messages if m.role == "user"][0]
    assert worker_initial.source == "trigger"
    run_id = service.threads.get_thread(thread_id).worker["run_id"]
    calls_before = (router_llm.call_count, worker_llm.call_count)

    dup = await service.send_message(
        bot.id, "fix x again", source="trigger", dedupe_key="ci-77"
    )
    assert dup["status"] == "duplicate"
    assert dup["deduplicated"] is True
    assert dup["thread_id"] == thread_id
    assert (router_llm.call_count, worker_llm.call_count) == calls_before

    suppressed = await service.send_message(
        bot.id, "self generated event", actor_run_id=run_id
    )
    assert suppressed["status"] == "suppressed"
    assert suppressed["reason"] == "actor_self_stimulus"
    assert (router_llm.call_count, worker_llm.call_count) == calls_before

    # Restart: new service instance over the same workspace.
    router_llm2 = ScriptedLLM([], model="router-mini")
    worker_llm2 = ScriptedLLM(
        [LLMResponse(content="second after restart", stop_reason="end_turn", usage=Usage(3, 1))],
        model="worker-model",
    )
    service2 = _service(tmp_path, router_llm=router_llm2, worker_llm=worker_llm2)
    bot2 = service2.get_bot(bot.id)
    assert bot2 is not None and bot2.name == "main" and bot2.persona == "p1"
    assert service2.threads.get_thread(thread_id).goal == "fix x"
    log_before = [e.text for e in service2.threads.entries(thread_id)]

    dup2 = await service2.send_message(
        bot.id, "fix x 3", source="trigger", dedupe_key="ci-77"
    )
    assert dup2["status"] == "duplicate"
    assert router_llm2.call_count == 0

    follow = await service2.send_message(
        bot.id, "follow up after restart", thread_id=thread_id
    )
    assert follow["route"] == "fast"
    await service2.wait_for_thread(thread_id, timeout_s=5)
    assert worker_llm2.call_count == 1
    meta2 = service2.threads.get_thread(thread_id)
    assert len(meta2.worker["run_ids"]) == 2
    texts = [e.text for e in service2.threads.entries(thread_id)]
    assert texts[: len(log_before)] == log_before
    assert "follow up after restart" in texts
    assert any(t.startswith("[completed] second after restart") for t in texts)


@pytest.mark.asyncio
async def test_worker_cancel_timeout_and_failure_write_thread_and_trace(tmp_path):
    # Cancel
    router_cancel = ScriptedLLM([], model="r")
    cancel_llm = _GatedWorkerLLM([])
    service = _service(tmp_path, router_llm=router_cancel, worker_llm=cancel_llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="cancel")
    started = await service.send_message(bot.id, "long task", thread_id=thread.id)
    await asyncio.wait_for(cancel_llm.started.wait(), timeout=3)
    cancelled = await service.cancel_run(thread_id=thread.id)
    assert cancelled["status"] == "cancelled"
    assert cancelled["run_id"] == started["run_id"]
    entries = service.threads.entries(thread.id)
    assert any(e.text.startswith("[cancelled]") for e in entries)
    trace = json.loads(
        (tmp_path / ".asterwynd" / "traces" / f"{started['run_id']}.json").read_text(
            encoding="utf-8"
        )
    )
    assert trace["steps"][-1]["data"]["status"] == "cancelled"

    # Failure
    fail_llm = ScriptedLLM([RuntimeError("provider exploded")], model="worker-model")
    service_fail = _service(
        tmp_path, router_llm=ScriptedLLM([], model="r2"), worker_llm=fail_llm
    )
    bot_fail = service_fail.create_bot(name="fail-bot")
    thread_fail = service_fail.threads.create_thread(bot_fail.id, goal="fail")
    failed = await service_fail.send_message(bot_fail.id, "break", thread_id=thread_fail.id)
    await service_fail.wait_for_thread(thread_fail.id, timeout_s=5)
    fail_entries = service_fail.threads.entries(thread_fail.id)
    failed_entries = [e for e in fail_entries if e.speaker and e.speaker.startswith("worker:")]
    assert failed_entries and failed_entries[0].text.startswith("[failed]")
    assert "provider exploded" in failed_entries[0].text
    fail_trace = json.loads(
        (tmp_path / ".asterwynd" / "traces" / f"{failed['run_id']}.json").read_text(
            encoding="utf-8"
        )
    )
    assert fail_trace["steps"][-1]["data"]["status"] == "failed"

    # Timeout (run max_time_s expired)
    slow = _SlowLLM()
    service_timeout = _service(
        tmp_path, router_llm=ScriptedLLM([], model="r3"), worker_llm=slow
    )
    bot_t = service_timeout.create_bot(name="timeout-bot")
    thread_t = service_timeout.threads.create_thread(bot_t.id, goal="timeout")
    timed = await service_timeout.send_message(
        bot_t.id, "very slow", thread_id=thread_t.id, timeout_s=0.05
    )
    assert timed["status"] == "running"
    waited = await service_timeout.wait_for_thread(thread_t.id, timeout_s=5)
    assert waited["status"] == "budget_exceeded"
    timeout_entries = service_timeout.threads.entries(thread_t.id)
    worker_timeout = [
        e for e in timeout_entries if e.speaker and e.speaker.startswith("worker:")
    ]
    assert worker_timeout and worker_timeout[0].text.startswith("[budget_exceeded]")


@pytest.mark.asyncio
async def test_worker_dispatch_respects_daily_budget_gate(tmp_path):
    ledger = CostLedger(daily_usd_limit=0.5)
    ledger.record("gpt-4o", 1_000_000, 0, session_id="seed", phase="building")
    assert ledger.daily_cost_usd() >= 2.5
    worker_llm = ScriptedLLM(
        [LLMResponse(content="must not run", stop_reason="end_turn")],
        model="worker-model",
    )
    service = _service(
        tmp_path,
        router_llm=ScriptedLLM([], model="router"),
        worker_llm=worker_llm,
        ledger=ledger,
        config=AsterwyndConfig(
            supervisor=SupervisorConfig(enabled=True),
            cost_budget=CostBudgetConfig(daily_usd=0.5),
        ),
    )
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="budget")
    result = await service.send_message(bot.id, "do work", thread_id=thread.id)
    assert result["status"] == "budget_exceeded"
    assert result["reason"]["reason"] == "daily_usd_budget_exceeded"
    assert "daily USD budget exceeded" in result["reason"]["message"]
    assert worker_llm.call_count == 0
    assert service.threads.get_thread(thread.id).worker["subagent_id"] is None
    assert service.subagent_manager._sessions == {}
    entries = service.threads.entries(thread.id)
    assert any(e.kind == "system" and "budget_exceeded" in e.text for e in entries)


@pytest.mark.asyncio
async def test_steer_worker_tool_queues_to_active_inbox(tmp_path):
    llm = _GatedWorkerLLM(
        [
            LLMResponse(content="part done", stop_reason="end_turn", usage=Usage(2, 1)),
            LLMResponse(content="steered done", stop_reason="end_turn", usage=Usage(2, 1)),
        ]
    )
    service = _service(tmp_path, router_llm=ScriptedLLM([], model="r"), worker_llm=llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="steer")
    first = await service.send_message(bot.id, "start", thread_id=thread.id)
    await asyncio.wait_for(llm.started.wait(), timeout=3)
    steered = service.steer_worker(thread_id=thread.id, message="change approach")
    assert steered["status"] == "steered"
    assert steered["inbox_position"] == 1
    llm.gate.set()
    waited = await service.wait_for_thread(thread.id, timeout_s=5)
    assert waited["status"] == "completed"
    assert llm.call_count == 2
    injected = [
        m for m in llm.calls[1].messages if m.role == "user" and m.source == "inbox"
    ]
    assert [m.content for m in injected] == ["change approach"]
    texts = [e.text for e in service.threads.entries(thread.id)]
    assert any(t.startswith("[completed] part done") for t in texts)
    assert any(t.startswith("[completed] steered done") for t in texts)


def test_supervisor_reuses_standard_subagent_licenses(tmp_path):
    service = _service(
        tmp_path,
        router_llm=ScriptedLLM(model="r"),
        worker_llm=ScriptedLLM(model="w"),
    )
    assert service.subagent_manager.max_active == 5
    assert service.subagent_manager.max_queued_runs == 20
    assert service.subagent_manager.max_depth == 3
    assert service.subagent_manager.worker_inbox_enabled is True
    assert service.subagent_manager.worker_inbox_max_size == 20


@pytest.mark.asyncio
async def test_slow_path_router_respects_daily_budget_gate(tmp_path):
    ledger = CostLedger(daily_usd_limit=0.5)
    ledger.record("gpt-4o", 1_000_000, 0, session_id="seed", phase="building")
    router_llm = ScriptedLLM([], model="router-mini")
    worker_llm = ScriptedLLM(
        [LLMResponse(content="must not run", stop_reason="end_turn")],
        model="worker-model",
    )
    service = _service(
        tmp_path,
        router_llm=router_llm,
        worker_llm=worker_llm,
        ledger=ledger,
        config=AsterwyndConfig(
            supervisor=SupervisorConfig(enabled=True),
            cost_budget=CostBudgetConfig(daily_usd=0.5),
        ),
    )
    bot = service.create_bot(name="main")
    result = await service.send_message(bot.id, "free-form task")
    assert result["status"] == "budget_exceeded"
    assert result["reason"]["reason"] == "daily_usd_budget_exceeded"
    assert router_llm.call_count == 0
    assert worker_llm.call_count == 0
