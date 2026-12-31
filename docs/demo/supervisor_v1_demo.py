#!/usr/bin/env python3
"""Deterministic Personal Agent v1 (Supervisor S0–S3) end-to-end demo.

Runs in one process against a fresh temporary workspace with scripted LLM
stubs (no network / no API key). It exercises the same seams as the
supervisor test suite and prints structured evidence lines for the docs:

1. Bot persistent identity + home memory (SaveMemory -> memory dir -> restart injection)
2. Bot-level persistent session with concurrent multi-message burst (serialized, ordered, no loss)
3. RoomLog-backed Thread + per-request read_only Router (9 tools) + Slow Path -> Worker
   + busy Worker inbox iteration-top drain -> <=100-char summary + trace + result_ref
4. Read-only FS Trigger (Fast Path + rule mapping) -> Worker Write -> self-write suppression evidence
5. S1 CostLedger UTC ts / unattributed / daily cost + over-budget rejection before provider call

Run:
    uv run python docs/demo/supervisor_v1_demo.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.config import (  # noqa: E402
    AsterwyndConfig,
    CostBudgetConfig,
    SupervisorConfig,
    TriggerRuleConfig,
    TriggerSourceConfig,
    TriggersConfig,
)
from agent.cost_tracker import CostLedger  # noqa: E402
from agent.llm import LLMResponse, ToolCallDelta, Usage  # noqa: E402
from agent.session import SessionStore  # noqa: E402
from agent.supervisor.service import SupervisorService  # noqa: E402
from agent.triggers.runtime import TriggerRuntime  # noqa: E402
from agent.triggers.store import TriggerStateStore  # noqa: E402
from tests.support.llm_harness import ScriptedLLM  # noqa: E402

MODEL = "gpt-4o-mini"
LONG_SUMMARY = "RESULT: fixed test_x; " + ("A" * 160) + " TAIL_SECRET"


def emit(stage: str, **payload) -> None:
    print(f"[{stage}] " + json.dumps(payload, ensure_ascii=False, default=str))


class _DemoBotLLM:
    """Gated Bot LLM for the concurrent-burst stage; replies from latest user text."""

    def __init__(self) -> None:
        self.model = MODEL
        self.calls: list[list] = []
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.calls.append(list(messages))
        if self._first:
            self._first = False
            self.started.set()
            await self.gate.wait()
        user_text = next(
            (
                str(m.content)
                for m in reversed(messages)
                if m.role == "user" and not str(m.content).startswith("[Session resumed")
            ),
            "",
        )
        return LLMResponse(
            content=f"reply({user_text})",
            stop_reason="end_turn",
            usage=Usage(2, 1),
        )


class _GatedWorkerLLM(ScriptedLLM):
    """Scripted Worker LLM whose first call blocks until ``gate`` is opened."""

    def __init__(self, responses):
        super().__init__(responses, model=MODEL)
        self.first_started = asyncio.Event()
        self.gate = asyncio.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        if self._first:
            self._first = False
            self.first_started.set()
            await self.gate.wait()
        return await super().chat(messages, tools, model)


def _make_service(
    workspace: Path,
    *,
    llm,
    router_llm,
    worker_llm,
    config: AsterwyndConfig | None = None,
    ledger: CostLedger | None = None,
) -> SupervisorService:
    return SupervisorService(
        workspace_root=workspace,
        llm=llm,
        config=config or AsterwyndConfig(supervisor=SupervisorConfig(enabled=True)),
        cost_ledger=ledger or CostLedger(),
        router_llm=router_llm,
        worker_llm=worker_llm,
    )


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="asterwynd-supervisor-v1-demo-") as tmp:
        workspace = Path(tmp)
        (workspace / "sample.txt").write_text("line-one\nline-two\n", encoding="utf-8")
        ledger = CostLedger()

        # ------------------------------------------------------------------
        # 1. Bot identity + home memory (SaveMemory) + restart persistence
        # ------------------------------------------------------------------
        bot_llm_1 = ScriptedLLM(
            [
                LLMResponse(
                    content=None,
                    tool_calls=[
                        ToolCallDelta(
                            id="mem-1",
                            name="SaveMemory",
                            arguments=json.dumps(
                                {
                                    "type": "user",
                                    "name": "answer-style",
                                    "description": "User prefers concise answers",
                                    "body": "User prefers concise answers with code examples.",
                                }
                            ),
                        )
                    ],
                    stop_reason="tool_calls",
                    usage=Usage(10, 5),
                ),
                LLMResponse(content="noted", stop_reason="end_turn", usage=Usage(5, 3)),
            ],
            model=MODEL,
        )
        router_llm = ScriptedLLM(
            [
                LLMResponse(
                    content=None,
                    tool_calls=[
                        ToolCallDelta(
                            id="route-1",
                            name="DispatchWorker",
                            arguments=json.dumps(
                                {"goal": "修 test_x", "task": "修 test_x"},
                                ensure_ascii=False,
                            ),
                        )
                    ],
                    stop_reason="tool_calls",
                    usage=Usage(10, 5),
                ),
                LLMResponse(content="routed", stop_reason="end_turn", usage=Usage(3, 2)),
            ],
            model=MODEL,
        )
        worker_llm = _GatedWorkerLLM(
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
                LLMResponse(content=LONG_SUMMARY, stop_reason="end_turn", usage=Usage(20, 10)),
                LLMResponse(
                    content=None,
                    tool_calls=[
                        ToolCallDelta(
                            id="write-1",
                            name="Write",
                            arguments=json.dumps(
                                {
                                    "path": "docs/generated.md",
                                    "content": "agent generated doc",
                                }
                            ),
                        )
                    ],
                    stop_reason="tool_calls",
                    usage=Usage(5, 2),
                ),
                LLMResponse(content="wrote generated doc", stop_reason="end_turn", usage=Usage(5, 2)),
                LLMResponse(
                    content="handled external change",
                    stop_reason="end_turn",
                    usage=Usage(5, 2),
                ),
            ]
        )
        service = _make_service(
            workspace,
            llm=bot_llm_1,
            router_llm=router_llm,
            worker_llm=worker_llm,
            ledger=ledger,
        )
        bot = service.create_bot(
            name="Aster",
            persona="concise personal assistant",
            system_prompt="Remember user preferences.",
        )
        await service.bot_chat(bot.id, "remember my answer style")
        memory_dir = workspace / ".asterwynd" / "supervisor" / "bots" / bot.id / "memory"
        assert (memory_dir / "answer-style.md").is_file()
        emit(
            "1-bot-identity-memory",
            bot_id=bot.id,
            session_id=f"bot-{bot.id}",
            memory_file=(memory_dir / "answer-style.md").relative_to(workspace).as_posix(),
            bot_record=(workspace / ".asterwynd" / "supervisor" / "bots" / f"{bot.id}.json").is_file(),
        )

        # ------------------------------------------------------------------
        # 2. Restart (new service) + Bot session burst (serialized, ordered)
        # ------------------------------------------------------------------
        bot_llm_2 = _DemoBotLLM()
        service2 = _make_service(
            workspace,
            llm=bot_llm_2,
            router_llm=router_llm,
            worker_llm=worker_llm,
            ledger=ledger,
        )
        loaded_bot = service2.get_bot(bot.id)
        assert loaded_bot is not None and loaded_bot.name == "Aster"

        first_task = asyncio.create_task(service2.bot_chat(bot.id, "what is my style?"))
        await asyncio.wait_for(bot_llm_2.started.wait(), timeout=3)
        second_task = asyncio.create_task(service2.bot_chat(bot.id, "burst-2"))
        third_task = asyncio.create_task(service2.bot_chat(bot.id, "burst-3"))
        await asyncio.sleep(0.05)
        assert len(bot_llm_2.calls) == 1  # per-Bot lock serializes concurrent chats
        bot_llm_2.gate.set()
        first_reply, second_reply, third_reply = await asyncio.gather(
            first_task, second_task, third_task
        )
        assert len(bot_llm_2.calls) == 3
        system_blocks = bot_llm_2.calls[0][0].content
        system_prompt = (
            "\n".join(block.text for block in system_blocks)
            if isinstance(system_blocks, list)
            else str(system_blocks)
        )
        assert "## Bot Identity" in system_prompt
        assert "## Bot Memory" in system_prompt
        assert "answer-style" in system_prompt or "concise" in system_prompt
        snapshot = SessionStore(first_reply["session_dir"]).load(first_reply["session_id"])
        assert snapshot is not None
        user_contents = [
            m.content
            for m in snapshot.messages
            if m.role == "user" and not str(m.content).startswith("[Session resumed")
        ]
        assert user_contents[-3:] == ["what is my style?", "burst-2", "burst-3"]
        assert first_reply["content"] == "reply(what is my style?)"
        assert second_reply["content"] == "reply(burst-2)"
        assert third_reply["content"] == "reply(burst-3)"
        emit(
            "2-bot-session-burst",
            restart_bot_persisted=loaded_bot.name,
            bot_session_id=first_reply["session_id"],
            ordered_users=user_contents[-3:],
            replies=[first_reply["content"], second_reply["content"], third_reply["content"]],
            llm_calls=len(bot_llm_2.calls),
            memory_injected="## Bot Memory" in system_prompt,
        )

        # ------------------------------------------------------------------
        # 3. Thread RoomLog + Slow Path Router (read_only 9 tools) + Worker
        #    inbox drain + <=100 summary + trace + result_ref
        # ------------------------------------------------------------------
        first = await service2.send_message(bot.id, "修 test_x", source="user", wait=False)
        assert first["route"] == "router"
        thread_id = first["thread_id"]
        assert thread_id
        await asyncio.wait_for(worker_llm.first_started.wait(), timeout=3)
        second = await service2.send_message(
            bot.id,
            "追加：检查边界情况",
            thread_id=thread_id,
            wait=False,
        )
        assert second["route"] == "fast"
        assert second["status"] == "inbox_queued" and second["queued"] is True
        assert router_llm.call_count == 2  # Fast Path made zero extra Router calls
        worker_llm.gate.set()
        waited = await service2.wait_for_thread(thread_id, timeout_s=5)
        assert waited["status"] == "completed"
        assert worker_llm.call_count == 2

        router_tools = sorted(
            tool["function"]["name"] for tool in router_llm.calls[0].tools
        )
        expected_router_tools = [
            "AskUser",
            "CancelRun",
            "DispatchWorker",
            "GetWorkflow",
            "ListThreads",
            "ReadArtifact",
            "ReadThread",
            "SteerWorker",
            "UpdateThread",
        ]
        assert router_tools == expected_router_tools
        assert not ({"Bash", "Edit", "Write"} & set(router_tools))
        assert not list(workspace.rglob("router_state.json"))
        worker_tools = {tool["function"]["name"] for tool in worker_llm.calls[0].tools}
        assert {"Read", "Edit", "Write"} <= worker_tools
        second_worker_messages = worker_llm.calls[1].messages
        inbox_messages = [
            m
            for m in second_worker_messages
            if m.role == "user" and m.source == "inbox"
        ]
        assert [m.content for m in inbox_messages] == ["追加：检查边界情况"]
        assistant_idx = next(
            i for i, m in enumerate(second_worker_messages)
            if m.role == "assistant" and m.tool_calls
        )
        assert second_worker_messages[assistant_idx + 1].role == "tool"
        assert (
            second_worker_messages[assistant_idx + 1].tool_call_id
            == second_worker_messages[assistant_idx].tool_calls[0].id
        )

        entries = service2.threads.entries(thread_id)
        entry_dicts = [entry.to_dict() for entry in entries]
        trigger_or_user = [e for e in entries if e.kind == "user"]
        assert [e.text for e in trigger_or_user] == ["修 test_x", "追加：检查边界情况"]
        worker_entries = [
            e for e in entries if (e.speaker or "").startswith("worker:")
        ]
        assert len(worker_entries) == 1
        summary_entry = worker_entries[0]
        assert summary_entry.text.startswith("[completed] ")
        summary_part = summary_entry.text.split("] ", 1)[1].split(" | trace:", 1)[0]
        assert len(summary_part) <= 100 and "TAIL_SECRET" not in summary_entry.text
        meta = service2.threads.get_thread(thread_id)
        assert meta is not None
        trace_ref = meta.worker["trace_refs"][0]
        trace_path = workspace / trace_ref
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        step_types = [step["type"] for step in trace["steps"]]
        assert step_types[0] == "run_started"
        assert step_types[1] == "user_message"
        assert step_types[-1] == "completion"
        assert trace["steps"][-1]["data"]["status"] == "completed"
        result_ref = meta.worker["result_refs"][0]
        artifact = service2.read_artifact(
            result_ref, offset=0, limit=10000, bot_id=bot.id
        )
        assert artifact["content"] == LONG_SUMMARY
        injection = service2.threads.build_injection(thread_id, f"bot:{bot.id}")
        assert set(injection) >= {"rendered", "current", "earlier"}
        emit(
            "3-thread-router-worker-inbox",
            thread_id=thread_id,
            router_tool_count=len(router_tools),
            router_tools=router_tools,
            router_llm_calls=router_llm.call_count,
            fast_path_second=second["route"],
            inbox_status=second["status"],
            inbox_position=second.get("inbox_position"),
            inbox_message_source=inbox_messages[0].source,
            worker_tool_count=len(worker_tools),
            worker_core_tools=sorted(worker_tools & {"Read", "Edit", "Write", "Bash"}),
            worker_licenses={
                "max_active": service2.subagent_manager.max_active,
                "max_queued_runs": service2.subagent_manager.max_queued_runs,
                "max_depth": service2.subagent_manager.max_depth,
                "worker_inbox_enabled": service2.subagent_manager.worker_inbox_enabled,
            },
            thread_entries=[
                {"seq": d["seq"], "speaker": d["speaker"], "kind": d["kind"]}
                for d in entry_dicts
            ],
            thread_metadata={
                "goal": meta.goal,
                "gate": meta.gate,
                "status": meta.status,
                "dedupe_key": meta.dedupe_key,
                "budget_used": meta.budget.get("used"),
                "worker_runs": len(meta.worker["run_ids"]),
                "roomlog_roundstart_injection_ok": True,
            },
            worker_summary=summary_entry.text,
            trace_ref=trace_ref,
            trace_steps=step_types,
            result_ref=result_ref,
            artifact_chars=len(artifact["content"]),
        )

        # ------------------------------------------------------------------
        # 4. S3 read-only FS Trigger: Fast Path + rule mapping, Worker Write,
        #    then self-write suppression on next poll
        # ------------------------------------------------------------------
        docs = workspace / "docs"
        docs.mkdir()
        watched = docs / "input.md"
        watched.write_text("input v1", encoding="utf-8")
        trigger_config = TriggersConfig(
            enabled=True,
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
                    thread_id=thread_id,
                ),
            ),
        )
        runtime = TriggerRuntime(service2, config=trigger_config)
        baseline = await runtime.run_once(now=1000, wait=True, timeout_s=5)
        assert baseline["polled"] == 0 and baseline["dispatched"] == 0

        watched.write_text("input v2", encoding="utf-8")
        fs_first = await runtime.run_once(now=1001, wait=True, timeout_s=5)
        assert fs_first["counts"]["fast"] == 1
        assert fs_first["results"][0]["route_decision"] == "fast"
        assert fs_first["results"][0]["route"] == "fast"
        assert fs_first["results"][0]["waited_status"] == "completed"
        trigger_run_id = fs_first["results"][0]["run_id"]
        assert trigger_run_id
        assert (docs / "generated.md").read_text(encoding="utf-8") == "agent generated doc"
        assert worker_llm.call_count == 4
        assert router_llm.call_count == 2
        trigger_worker_initial = [
            m for m in worker_llm.calls[2].messages if m.role == "user"
        ][-1]
        assert trigger_worker_initial.source == "trigger"
        assert trigger_worker_initial.content == "文件变化 modified: docs/input.md"

        self_write = await runtime.run_once(now=1002, wait=True, timeout_s=5)
        assert self_write["dispatched"] == 0
        assert self_write["counts"]["self_write_suppressed"] == 1
        suppressed_record = self_write["suppressed"][0]
        assert suppressed_record["summary"] == "self_write_suppressed"
        assert suppressed_record["actor_run_id"] == trigger_run_id
        assert suppressed_record["evidence"]["path"] == "docs/generated.md"
        assert suppressed_record["evidence"]["op"] == "created"
        assert suppressed_record["evidence"]["tool"] == "Write"
        assert worker_llm.call_count == 4  # no self-triggered Worker run

        (docs / "generated.md").write_text("external edit", encoding="utf-8")
        fs_external = await runtime.run_once(now=1003, wait=True, timeout_s=5)
        assert fs_external["counts"]["fast"] == 1
        assert fs_external["results"][0]["waited_status"] == "completed"
        assert worker_llm.call_count == 5
        evidence = TriggerStateStore(workspace).read_evidence()
        routed_evidence = [
            e for e in evidence
            if e.get("source") == "fs" and e.get("summary") == "routed"
        ]
        suppressed_evidence = [
            e for e in evidence if e.get("summary") == "self_write_suppressed"
        ]
        assert len(routed_evidence) == 2
        assert len(suppressed_evidence) == 1
        assert suppressed_evidence[0]["actor_run_id"] == trigger_run_id
        emit(
            "4-s3-trigger-fs-self-write",
            baseline_polled=baseline["polled"],
            fs_event_route=fs_first["results"][0]["route"],
            fs_event_thread=fs_first["results"][0]["thread_id"],
            trigger_worker_run_id=trigger_run_id,
            self_write_suppressed=self_write["counts"]["self_write_suppressed"],
            self_write_evidence={
                "summary": suppressed_record["summary"],
                "actor_run_id": suppressed_record["actor_run_id"],
                "path": suppressed_record["evidence"]["path"],
                "op": suppressed_record["evidence"]["op"],
                "tool": suppressed_record["evidence"]["tool"],
            },
            external_retrigger_route=fs_external["results"][0]["route"],
            worker_llm_calls=worker_llm.call_count,
            router_llm_calls=router_llm.call_count,
            evidence_counts={
                "total": len(evidence),
                "fs_routed": len(routed_evidence),
                "self_write_suppressed": len(suppressed_evidence),
            },
            readonly_source=True,
            trigger_worker_message_source=trigger_worker_initial.source,
        )

        # ------------------------------------------------------------------
        # 5. S1 CostLedger ts/unattributed/daily + daily budget rejection
        # ------------------------------------------------------------------
        entries_all = ledger._entries
        assert entries_all and all("ts" in entry for entry in entries_all)
        daily_cost = ledger.daily_cost_usd()
        bill = ledger.bill()
        assert daily_cost > 0
        assert bill["unattributed"]["tokens"] > 0
        sessions_recorded = sorted(bill["by_session"])
        budget_config = AsterwyndConfig(
            supervisor=SupervisorConfig(enabled=True),
            cost_budget=CostBudgetConfig(daily_usd=0.5),
        )
        budget_ledger = CostLedger(daily_usd_limit=0.5)
        budget_ledger.record("gpt-4o", 1_000_000, 0, session_id="seed", phase="building")
        budget_llm = ScriptedLLM(
            [LLMResponse(content="must not run", stop_reason="end_turn")], model=MODEL
        )
        budget_service = _make_service(
            workspace,
            llm=budget_llm,
            router_llm=budget_llm,
            worker_llm=budget_llm,
            config=budget_config,
            ledger=budget_ledger,
        )
        budget_bot = budget_service.create_bot(name="BudgetBot")
        budget_thread = budget_service.threads.create_thread(
            budget_bot.id, goal="over budget"
        )
        denied = await budget_service.send_message(
            budget_bot.id, "do work", thread_id=budget_thread.id
        )
        assert denied["status"] == "budget_exceeded"
        assert denied["reason"]["reason"] == "daily_usd_budget_exceeded"
        assert budget_llm.call_count == 0
        emit(
            "5-s1-cost-daily-budget",
            ledger_entries=len(entries_all),
            all_entries_have_utc_ts=all(str(e["ts"]).endswith("+00:00") for e in entries_all),
            daily_cost_usd=round(daily_cost, 8),
            daily_budget_snapshot=ledger.daily_budget_snapshot(),
            unattributed_tokens=bill["unattributed"]["tokens"],
            sessions_recorded=len(sessions_recorded),
            budget_denied_status=denied["status"],
            budget_denied_reason=denied["reason"]["reason"],
            budget_denied_provider_calls=budget_llm.call_count,
        )

        emit(
            "DEMO-PASS",
            chain=[
                "bot-identity-memory",
                "bot-session-burst",
                "thread-roomlog",
                "slow-router-readonly-9-tools",
                "worker-inbox-iteration-top",
                "summary<=100+trace+result_ref",
                "cost-ledger-ts-unattributed+daily-budget",
                "readonly-fs-trigger+self-write-suppression",
            ],
        )


if __name__ == "__main__":
    asyncio.run(main())
