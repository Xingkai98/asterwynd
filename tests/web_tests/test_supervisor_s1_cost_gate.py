"""Web 侧 S1 补闸回归：CostLedger 接线、ts、unattributed、日预算拒绝原因。"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent.config import AsterwyndConfig, CostBudgetConfig
from agent.cost_tracker import CostLedger
from agent.llm import LLMResponse, Usage
from tests.support.llm_harness import ScriptedLLM
from web.session import SessionManager


def _isolate_home(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOMEDRIVE", tmp_path.drive or "C:")
    monkeypatch.setenv("HOMEPATH", str(tmp_path)[len(tmp_path.drive):] or "\\")


@pytest.mark.asyncio
async def test_web_session_wires_shared_cost_ledger_and_records_ts_unattributed(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    manager = SessionManager(workspace_root=tmp_path)
    assert manager.cost_ledger is not None
    assert manager.cost_ledger.daily_usd_limit == 0.0

    llm1 = ScriptedLLM(
        [LLMResponse(content="hello", usage=Usage(input_tokens=100, output_tokens=50))],
        model="gpt-4o-mini",
    )
    session1 = manager.create_session(llm1)
    assert session1.agent.cost_ledger is manager.cost_ledger
    assert session1.agent.subagent_manager.cost_ledger is manager.cost_ledger

    events1: list[dict] = []

    async def collect1(event):
        events1.append(event)

    await manager.run_session(session1, "hi", ws_send=collect1)

    entries = manager.cost_ledger._entries
    assert len(entries) == 1
    entry = entries[0]
    assert entry["session_id"] == session1.session_id
    assert entry["model"] == "gpt-4o-mini"
    assert "ts" in entry and entry["ts"].endswith("+00:00")
    bill = manager.cost_ledger.bill()
    assert bill["by_session"][session1.session_id]["tokens"] == 150
    assert bill["unattributed"]["tokens"] == 150
    assert bill["unattributed"]["cost"] > 0
    assert manager.cost_ledger.daily_cost_usd() > 0

    # 第二个 session 与第一个共享同一全局 ledger（跨 run / session 归集）
    llm2 = ScriptedLLM(
        [LLMResponse(content="second", usage=Usage(input_tokens=200, output_tokens=100))],
        model="gpt-4o-mini",
    )
    session2 = manager.create_session(llm2)
    assert session2.agent.cost_ledger is manager.cost_ledger

    events2: list[dict] = []

    async def collect2(event):
        events2.append(event)

    await manager.run_session(session2, "again", ws_send=collect2)
    assert len(manager.cost_ledger._entries) == 2
    assert manager.cost_ledger.bill()["unattributed"]["tokens"] == 450
    assert any(e["type"] == "done" and e["data"].get("stop_reason") == "end_turn" for e in events2)

    # AgentLoop run 结束按既有路径 flush 到 ~/.asterwynd/ledger.jsonl（HOME 已隔离）
    ledger_file = tmp_path / ".asterwynd" / "ledger.jsonl"
    assert ledger_file.is_file()
    lines = ledger_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert '"ts"' in lines[0]


@pytest.mark.asyncio
async def test_web_session_rejects_new_run_with_explicit_reason_when_daily_budget_exhausted(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    clock = _Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))
    config = AsterwyndConfig(cost_budget=CostBudgetConfig(daily_usd=0.5))
    manager = SessionManager(config=config, workspace_root=tmp_path)
    assert manager.cost_ledger.daily_usd_limit == 0.5
    ledger = manager.cost_ledger
    ledger._now_fn = clock
    ledger.record("gpt-4o", 1_000_000, 0, session_id="seed", phase="building")  # $2.50

    llm = ScriptedLLM([LLMResponse(content="must not run")], model="gpt-4o-mini")
    session = manager.create_session(llm)
    events: list[dict] = []

    async def collect(event):
        events.append(event)

    await manager.run_session(session, "hi", ws_send=collect)

    error = next(e for e in events if e["type"] == "error")
    assert error["data"]["code"] == "daily_usd_budget_exceeded"
    assert error["data"]["reason"]["reason"] == "daily_usd_budget_exceeded"
    assert "daily USD budget exceeded" in error["data"]["message"]
    assert llm.call_count == 0
    assert session.messages == []
    assert events[-1]["type"] == "done"
    assert events[-1]["data"]["stop_reason"] == "error"


@pytest.mark.asyncio
async def test_web_session_blocks_second_llm_call_when_budget_crossed(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    clock = _Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))
    config = AsterwyndConfig(cost_budget=CostBudgetConfig(daily_usd=0.01))
    manager = SessionManager(config=config, workspace_root=tmp_path)
    manager.cost_ledger._now_fn = clock
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="part",
                stop_reason="max_tokens",
                usage=Usage(input_tokens=1000, output_tokens=100_000),
            ),
            LLMResponse(content="should not run"),
        ],
        model="gpt-4o-mini",
    )
    session = manager.create_session(llm)
    events: list[dict] = []

    async def collect(event):
        events.append(event)

    await manager.run_session(session, "hi", ws_send=collect)

    error = next(e for e in events if e["type"] == "error")
    assert error["data"]["code"] == "daily_usd_budget_exceeded"
    assert "daily USD budget exceeded" in error["data"]["message"]
    assert llm.call_count == 1
    assert manager.cost_ledger.reserved_usd() == 0.0


class _Clock:
    def __init__(self, dt: datetime) -> None:
        self.dt = dt

    def __call__(self) -> float:
        return self.dt.timestamp()


@pytest.mark.asyncio
async def test_web_daily_budget_is_global_across_runs(tmp_path: Path, monkeypatch) -> None:
    """第一个 run 超限后，后续新 run（不同 session 同样共享）被拒。"""
    _isolate_home(monkeypatch, tmp_path)
    clock = _Clock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))
    config = AsterwyndConfig(cost_budget=CostBudgetConfig(daily_usd=0.01))
    manager = SessionManager(config=config, workspace_root=tmp_path)
    manager.cost_ledger._now_fn = clock
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="first done",
                stop_reason="end_turn",
                usage=Usage(input_tokens=1000, output_tokens=100_000),
            ),
            LLMResponse(content="must not run"),
        ],
        model="gpt-4o-mini",
    )
    session1 = manager.create_session(llm)
    events1: list[dict] = []

    async def collect1(event):
        events1.append(event)

    await manager.run_session(session1, "hi", ws_send=collect1)
    assert events1[-1]["type"] == "done"
    assert events1[-1]["data"]["stop_reason"] == "end_turn"
    assert manager.cost_ledger.daily_cost_usd() > 0.01
    assert manager.cost_ledger.reserved_usd() == 0.0

    session2 = manager.create_session(llm)
    events2: list[dict] = []

    async def collect2(event):
        events2.append(event)

    await manager.run_session(session2, "again", ws_send=collect2)
    error = next(e for e in events2 if e["type"] == "error")
    assert error["data"]["code"] == "daily_usd_budget_exceeded"
    assert "daily USD budget exceeded" in error["data"]["message"]
    assert llm.call_count == 1
    assert session2.messages == []


@pytest.mark.asyncio
async def test_web_startup_loads_persisted_ledger_and_rejects_over_budget(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    ledger_path = tmp_path / ".asterwynd" / "ledger.jsonl"
    seed = CostLedger(ledger_path=ledger_path)
    seed.record("gpt-4o", 1_000_000, 0, session_id="old-cli", phase="building")  # $2.50

    config = AsterwyndConfig(cost_budget=CostBudgetConfig(daily_usd=0.5))
    manager = SessionManager(config=config, workspace_root=tmp_path)
    assert manager.cost_ledger.daily_cost_usd() >= 2.5

    llm = ScriptedLLM([LLMResponse(content="must not run")], model="gpt-4o-mini")
    session = manager.create_session(llm)
    events: list[dict] = []

    async def collect(event):
        events.append(event)

    await manager.run_session(session, "hi", ws_send=collect)
    error = next(e for e in events if e["type"] == "error")
    assert error["data"]["code"] == "daily_usd_budget_exceeded"
    assert llm.call_count == 0
    assert session.messages == []


@pytest.mark.asyncio
async def test_web_pre_dispatch_estimate_rejects_without_side_effects(
    tmp_path: Path, monkeypatch
) -> None:
    """剩余额度 >0 但不足以覆盖估算调用：不得写用户消息/发 run_started/调 LLM。"""
    _isolate_home(monkeypatch, tmp_path)
    config = AsterwyndConfig(cost_budget=CostBudgetConfig(daily_usd=0.01))
    manager = SessionManager(config=config, workspace_root=tmp_path)
    ledger = manager.cost_ledger
    # Leave only $0.0001 below the cap (below the ~$0.0018 prompt reserve).
    ledger.record("gpt-4o-mini", 66_000, 0, session_id="seed", phase="building")
    assert ledger.available_usd() == pytest.approx(0.0001, abs=1e-9)

    llm = ScriptedLLM([LLMResponse(content="must not run")], model="gpt-4o-mini")
    session = manager.create_session(llm)
    events: list[dict] = []

    async def collect(event):
        events.append(event)

    await manager.run_session(session, "hi", ws_send=collect)
    error = next(e for e in events if e["type"] == "error")
    assert error["data"]["code"] == "daily_usd_budget_exceeded"
    assert events[-1]["data"]["stop_reason"] == "error"
    assert llm.call_count == 0
    assert session.messages == []
    assert not any(e["type"] == "run_started" for e in events)
    assert ledger.reserved_usd() == 0.0


@pytest.mark.asyncio
async def test_web_resume_budget_reserve_uses_resume_snapshot_and_has_no_side_effects(
    tmp_path: Path, monkeypatch
) -> None:
    """回归：Web resume 预扣必须按完整重建历史估算（传 resume_snapshot）。

    剩余额度足够覆盖短输入但不够覆盖快照历史时，旧实现会在 append 用户消息并
    清空 resume_snapshot 后才于首轮 LLM 前被拒；现在应在入口直接拒绝，且不留
    任何半初始化副作用（不写 user 消息、不清快照、不发 run_started、不调 LLM）。
    """
    from agent.message import Message
    from agent.run_config import AgentMode
    from agent.session import CURRENT_SCHEMA_VERSION, SessionSnapshot, SessionStore

    _isolate_home(monkeypatch, tmp_path)
    history: list[Message] = [Message(role="system", content="system prompt")]
    for i in range(10):
        history.append(Message(role="user", content=f"old history {i} " + "x" * 10_000))
        history.append(Message(role="assistant", content=f"old reply {i} " + "y" * 10_000))
    snapshot = SessionSnapshot(
        schema_version=CURRENT_SCHEMA_VERSION,
        session_id="resume000001",
        created_at="",
        updated_at="",
        messages=history,
        mode=AgentMode.BUILD,
        todos=[],
        active_skills=[],
        run_id="old-run",
        iteration=1,
    )
    SessionStore(str(tmp_path / ".asterwynd" / "sessions")).save(snapshot)

    config = AsterwyndConfig(cost_budget=CostBudgetConfig(daily_usd=0.01))
    manager = SessionManager(config=config, workspace_root=tmp_path)
    ledger = manager.cost_ledger
    # $0.0075 used -> $0.0025 remaining: enough for short "hi" estimate, not
    # for short + rebuilt snapshot history.
    ledger.record("gpt-4o-mini", 50_000, 0, session_id="seed", phase="building")
    assert ledger.available_usd() == pytest.approx(0.0025)

    llm = ScriptedLLM([LLMResponse(content="must not run")], model="gpt-4o-mini")
    resumed = await manager.resume_session_async("resume000001", llm, tools=[])
    assert resumed is not None
    assert resumed.resume_snapshot is not None

    # Precondition: the old (missing resume_snapshot) estimate would have passed.
    short_res = await resumed.agent.reserve_run_budget(
        [Message(role="user", content="hi")]
    )
    assert short_res is not None
    ledger.release_daily_reservation(short_res)

    events: list[dict] = []

    async def collect(event):
        events.append(event)

    await manager.run_session(resumed, "hi", ws_send=collect)

    error = next(e for e in events if e["type"] == "error")
    assert error["data"]["code"] == "daily_usd_budget_exceeded"
    assert "daily USD budget exceeded" in error["data"]["message"]
    assert llm.call_count == 0
    assert resumed.messages == []
    assert resumed.resume_snapshot is not None
    assert len(resumed.resume_snapshot.messages) == len(history)
    assert any("old history 0" in str(m.content) for m in resumed.resume_snapshot.messages)
    assert not any(e["type"] == "run_started" for e in events)
    assert ledger.reserved_usd() == 0.0
