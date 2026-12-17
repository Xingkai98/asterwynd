"""Supervisor S1 补闸回归：ledger ts / 日 rollup / 预扣 / preflight / unattributed。

对应 change ``supervisor-s1-cost-gates`` 与 issue #339 的 S1 验收：
- ledger entry 带 UTC ``ts``，可按 UTC 日 rollup（旧条目缺 ts 兼容）；
- 全局 USD 日预算 + 分派前 reserve，超限抛 ``DailyBudgetExceeded``（含明确原因）；
- loop 在真正 ``_call_llm`` 之前做日预算与 workflow 四维预算 preflight；
- 无 node/run 归因键的调用进 ``bill()["unattributed"]``，既有归因维度不变。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent.config import AsterwyndConfig, WorkflowBudgetConfig
from agent.cost_tracker import CostLedger, DailyBudgetExceeded
from agent.hooks.manager import HookManager
from agent.llm import LLMResponse, Usage
from agent.loop import AgentLoop
from agent.message import Message
from agent.run_config import AgentMode
from agent.subagent.manager import SubAgentManager
from agent.subagent.scheduler import WorkflowScheduler
from agent.subagent.workflow import parse_workflow_spec
from agent.tools.registry import ToolRegistry
from agent.workspace_policy import WorkspacePolicy


class _Clock:
    def __init__(self, dt: datetime) -> None:
        self.dt = dt

    def __call__(self) -> float:
        return self.dt.timestamp()


class CountingLLM:
    def __init__(self, responses: list[LLMResponse], model: str = "gpt-4o-mini") -> None:
        self._responses = list(responses)
        self.model = model
        self.call_count = 0

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.call_count += 1
        if self._responses:
            return self._responses.pop(0)
        return LLMResponse(content="done", stop_reason="end_turn", usage=Usage(10, 10))


# --- ts 与日 rollup ---------------------------------------------------------


def test_ledger_record_adds_utc_ts_and_roundtrips_jsonl(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 12, 16, 10, 30, tzinfo=timezone.utc))
    ledger = CostLedger(now_fn=clock)
    ledger.record("gpt-4o-mini", 1000, 500, session_id="s1", phase="building")
    entry = ledger._entries[-1]
    assert entry["ts"].startswith("2026-12-16T10:30:00")
    assert entry["ts"].endswith("+00:00")

    path = tmp_path / "ledger.jsonl"
    ledger.flush(path)
    raw = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert raw["ts"] == entry["ts"]

    loaded = CostLedger()
    loaded.load(path)
    assert loaded.daily_cost_usd("2026-12-16") == pytest.approx(
        ledger.daily_cost_usd("2026-12-16")
    )
    assert loaded.bill()["by_session"] == ledger.bill()["by_session"]


def test_old_entries_without_ts_still_load_and_are_excluded_from_daily_rollup(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy.jsonl"
    legacy = {
        "model": "gpt-4o-mini",
        "input_tokens": 1000,
        "output_tokens": 500,
        "cost": 0.00045,
        "session_id": "s-old",
        "phase": "building",
        "tool_name": None,
        "workflow_id": None,
        "node_id": None,
        "depth": None,
        "edge": None,
    }
    path.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    ledger = CostLedger()
    ledger.load(path)
    assert ledger.daily_cost_usd("2026-12-16") == 0.0
    assert ledger.bill()["by_session"]["s-old"]["tokens"] == 1500
    assert ledger.total() == pytest.approx(0.00045)


def test_daily_rollup_splits_by_utc_day_and_reports_snapshot() -> None:
    clock = _Clock(datetime(2026, 12, 16, 23, 59, tzinfo=timezone.utc))
    ledger = CostLedger(now_fn=clock)
    # gpt-4o: 200k input = 200000/1e6 * 2.50 = $0.50
    ledger.record("gpt-4o", 200_000, 0, session_id="s1", phase="building")
    clock.dt = datetime(2026, 12, 17, 0, 1, tzinfo=timezone.utc)
    ledger.record("gpt-4o", 400_000, 0, session_id="s1", phase="building")

    assert ledger.daily_cost_usd("2026-12-16") == pytest.approx(0.5)
    assert ledger.daily_cost_usd("2026-12-17") == pytest.approx(1.0)
    assert ledger.daily_cost_usd() == pytest.approx(1.0)  # clock is now day 2
    snap = ledger.daily_budget_snapshot("2026-12-16")
    assert snap["date"] == "2026-12-16"
    assert snap["used_usd"] == pytest.approx(0.5)
    assert snap["enforced"] is False
    assert snap["remaining_usd"] is None
    assert snap["unattributed"]["tokens"] == 200_000


# --- reserve / 日预算 -------------------------------------------------------


def test_daily_budget_reserve_release_and_reject_with_explicit_reason() -> None:
    clock = _Clock(datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc))
    ledger = CostLedger(daily_usd_limit=1.0, now_fn=clock)

    first = ledger.reserve_daily_usd(0.6, label="call-1")
    assert first.enforced is True
    assert ledger.reserved_usd() == pytest.approx(0.6)
    assert ledger.available_usd() == pytest.approx(0.4)

    with pytest.raises(DailyBudgetExceeded) as excinfo:
        ledger.reserve_daily_usd(0.6, label="call-2")
    exc = excinfo.value
    assert exc.code == "daily_usd_budget_exceeded"
    assert exc.day == "2026-12-16"
    assert exc.used_usd == pytest.approx(0.0)
    assert exc.reserved_usd == pytest.approx(0.6)
    assert exc.requested_usd == pytest.approx(0.6)
    assert exc.limit_usd == pytest.approx(1.0)
    assert exc.label == "call-2"
    message = str(exc)
    assert "daily USD budget exceeded" in message
    assert "2026-12-16" in message
    assert "used $0.000000" in message and "limit $1.000000" in message
    assert exc.to_dict()["reason"] == "daily_usd_budget_exceeded"
    # 被拒的预扣不得泄漏
    assert ledger.reserved_usd() == pytest.approx(0.6)

    ledger.release_daily_reservation(first)
    assert ledger.reserved_usd() == pytest.approx(0.0)
    # 恰好用满上限允许；超出拒绝
    exact = ledger.reserve_daily_usd(1.0)
    assert exact.amount_usd == pytest.approx(1.0)
    ledger.release_daily_reservation(exact)
    with pytest.raises(DailyBudgetExceeded):
        ledger.reserve_daily_usd(1.0001)

    # 实际记账进入当日 used；用满后新调用被拒
    ledger.record("gpt-4o", 400_000, 0, session_id="s1", phase="building")  # $1.00
    assert ledger.daily_cost_usd() == pytest.approx(1.0)
    with pytest.raises(DailyBudgetExceeded):
        ledger.check_daily_budget(label="new-task")
    with pytest.raises(DailyBudgetExceeded):
        ledger.reserve_daily_usd(0.0, label="zero-request")


def test_daily_budget_zero_limit_is_unlimited_and_non_enforcing() -> None:
    ledger = CostLedger(daily_usd_limit=0.0, now_fn=_Clock(datetime(2026, 12, 16, tzinfo=timezone.utc)))
    res = ledger.reserve_daily_usd(999.0, label="unlimited")
    assert res.enforced is False
    assert ledger.reserved_usd() == 0.0
    ledger.record("claude-sonnet-5", 10_000_000, 10_000_000, session_id="s1", phase="building")
    ledger.check_daily_budget()  # 不抛
    ledger.release_daily_reservation(res)  # 幂等
    assert ledger.available_usd() is None


def test_daily_budget_resets_on_next_utc_day() -> None:
    clock = _Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))
    ledger = CostLedger(daily_usd_limit=1.0, now_fn=clock)
    ledger.record("gpt-4o", 400_000, 0, session_id="s1", phase="building")  # $1
    with pytest.raises(DailyBudgetExceeded):
        ledger.check_daily_budget()
    clock.dt = datetime(2026, 12, 17, 0, 0, 1, tzinfo=timezone.utc)
    ledger.check_daily_budget()  # 新的一天余额恢复
    res = ledger.reserve_daily_usd(0.5)
    assert res.day == "2026-12-17"
    ledger.release_daily_reservation(res)


# --- unattributed 桶 --------------------------------------------------------


def test_bill_unattributed_bucket_covers_root_calls_without_node_or_workflow() -> None:
    ledger = CostLedger()
    ledger.record("gpt-4o-mini", 1000, 500, session_id="web-s1", phase="building")
    ledger.record(
        "gpt-4o-mini",
        2000,
        1000,
        session_id="sub-1",
        phase="building",
        workflow_id="wf1",
        node_id="n1",
        depth=0,
        edge="<root>->n1",
    )
    bill = ledger.bill()
    assert bill["unattributed"]["tokens"] == 1500
    expected = (1000 / 1_000_000) * 0.15 + (500 / 1_000_000) * 0.60
    assert bill["unattributed"]["cost"] == pytest.approx(expected, abs=1e-9)
    assert bill["unattributed"]["estimated"] is False
    # attributed 的调用不进 unattributed；既有四维桶仍不含无键记录
    assert set(bill["by_node"].keys()) == {"n1"}
    assert bill["by_session"]["web-s1"]["tokens"] == 1500


# --- preflight 前移：真正调用前拦下 ------------------------------------------


@pytest.mark.asyncio
async def test_loop_rejects_run_before_any_llm_call_when_daily_budget_exhausted() -> None:
    clock = _Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))
    ledger = CostLedger(daily_usd_limit=0.5, now_fn=clock)
    ledger.record("gpt-4o", 1_000_000, 0, session_id="seed", phase="building")  # $2.50
    llm = CountingLLM([LLMResponse(content="never")])
    loop = AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )

    with pytest.raises(DailyBudgetExceeded) as excinfo:
        await loop.run([Message(role="user", content="hi")])

    assert llm.call_count == 0
    assert "daily USD budget exceeded" in str(excinfo.value)


@pytest.mark.asyncio
async def test_loop_blocks_second_llm_call_before_dispatch_when_budget_runs_out() -> None:
    """预算在第一次调用后超限 → 第二次迭代在 ``_call_llm`` 之前被拦下。"""
    clock = _Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))
    # 第一次调用 gpt-4o-mini 1000 in + 1000 out = $0.00075 > limit 0.0005
    ledger = CostLedger(daily_usd_limit=0.0005, now_fn=clock)
    llm = CountingLLM([
        LLMResponse(
            content="part",
            stop_reason="max_tokens",
            usage=Usage(input_tokens=1000, output_tokens=1000),
        ),
        LLMResponse(content="should not be called", stop_reason="end_turn"),
    ])
    loop = AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )

    with pytest.raises(DailyBudgetExceeded):
        await loop.run([Message(role="user", content="hi")])

    assert llm.call_count == 1
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_loop_releases_reservation_when_llm_call_raises() -> None:
    ledger = CostLedger(daily_usd_limit=1.0, now_fn=_Clock(datetime(2026, 12, 16, tzinfo=timezone.utc)))

    class FailingLLM:
        model = "gpt-4o-mini"

        async def chat(self, messages, tools=None, model="gpt-4"):
            raise RuntimeError("provider down")

    loop = AgentLoop(
        llm=FailingLLM(),
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )
    with pytest.raises(RuntimeError, match="provider down"):
        await loop.run([Message(role="user", content="hi")])
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_loop_preflight_blocks_next_call_when_workflow_budget_exceeded(tmp_path: Path) -> None:
    """workflow 四维预算在第一次调用后超限 → 下一次 LLM 调用前被拦下。"""
    config = AsterwyndConfig()
    config = _with_workflow_budget(config, max_total_tokens=100)
    llm = CountingLLM([
        LLMResponse(
            content="part",
            stop_reason="max_tokens",
            usage=Usage(input_tokens=60, output_tokens=60),
        ),
        LLMResponse(content="must not run", stop_reason="end_turn"),
    ])
    manager = SubAgentManager(
        llm=llm,
        config=config,
        parent_mode=AgentMode.BUILD,
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=CostLedger(),
    )
    spec = {
        "goal": "g",
        "nodes": [{"id": "n0", "kind": "subagent", "task": "t0"}],
        "edges": [],
    }
    result = await WorkflowScheduler(manager).run(parse_workflow_spec(spec))
    assert result["status"] == "budget_exceeded"
    assert result["budget"]["exceeded_dimension"] == "tokens"
    assert llm.call_count == 1


# --- 新任务 / workflow 分派前拒绝 -------------------------------------------


@pytest.mark.asyncio
async def test_subagent_admission_rejects_new_run_when_daily_budget_exhausted(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))
    ledger = CostLedger(daily_usd_limit=0.1, now_fn=clock)
    ledger.record("gpt-4o", 1_000_000, 0, session_id="seed", phase="building")
    llm = CountingLLM([LLMResponse(content="never")])
    manager = SubAgentManager(
        llm=llm,
        config=AsterwyndConfig(),
        parent_mode=AgentMode.BUILD,
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=ledger,
    )
    created = manager.create_subagent(name="worker")
    with pytest.raises(DailyBudgetExceeded) as excinfo:
        await manager.run_subagent(subagent_id=created["subagent_id"], task="do it")
    assert "daily USD budget exceeded" in str(excinfo.value)
    assert llm.call_count == 0
    # 被拒的新任务不留下 run record
    assert manager._sessions[created["subagent_id"]].runs == []


@pytest.mark.asyncio
async def test_workflow_dispatch_rejects_before_dispatch_when_daily_budget_exhausted(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))
    ledger = CostLedger(daily_usd_limit=0.1, now_fn=clock)
    ledger.record("gpt-4o", 1_000_000, 0, session_id="seed", phase="building")
    llm = CountingLLM([LLMResponse(content="never")])
    manager = SubAgentManager(
        llm=llm,
        config=AsterwyndConfig(),
        parent_mode=AgentMode.BUILD,
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=ledger,
    )
    spec = {
        "goal": "g",
        "nodes": [{"id": "n0", "kind": "subagent", "task": "t0"}],
        "edges": [],
    }
    result = await WorkflowScheduler(manager).run(parse_workflow_spec(spec))
    assert result["status"] == "budget_exceeded"
    assert result["budget"]["exceeded"] is True
    assert result["budget"]["exceeded_dimension"] == "daily_usd"
    assert "daily USD budget exceeded" in result["budget"]["reason"]
    assert llm.call_count == 0


def _with_workflow_budget(config: AsterwyndConfig, **overrides):
    import dataclasses

    budget = WorkflowBudgetConfig(**overrides)
    workflow = dataclasses.replace(config.subagents.workflow, budget=budget)
    subagents = dataclasses.replace(config.subagents, workflow=workflow)
    return dataclasses.replace(config, subagents=subagents)


@pytest.mark.asyncio
async def test_loop_respects_outstanding_reservation_before_llm_call() -> None:
    """其他分派持有的预扣会占用余额：新调用不得越过预扣后的剩余额度。"""
    ledger = CostLedger(
        daily_usd_limit=0.01,
        now_fn=_Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)),
    )
    held = ledger.reserve_daily_usd(0.01, label="in-flight-task")
    llm = CountingLLM([LLMResponse(content="never")])
    loop = AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )
    with pytest.raises(DailyBudgetExceeded) as excinfo:
        await loop.run([Message(role="user", content="hi")])
    assert excinfo.value.reserved_usd == pytest.approx(0.01)
    assert llm.call_count == 0
    ledger.release_daily_reservation(held)
    assert ledger.reserved_usd() == 0.0


# --- High 1: 持久化启动加载 / 跨进程日 rollup / 文件锁 + seq allocator ----


def test_ledger_loads_persisted_history_on_startup_and_sees_other_process_writes(
    tmp_path: Path,
) -> None:
    clock = _Clock(datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc))
    path = tmp_path / "ledger.jsonl"
    first = CostLedger(
        daily_usd_limit=1.0, now_fn=clock, ledger_path=path
    )
    # gpt-4o 200k input = $0.50; auto-flushed on record
    first.record("gpt-4o", 200_000, 0, session_id="s1", phase="building")
    assert path.is_file()
    assert first.daily_cost_usd() == pytest.approx(0.5)

    # New process/instance starts from the persisted file: daily rollup sees $0.50
    second = CostLedger(daily_usd_limit=1.0, now_fn=clock, ledger_path=path)
    assert second.daily_cost_usd() == pytest.approx(0.5)
    assert second.available_usd() == pytest.approx(0.5)
    res = second.reserve_daily_usd(0.5, label="second")
    assert res.enforced is True
    with pytest.raises(DailyBudgetExceeded):
        second.reserve_daily_usd(0.1)
    second.release_daily_reservation(res)
    # second process spends another $0.40 (gpt-4o 160k input)
    second.record("gpt-4o", 160_000, 0, session_id="s2", phase="building")

    # first instance's daily rollup refreshes from disk and sees second's spend
    assert first.daily_cost_usd() == pytest.approx(0.9)
    assert first.available_usd() == pytest.approx(0.1)
    with pytest.raises(DailyBudgetExceeded):
        first.reserve_daily_usd(0.2)

    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [entry["seq"] for entry in lines] == [1, 2]
    third = CostLedger(ledger_path=path, now_fn=clock)
    third.load(path)
    assert third.daily_cost_usd() == pytest.approx(0.9)


def test_persistent_ledger_seq_allocator_is_unique_across_processes(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    path = tmp_path / "ledger.jsonl"
    repo_root = Path(__file__).resolve().parents[2]
    script = (
        "import sys\n"
        "from agent.cost_tracker import CostLedger\n"
        "path, worker = sys.argv[1], sys.argv[2]\n"
        "ledger = CostLedger(ledger_path=path)\n"
        "for i in range(15):\n"
        "    ledger.record('gpt-4o-mini', 100, 50, session_id=f'{worker}-{i}', phase='worker')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(path), str(worker)],
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        for worker in ("a", "b")
    ]
    outputs = [proc.communicate(timeout=60) for proc in procs]
    assert [proc.returncode for proc in procs] == [0, 0], outputs
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    seqs = [entry["seq"] for entry in lines]
    assert seqs == list(range(1, 31))
    assert len({entry["session_id"] for entry in lines}) == 30


def test_workflow_event_log_allocates_monotonic_seq(tmp_path: Path) -> None:
    from agent.subagent.workflow_store import WorkflowStore

    store = WorkflowStore.for_workspace(tmp_path, "wf_seq")
    store.append_event({"type": "workflow_started"})
    store.append_event({"type": "node_terminal", "node_id": "a"})
    store.append_event({"type": "workflow_terminal", "status": "completed"})
    events = store.read_events()
    assert [event["seq"] for event in events] == [1, 2, 3]
    assert [event["type"] for event in events] == [
        "workflow_started",
        "node_terminal",
        "workflow_terminal",
    ]


@pytest.mark.asyncio
async def test_cli_build_agent_loads_persisted_ledger_and_rejects_before_call(
    tmp_path: Path, monkeypatch
) -> None:
    import agent.main as main_mod
    from agent.config import CostBudgetConfig

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOMEDRIVE", tmp_path.drive or "C:")
    monkeypatch.setenv("HOMEPATH", str(tmp_path)[len(tmp_path.drive):] or "\\")
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)

    ledger_path = tmp_path / ".asterwynd" / "ledger.jsonl"
    seed = CostLedger(ledger_path=ledger_path)
    seed.record("gpt-4o", 1_000_000, 0, session_id="old-cli", phase="building")  # $2.50

    calls = {"count": 0}

    class FakeLLM:
        model = "gpt-4o-mini"

        async def chat(self, messages, tools=None, model="gpt-4"):
            calls["count"] += 1
            return LLMResponse(content="never")

    monkeypatch.setattr(main_mod, "build_llm", lambda *a, **k: FakeLLM())
    config = AsterwyndConfig(cost_budget=CostBudgetConfig(daily_usd=0.5))
    agent = main_mod.build_agent(
        model="gpt-4o-mini",
        provider="openai",
        config=config,
        workspace_root=tmp_path,
    )
    assert agent.cost_ledger.ledger_path == str(ledger_path)
    assert agent.cost_ledger.daily_cost_usd() >= 2.5
    with pytest.raises(DailyBudgetExceeded):
        await agent.run([Message(role="user", content="hi")])
    assert calls["count"] == 0


def test_cost_ledger_rejects_non_finite_limits() -> None:
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            CostLedger(daily_usd_limit=bad)
        with pytest.raises(ValueError):
            CostLedger(reserve_usd_per_call=bad)


@pytest.mark.asyncio
async def test_loop_run_pre_dispatch_estimate_rejects_before_run_started() -> None:
    ledger = CostLedger(
        daily_usd_limit=0.01,
        reserve_usd_per_call=0.001,
        now_fn=_Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)),
    )
    ledger.record("gpt-4o-mini", 66_000, 0, session_id="seed", phase="building")
    assert ledger.available_usd() == pytest.approx(0.0001, abs=1e-9)
    llm = CountingLLM([LLMResponse(content="never")])
    events: list[tuple[str, dict]] = []

    async def on_event(name, data):
        events.append((name, data))

    loop = AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )
    with pytest.raises(DailyBudgetExceeded):
        await loop.run([Message(role="user", content="hi")], on_event=on_event)
    assert llm.call_count == 0
    assert events == []
    assert ledger.reserved_usd() == 0.0


def test_limit_zero_ledger_loads_startup_and_bill_total_refresh(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    seed = CostLedger(ledger_path=path)  # daily_usd_limit defaults to 0
    seed.record("gpt-4o-mini", 1000, 0, session_id="s1", phase="building")

    reader = CostLedger(ledger_path=path)
    assert reader.daily_usd_limit == 0.0
    assert reader.total() > 0
    assert "s1" in reader.bill()["by_session"]

    # Another instance appends later; bill()/total() must refresh from disk.
    seed.record("gpt-4o-mini", 2000, 0, session_id="s2", phase="planning")
    assert "s2" in reader.bill()["by_session"]
    assert reader.bill()["by_session"]["s1"]["tokens"] == 1000
    assert reader.bill()["by_session"]["s2"]["tokens"] == 2000
    expected_total = seed.total()
    assert reader.total() == pytest.approx(expected_total)


def test_ledger_flush_retry_reallocates_seq_without_conflict(
    tmp_path: Path, monkeypatch
) -> None:
    from pathlib import Path as _Path

    path = tmp_path / "ledger.jsonl"
    original_open = _Path.open
    failed = {"once": False}

    def flaky_open(self, *args, **kwargs):
        if self == path and args and args[0] == "a" and not failed["once"]:
            failed["once"] = True
            raise OSError("simulated flush failure")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(_Path, "open", flaky_open)
    ledger = CostLedger(ledger_path=path)
    ledger.record("gpt-4o-mini", 100, 0, session_id="first", phase="building")
    assert failed["once"] is True
    assert ledger.total() >= 0

    # Another actor persists seq=1 while the first ledger's entry is still pending.
    other = CostLedger(ledger_path=path)
    other.record("gpt-4o-mini", 100, 0, session_id="other", phase="building")

    # Retry flush of the first ledger (its second record auto-flushes both pending).
    ledger.record("gpt-4o-mini", 100, 0, session_id="second", phase="building")
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [entry["seq"] for entry in lines] == [1, 2, 3]
    assert len({entry["seq"] for entry in lines}) == 3
    assert {entry["session_id"] for entry in lines} == {"other", "first", "second"}


def test_legacy_tail_line_does_not_reset_seq_to_one(tmp_path: Path) -> None:
    from agent.file_lock import last_jsonl_seq

    path = tmp_path / "events.jsonl"
    path.write_text(
        json.dumps({"seq": 1, "type": "a"}) + "\n"
        + json.dumps({"seq": 2, "type": "b"}) + "\n"
        + json.dumps({"type": "legacy-without-seq"}) + "\n",
        encoding="utf-8",
    )
    assert last_jsonl_seq(path) == 2

    ledger = CostLedger(ledger_path=path)
    ledger.record("gpt-4o-mini", 100, 0, session_id="after-legacy", phase="building")
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [line.get("seq") for line in lines] == [1, 2, None, 3]


@pytest.mark.asyncio
async def test_ephemeral_ledger_never_flushes_to_home_ledger(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOMEDRIVE", home.drive or "C:")
    monkeypatch.setenv("HOMEPATH", str(home)[len(home.drive):] or "\\")

    ephemeral = CostLedger()  # no ledger_path / benchmark / test style
    llm = CountingLLM(
        [LLMResponse(content="ok", stop_reason="end_turn", usage=Usage(100, 50))]
    )
    loop = AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ephemeral,
    )
    await loop.run([Message(role="user", content="hi")])
    assert len(ephemeral._entries) == 1
    assert not (home / ".asterwynd" / "ledger.jsonl").exists()

    explicit_path = tmp_path / "explicit" / "ledger.jsonl"
    explicit = CostLedger(ledger_path=explicit_path)
    loop2 = AgentLoop(
        llm=CountingLLM(
            [LLMResponse(content="ok", stop_reason="end_turn", usage=Usage(100, 50))]
        ),
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=explicit,
    )
    await loop2.run([Message(role="user", content="hi")])
    assert explicit_path.is_file()
    assert len(explicit_path.read_text(encoding="utf-8").splitlines()) == 1
    assert not (home / ".asterwynd" / "ledger.jsonl").exists()


@pytest.mark.asyncio
async def test_loop_does_not_treat_released_reservation_as_covered() -> None:
    """回归：已释放/失效的预扣凭证不得在 loop preflight 中被当作 covered。"""
    ledger = CostLedger(
        daily_usd_limit=0.01,
        now_fn=_Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)),
    )
    stale = ledger.reserve_daily_usd(0.01, label="timed-out-run")
    ledger.release_daily_reservation(stale)
    assert ledger.reservation_active(stale) is False
    held = ledger.reserve_daily_usd(0.01, label="other-live-run")

    llm = CountingLLM([LLMResponse(content="must not run")])
    loop = AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )
    with pytest.raises(DailyBudgetExceeded):
        await loop.run(
            [Message(role="user", content="hi")],
            budget_reservation=stale,
        )
    assert llm.call_count == 0
    assert ledger.reserved_usd() == pytest.approx(0.01)
    ledger.release_daily_reservation(held)


@pytest.mark.asyncio
async def test_cross_utc_midnight_stale_reservation_is_not_covered_and_rejects() -> None:
    """回归：前一 UTC 日凭证跨午夜后不覆盖当日调用；当日额度满时拒绝并释放旧凭证。"""
    clock = _Clock(datetime(2026, 12, 16, 23, 59, tzinfo=timezone.utc))
    ledger = CostLedger(daily_usd_limit=0.01, now_fn=clock)
    stale = ledger.reserve_daily_usd(0.01, label="yesterday")
    assert stale.day == "2026-12-16"
    assert ledger.reservation_active(stale) is True

    clock.dt = datetime(2026, 12, 17, 0, 1, tzinfo=timezone.utc)
    assert ledger.reservation_active(stale) is False
    assert ledger.reservation_active(stale, day="2026-12-16") is True
    # New UTC day resets available budget; fill it completely.
    held_today = ledger.reserve_daily_usd(0.01, label="today-full")
    assert ledger.available_usd() == pytest.approx(0.0)

    llm = CountingLLM([LLMResponse(content="must not run")])
    loop = AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )
    with pytest.raises(DailyBudgetExceeded):
        await loop.run(
            [Message(role="user", content="hi")],
            budget_reservation=stale,
        )
    assert llm.call_count == 0
    assert ledger.reserved_usd() == pytest.approx(0.01)
    assert stale.reservation_id not in ledger._reservations
    assert ledger.reservation_active(held_today) is True
    ledger.release_daily_reservation(held_today)


@pytest.mark.asyncio
async def test_cross_utc_midnight_stale_reservation_is_re_reserved_for_today() -> None:
    """跨午夜后旧凭证不作为 covered；loop 必须按当前 UTC 日重新预扣，并在结束后释放。"""
    clock = _Clock(datetime(2026, 12, 16, 23, 59, tzinfo=timezone.utc))
    ledger = CostLedger(daily_usd_limit=0.01, now_fn=clock)
    stale = ledger.reserve_daily_usd(0.01, label="yesterday")

    clock.dt = datetime(2026, 12, 17, 0, 1, tzinfo=timezone.utc)

    class ObservingLLM:
        model = "gpt-4o-mini"

        def __init__(self) -> None:
            self.call_count = 0
            self.reserved_during_call = 0.0

        async def chat(self, messages, tools=None, model="gpt-4o"):
            self.call_count += 1
            self.reserved_during_call = ledger.reserved_usd()
            return LLMResponse(
                content="ok",
                stop_reason="end_turn",
                usage=Usage(input_tokens=10, output_tokens=10),
            )

    llm = ObservingLLM()
    loop = AgentLoop(
        llm=llm,
        tool_registry=ToolRegistry(),
        hooks=HookManager(),
        cost_ledger=ledger,
    )
    await loop.run(
        [Message(role="user", content="hi")],
        budget_reservation=stale,
    )
    assert llm.call_count == 1
    # Fresh reservation for the new UTC day was held during the provider call.
    assert llm.reserved_during_call > 0.0
    assert ledger.reserved_usd() == 0.0
    assert stale.reservation_id not in ledger._reservations
