"""S1 review fixes: workflow/foreach DailyBudgetExceeded convergence + pre-dispatch reserve."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agent.config import AsterwyndConfig
from agent.cost_tracker import CostLedger, DailyBudgetExceeded
from agent.llm import LLMResponse, Usage
from agent.run_config import AgentMode
from agent.subagent.manager import SubAgentManager
from agent.subagent.scheduler import WorkflowScheduler
from agent.subagent.workflow import parse_workflow_spec
from agent.workspace_policy import WorkspacePolicy


def _clock() -> float:
    return datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc).timestamp()


class BurstLLM:
    """Returns max_tokens with huge usage so a second iteration crosses the budget."""

    model = "gpt-4o-mini"

    def __init__(self) -> None:
        self.call_count = 0

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.call_count += 1
        return LLMResponse(
            content="working",
            stop_reason="max_tokens",
            usage=Usage(input_tokens=1000, output_tokens=100_000),
        )


class CountingLLM:
    model = "gpt-4o-mini"

    def __init__(self) -> None:
        self.call_count = 0

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.call_count += 1
        return LLMResponse(
            content="ok", stop_reason="end_turn", usage=Usage(input_tokens=10, output_tokens=10)
        )


def _manager(tmp_path, llm, ledger) -> SubAgentManager:
    return SubAgentManager(
        llm=llm,
        config=AsterwyndConfig(),
        parent_mode=AgentMode.BUILD,
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=ledger,
    )


def _one_node_spec() -> dict:
    return {
        "goal": "g",
        "nodes": [{"id": "n0", "kind": "subagent", "task": "do work"}],
        "edges": [],
        "terminal": ["n0"],
    }


def _foreach_spec(items: list[str]) -> dict:
    return {
        "goal": "g",
        "nodes": [
            {
                "id": "fan",
                "kind": "foreach",
                "task": "do {item}",
                "items": items,
            }
        ],
        "edges": [],
        "terminal": ["fan"],
    }


@pytest.mark.asyncio
async def test_foreach_daily_budget_rejection_converges_to_budget_exceeded(
    tmp_path,
) -> None:
    ledger = CostLedger(daily_usd_limit=0.01, now_fn=_clock)
    ledger.record("gpt-4o", 1_000_000, 0, session_id="seed", phase="building")
    llm = CountingLLM()
    manager = _manager(tmp_path, llm, ledger)
    result = await WorkflowScheduler(manager).run(
        parse_workflow_spec(_foreach_spec(["a", "b", "c"]))
    )
    assert result["status"] == "budget_exceeded"
    assert result["budget"]["exceeded"] is True
    assert result["budget"]["exceeded_dimension"] == "daily_usd"
    assert "daily USD budget exceeded" in result["budget"]["reason"]
    assert result["completed"] == 0
    assert llm.call_count == 0
    assert manager._sessions == {}
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_foreach_mid_run_daily_budget_converges_to_budget_exceeded(
    tmp_path,
) -> None:
    ledger = CostLedger(daily_usd_limit=0.005, now_fn=_clock)
    llm = BurstLLM()
    manager = _manager(tmp_path, llm, ledger)
    result = await WorkflowScheduler(manager).run(
        parse_workflow_spec(_foreach_spec(["a"]))
    )
    assert result["status"] == "budget_exceeded"
    assert result["budget"]["exceeded"] is True
    assert result["budget"]["exceeded_dimension"] == "daily_usd"
    assert "daily USD budget exceeded" in result["budget"]["reason"]
    assert llm.call_count == 1
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_single_node_mid_run_daily_budget_converges_to_budget_exceeded(
    tmp_path,
) -> None:
    ledger = CostLedger(daily_usd_limit=0.005, now_fn=_clock)
    llm = BurstLLM()
    manager = _manager(tmp_path, llm, ledger)
    result = await WorkflowScheduler(manager).run(
        parse_workflow_spec(_one_node_spec())
    )
    assert result["status"] == "budget_exceeded"
    assert result["budget"]["exceeded"] is True
    assert result["budget"]["exceeded_dimension"] == "daily_usd"
    assert "daily USD budget exceeded" in result["budget"]["reason"]
    assert [node["status"] for node in result["nodes"]] == ["budget_exceeded"]
    assert llm.call_count == 1


@pytest.mark.asyncio
async def test_workflow_dispatch_estimate_rejects_before_starting_node(tmp_path) -> None:
    ledger = CostLedger(daily_usd_limit=0.01, now_fn=_clock)
    ledger.record("gpt-4o-mini", 66_000, 0, session_id="seed", phase="building")
    assert ledger.available_usd() == pytest.approx(0.0001, abs=1e-9)
    llm = CountingLLM()
    manager = _manager(tmp_path, llm, ledger)
    result = await WorkflowScheduler(manager).run(
        parse_workflow_spec(_one_node_spec())
    )
    assert result["status"] == "budget_exceeded"
    assert result["budget"]["exceeded"] is True
    assert result["budget"]["exceeded_dimension"] == "daily_usd"
    assert "daily USD budget exceeded" in result["budget"]["reason"]
    assert [node["status"] for node in result["nodes"]] == ["budget_exceeded"]
    assert llm.call_count == 0
    assert all(not session.runs for session in manager._sessions.values())
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_subagent_admission_estimates_and_rejects_with_remaining_positive(
    tmp_path,
) -> None:
    ledger = CostLedger(daily_usd_limit=0.01, now_fn=_clock)
    ledger.record("gpt-4o-mini", 66_000, 0, session_id="seed", phase="building")
    assert ledger.available_usd() == pytest.approx(0.0001, abs=1e-9)
    llm = CountingLLM()
    manager = _manager(tmp_path, llm, ledger)
    created = manager.create_subagent(name="worker")
    with pytest.raises(DailyBudgetExceeded) as excinfo:
        await manager.run_subagent(
            subagent_id=created["subagent_id"], task="do work", wait=True
        )
    assert "daily USD budget exceeded" in str(excinfo.value)
    assert manager._sessions[created["subagent_id"]].runs == []
    assert llm.call_count == 0
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_queued_subagent_reservation_released_on_cancel(tmp_path) -> None:
    import asyncio

    ledger = CostLedger(daily_usd_limit=10.0, now_fn=_clock)
    release = asyncio.Event()
    started = asyncio.Event()

    class GatedLLM:
        model = "gpt-4o-mini"

        async def chat(self, messages, tools=None, model="gpt-4"):
            started.set()
            await release.wait()
            return LLMResponse(
                content="done",
                stop_reason="end_turn",
                usage=Usage(input_tokens=10, output_tokens=10),
            )

    manager = _manager(tmp_path, GatedLLM(), ledger)
    first = manager.create_subagent(name="first")
    second = manager.create_subagent(name="second")
    await manager.run_subagent(subagent_id=first["subagent_id"], task="hold slot", wait=False)
    await asyncio.wait_for(started.wait(), timeout=2)
    await manager.run_subagent(subagent_id=second["subagent_id"], task="queued", wait=False)
    assert ledger.reserved_usd() > 0
    queued_run = manager._sessions[second["subagent_id"]].runs[-1]
    await manager.cancel_subagent_run(
        subagent_id=second["subagent_id"], run_id=queued_run.run_id
    )
    # Only the running first reservation remains; cancelling queued released its hold.
    assert ledger.reserved_usd() > 0
    assert queued_run.run_id not in manager._run_budget_reservations
    release.set()
    await asyncio.sleep(0.05)
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_workflow_reserves_before_create_and_rolls_back_on_admission_failure(
    tmp_path, monkeypatch
) -> None:
    import asyncio

    ledger = CostLedger(daily_usd_limit=10.0, now_fn=_clock)
    manager = _manager(tmp_path, CountingLLM(), ledger)
    manager.max_depth = 0  # create succeeds; run_subagent admission rejects depth

    calls: list[str] = []
    original_reserve = manager.reserve_dispatch_budget

    def spy_reserve(*args, **kwargs):
        calls.append("reserve")
        return original_reserve(*args, **kwargs)

    original_create = manager.create_subagent

    def spy_create(*args, **kwargs):
        calls.append("create")
        return original_create(*args, **kwargs)

    monkeypatch.setattr(manager, "reserve_dispatch_budget", spy_reserve)
    monkeypatch.setattr(manager, "create_subagent", spy_create)

    result = await WorkflowScheduler(manager).run(
        parse_workflow_spec(_one_node_spec())
    )
    assert calls == ["reserve", "create"]
    assert result["status"] == "failed"
    assert manager._sessions == {}
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_workflow_reserve_rejection_creates_no_subagent_session(
    tmp_path, monkeypatch
) -> None:
    ledger = CostLedger(daily_usd_limit=0.01, now_fn=_clock)
    ledger.record("gpt-4o-mini", 66_000, 0, session_id="seed", phase="building")
    assert ledger.available_usd() == pytest.approx(0.0001, abs=1e-9)
    manager = _manager(tmp_path, CountingLLM(), ledger)

    calls: list[str] = []
    original_create = manager.create_subagent

    def spy_create(*args, **kwargs):
        calls.append("create")
        return original_create(*args, **kwargs)

    monkeypatch.setattr(manager, "create_subagent", spy_create)
    scheduler = WorkflowScheduler(manager)
    # Bypass the earlier pre-check so the reserve path inside _launch_run is exercised.
    monkeypatch.setattr(scheduler, "_check_daily_budget_before_dispatch", lambda state: True)
    result = await scheduler.run(parse_workflow_spec(_one_node_spec()))
    assert result["status"] == "budget_exceeded"
    assert result["budget"]["exceeded_dimension"] == "daily_usd"
    assert calls == []
    assert manager._sessions == {}
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_foreach_partial_budget_rejection_counts_only_real_runs(tmp_path) -> None:
    import asyncio

    class SlowLLM:
        model = "gpt-4o-mini"

        async def chat(self, messages, tools=None, model="gpt-4o"):
            await asyncio.sleep(0.05)
            return LLMResponse(
                content="ok",
                stop_reason="end_turn",
                usage=Usage(input_tokens=10, output_tokens=10),
            )

    ledger = CostLedger(daily_usd_limit=1.0, now_fn=_clock)
    manager = _manager(tmp_path, SlowLLM(), ledger)
    one_item = manager.estimate_dispatch_reserve_usd("do a", mode=AgentMode.BUILD)
    assert one_item > 0
    ledger.daily_usd_limit = one_item * 1.5

    result = await WorkflowScheduler(manager).run(
        parse_workflow_spec(_foreach_spec(["a", "b"]))
    )
    assert result["status"] == "budget_exceeded"
    fan = next(node for node in result["nodes"] if node["id"] == "fan")
    assert fan["runs"] == 1
    assert len(fan.get("subagent_ids", [])) == 1
    assert all(fan.get("subagent_ids", []))
    assert len(manager._sessions) == 1
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_run_subagent_wait_timeout_keeps_live_reservation_until_run_ends(
    tmp_path,
) -> None:
    import asyncio

    ledger = CostLedger(daily_usd_limit=10.0, now_fn=_clock)
    started = asyncio.Event()
    release = asyncio.Event()

    class GatedLLM:
        model = "gpt-4o-mini"

        async def chat(self, messages, tools=None, model="gpt-4o"):
            started.set()
            await release.wait()
            return LLMResponse(
                content="done",
                stop_reason="end_turn",
                usage=Usage(input_tokens=10, output_tokens=10),
            )

    manager = _manager(tmp_path, GatedLLM(), ledger)
    first = manager.create_subagent(name="first")
    first_run = await manager.run_subagent(
        subagent_id=first["subagent_id"], task="hold slot", wait=False
    )
    await asyncio.wait_for(started.wait(), timeout=2)

    second = manager.create_subagent(name="second")
    with pytest.raises(TimeoutError):
        await manager.run_subagent(
            subagent_id=second["subagent_id"],
            task="queued run",
            wait=True,
            timeout_s=0.05,
        )
    queued_run = manager._sessions[second["subagent_id"]].runs[-1]
    assert queued_run.run_id in manager._run_budget_reservations
    assert queued_run.budget_reservation is not None
    assert ledger.reservation_active(queued_run.budget_reservation) is True
    assert ledger.reserved_usd() > 0

    release.set()
    await manager.get_subagent_run(
        subagent_id=first["subagent_id"],
        run_id=first_run["run_id"],
        wait=True,
        timeout_s=3,
    )
    await manager.get_subagent_run(
        subagent_id=second["subagent_id"],
        run_id=queued_run.run_id,
        wait=True,
        timeout_s=3,
    )
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_resume_subagent_enqueue_failure_releases_reservation(
    tmp_path, monkeypatch
) -> None:
    from agent.message import Message
    from agent.session import SessionSnapshot
    from agent.subagent.snapshot import SubagentSnapshotStore

    ledger = CostLedger(daily_usd_limit=10.0, now_fn=_clock)
    manager = _manager(tmp_path, CountingLLM(), ledger)
    snapshot = SessionSnapshot(
        schema_version="1.0",
        session_id="run-resume1",
        created_at="",
        updated_at="",
        messages=[
            Message(role="user", content="inspect repo"),
            Message(role="assistant", content="working"),
        ],
        mode=AgentMode.BUILD,
        todos=[],
        active_skills=[],
        run_id="run-resume1",
        iteration=1,
    )
    SubagentSnapshotStore.for_workspace(tmp_path).save(snapshot)
    created = manager.create_subagent(name="resume-target")
    session = manager._sessions[created["subagent_id"]]

    async def boom(*args, **kwargs):
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(manager, "_enqueue_run", boom)
    with pytest.raises(RuntimeError, match="enqueue failed"):
        await manager.resume_subagent(
            subagent_id=created["subagent_id"],
            task="continue",
            run_id="run-resume1",
            wait=False,
        )
    assert manager._run_budget_reservations == {}
    assert ledger.reserved_usd() == 0.0
    assert session.runs == []
    assert session.active_run_id is None
