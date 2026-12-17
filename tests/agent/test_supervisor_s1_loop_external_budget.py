"""S1 review fixes: loop-external LLM calls use budget preflight/reserve/record."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent.config import AsterwyndConfig
from agent.context.summarizer import LLMSummarizer
from agent.cost_tracker import CostLedger
from agent.llm import LLMResponse, Usage
from agent.memory.dedup import MemoryDedupJudge
from agent.memory.manager import MemoryManager
from agent.memory.model import MemoryEntry, MemoryHit
from agent.message import Message
from agent.run_config import AgentMode
from agent.subagent.bus import MessageBus
from agent.subagent.context import reset_bus, set_bus
from agent.subagent.manager import SubAgentManager
from agent.subagent.scheduler import WorkflowScheduler
from agent.team.memory_review import LLMMemoryReviewer, MemoryReviewService
from agent.tools.builtin.subagents import PublishBusMessageTool
from agent.tools.factory import build_default_tool_registry
from agent.workspace_policy import WorkspacePolicy


def _clock() -> float:
    return datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc).timestamp()


class FakeLLM:
    model = "gpt-4o-mini"

    def __init__(self, content: str = "summary") -> None:
        self.content = content
        self.call_count = 0
        self.calls: list[dict] = []

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.call_count += 1
        self.calls.append({"messages": messages, "tools": tools, "model": model})
        return LLMResponse(
            content=self.content,
            stop_reason="end_turn",
            usage=Usage(input_tokens=100, output_tokens=50),
        )


def _exhausted_ledger() -> CostLedger:
    ledger = CostLedger(daily_usd_limit=0.01, now_fn=_clock)
    ledger.record("gpt-4o", 1_000_000, 0, session_id="seed", phase="building")
    return ledger


@pytest.mark.asyncio
async def test_llm_summarizer_records_usage_and_enforces_daily_budget() -> None:
    ledger = CostLedger()  # limit 0 still records usage
    llm = FakeLLM("## 已完成事项\n- ok")
    summarizer = LLMSummarizer(llm, cost_ledger=ledger)
    result = await summarizer.summarize([Message(role="user", content="hello")])
    assert result
    assert llm.call_count == 1
    entries = ledger._entries
    assert len(entries) == 1
    assert entries[0]["phase"] == "context_compaction"
    assert entries[0]["tool_name"] == "ContextSummarizer"
    assert entries[0]["session_id"] == "memory-compaction"

    exhausted = _exhausted_ledger()
    before = len(exhausted._entries)
    blocked_llm = FakeLLM()
    blocked = LLMSummarizer(blocked_llm, cost_ledger=exhausted)
    assert await blocked.summarize([Message(role="user", content="hello")]) == ""
    assert await blocked.merge("a", "b") is None
    assert await blocked.compress(["a"]) is None
    assert blocked_llm.call_count == 0
    assert len(exhausted._entries) == before
    assert exhausted.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_workflow_scheduler_summarizer_uses_manager_ledger() -> None:
    ledger = CostLedger()
    llm = FakeLLM("compressed")
    manager = SubAgentManager(
        llm=llm,
        config=AsterwyndConfig(),
        parent_mode=AgentMode.BUILD,
        workspace_policy=WorkspacePolicy(workspace_root=Path("/tmp")),
        cost_ledger=ledger,
    )
    scheduler = WorkflowScheduler(manager)
    summarizer = scheduler._build_summarizer()
    assert summarizer is not None
    assert summarizer._cost_ledger is ledger
    out = await summarizer.compress(["a", "b"], budget=10)
    assert out
    assert llm.call_count == 1
    entry = ledger._entries[-1]
    assert entry["phase"] == "workflow_aggregation"
    assert entry["tool_name"] == "WorkflowAggregator"


@pytest.mark.asyncio
async def test_publish_bus_message_summarizer_uses_budget_and_records() -> None:
    ledger = CostLedger()
    llm = FakeLLM("bus summary")
    manager = SubAgentManager(
        llm=llm,
        config=AsterwyndConfig(),
        parent_mode=AgentMode.BUILD,
        workspace_policy=WorkspacePolicy(workspace_root=Path("/tmp")),
        cost_ledger=ledger,
    )
    token = set_bus(MessageBus())
    try:
        out = json.loads(
            await PublishBusMessageTool(manager).execute(
                sender="w",
                topic="t",
                content="x" * 6000,
                max_tokens=100,
            )
        )
    finally:
        reset_bus(token)
    assert out["summary"]
    assert llm.call_count == 1
    entry = ledger._entries[-1]
    assert entry["phase"] == "bus_summarize"
    assert entry["tool_name"] == "SummarizeBus"

    exhausted = _exhausted_ledger()
    blocked_llm = FakeLLM()
    blocked_manager = SubAgentManager(
        llm=blocked_llm,
        config=AsterwyndConfig(),
        parent_mode=AgentMode.BUILD,
        workspace_policy=WorkspacePolicy(workspace_root=Path("/tmp")),
        cost_ledger=exhausted,
    )
    token = set_bus(MessageBus())
    try:
        blocked_out = json.loads(
            await PublishBusMessageTool(blocked_manager).execute(
                sender="w",
                topic="t",
                content="x" * 6000,
                max_tokens=100,
            )
        )
    finally:
        reset_bus(token)
    assert blocked_out["summary"]
    assert blocked_llm.call_count == 0
    assert exhausted.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_memory_review_and_dedup_use_budget_helper() -> None:
    ledger = CostLedger()
    llm = FakeLLM('[{"action":"add","name":"x","description":"d","body":"b"}]')
    seen: list[tuple] = []
    reviewer = LLMMemoryReviewer(
        llm,
        model="small-model",
        on_usage=lambda model, usage: seen.append((model, usage)),
        cost_ledger=ledger,
    )
    changes = await reviewer.review(
        scope_label="persona:p", new_content=["a"], existing=[]
    )
    assert changes
    assert seen and seen[0][0] == "small-model"
    assert llm.calls[0]["model"] == "small-model"
    entry = ledger._entries[-1]
    assert entry["phase"] == "memory_review"
    assert entry["tool_name"] == "MemoryReview"

    # Dedup judge through the same helper + ledger
    llm2 = FakeLLM('{"action":"update","target_name":"role","reason":"r"}')
    judge = MemoryDedupJudge(llm2, cost_ledger=ledger)
    hit = MemoryHit(
        entry=MemoryEntry(name="role", description="d", body="b"),
        score=0.8,
    )
    judgment = await judge.judge("incoming", [hit])
    assert judgment.action == "update"
    assert ledger._entries[-1]["tool_name"] == "MemoryDedupJudge"

    # Exhausted budget blocks provider call before it is made
    exhausted = _exhausted_ledger()
    before = len(exhausted._entries)
    blocked_llm = FakeLLM("[]")
    blocked_reviewer = LLMMemoryReviewer(blocked_llm, cost_ledger=exhausted)
    with pytest.raises(Exception) as excinfo:
        await blocked_reviewer.review(scope_label="p", new_content=["a"], existing=[])
    assert "daily USD budget exceeded" in str(excinfo.value)
    assert blocked_llm.call_count == 0
    blocked_judge = MemoryDedupJudge(FakeLLM('{"action":"new"}'), cost_ledger=exhausted)
    result = await blocked_judge.judge("incoming", [hit])
    assert result.action == "new"
    assert len(exhausted._entries) == before
    assert exhausted.reserved_usd() == 0.0


def test_memory_review_service_and_tool_factory_wire_ledger(tmp_path: Path) -> None:
    ledger = CostLedger()
    service = MemoryReviewService(
        store=object(),  # type: ignore[arg-type]
        project_root=tmp_path,
        cost_ledger=ledger,
    )
    llm = FakeLLM("[]")
    service.build_llm_parts(llm)
    assert service._reviewer._cost_ledger is ledger
    assert service._judge._cost_ledger is ledger

    registry = build_default_tool_registry(
        policy=WorkspacePolicy(workspace_root=tmp_path),
        llm=llm,
        cost_ledger=ledger,
    )
    save_tool = registry.get_tool("SaveMemory")
    assert save_tool._judge._cost_ledger is ledger


def test_memory_manager_uses_ledger_aware_summarizer() -> None:
    ledger = CostLedger()
    llm = FakeLLM()
    manager = MemoryManager(llm=llm, cost_ledger=ledger)
    summarizer = manager._get_summarizer()
    assert isinstance(summarizer, LLMSummarizer)
    assert summarizer._cost_ledger is ledger


def test_agent_loop_propagates_ledger_to_memory_summarizer() -> None:
    from agent.hooks.manager import HookManager
    from agent.loop import AgentLoop
    from agent.tools.registry import ToolRegistry

    ledger = CostLedger()
    loop = AgentLoop(
        llm=FakeLLM(),
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )
    assert loop.memory.cost_ledger is ledger
    summarizer = loop.memory._get_summarizer()
    assert isinstance(summarizer, LLMSummarizer)
    assert summarizer._cost_ledger is ledger


def test_agent_loop_default_subagent_manager_inherits_cost_ledger() -> None:
    from agent.hooks.manager import HookManager
    from agent.loop import AgentLoop
    from agent.tools.registry import ToolRegistry

    ledger = CostLedger()
    loop = AgentLoop(
        llm=FakeLLM(),
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )
    assert loop.subagent_manager.cost_ledger is ledger


@pytest.mark.asyncio
async def test_memory_review_injected_reviewer_usage_records_ledger(tmp_path: Path) -> None:
    from agent.team.memory_review import make_scope

    ledger = CostLedger()
    seen: list[tuple] = []
    service = MemoryReviewService(
        store=object(),  # type: ignore[arg-type]
        project_root=tmp_path,
        cost_ledger=ledger,
        on_cost=lambda model, usage: seen.append((model, usage)),
    )

    class InjectedReviewer:
        async def review(self, *, scope_label, new_content, existing):
            # Custom/injected reviewer reports usage through the service callback
            # rather than call_chat_with_budget — it must still hit the ledger.
            service.record_usage("gpt-4o-mini", Usage(input_tokens=100, output_tokens=50))
            return []

    service._reviewer = InjectedReviewer()
    scope = make_scope(tmp_path, "pA")
    service.append_chat_message(scope, "remember this")
    assert await service.run_once(scope) == "applied"
    assert seen and seen[0][0] == "gpt-4o-mini"
    assert len(ledger._entries) == 1
    entry = ledger._entries[0]
    assert entry["tool_name"] == "MemoryReview"
    assert entry["phase"] == "memory_review"
    assert entry["input_tokens"] == 100
    assert entry["output_tokens"] == 50


@pytest.mark.asyncio
async def test_memory_review_builtin_usage_not_double_recorded(tmp_path: Path) -> None:
    from agent.team.memory_review import make_scope

    ledger = CostLedger()
    service = MemoryReviewService(
        store=object(),  # type: ignore[arg-type]
        project_root=tmp_path,
        cost_ledger=ledger,
    )
    service.build_llm_parts(FakeLLM("[]"))
    scope = make_scope(tmp_path, "pA")
    service.append_chat_message(scope, "remember this")
    assert await service.run_once(scope) == "applied"
    # Budget-aware helper records exactly one entry; the usage callback must not
    # record a duplicate entry.
    assert len(ledger._entries) == 1
    assert ledger._entries[0]["tool_name"] == "MemoryReview"
