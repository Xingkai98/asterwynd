"""S1 成本闸与 benchmark 契约兼容：$/resolved-task 仍可计算且口径不变。"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agent.cost_tracker import CostLedger
from benchmarks.models import TaskResult
from benchmarks.report import PASS_STATUSES, cost_per_resolved_summary
from benchmarks.statistics import cost_per_resolved


def _result(status: str, *, model: str = "claude-sonnet-5", **kwargs) -> TaskResult:
    return TaskResult(
        task_id="t1",
        agent="asterwynd",
        model=model,
        status=status,
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        **kwargs,
    )


def test_cost_per_resolved_unchanged_with_ledger_ts_and_daily_gate() -> None:
    results = [
        _result("passed"),
        _result("passed_with_warnings"),
        _result("failed", reason="test_failure"),
    ]
    per, total, resolved = cost_per_resolved(results)
    # claude-sonnet-5: $3/M in + $15/M out → $18 per run × 3 = $54; 2 resolved
    assert total == pytest.approx(54.0)
    assert resolved == 2
    assert per == pytest.approx(27.0)

    per2, total2, resolved2 = cost_per_resolved_summary(results)
    assert PASS_STATUSES == {"passed", "passed_with_warnings"}
    assert total2 == pytest.approx(total)
    assert resolved2 == resolved
    assert per2 == pytest.approx(per)

    # 同一组 token 记入带 ts / 日预算的 ledger：日 rollup 与 benchmark 总额一致
    ledger = CostLedger(
        daily_usd_limit=100.0,
        now_fn=lambda: datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc).timestamp(),
    )
    for _ in range(3):
        ledger.record(
            "claude-sonnet-5", 1_000_000, 1_000_000,
            session_id="bench", phase="implementation",
        )
    assert ledger.daily_cost_usd("2026-12-16") == pytest.approx(total)


def test_self_hosted_zero_cost_still_computable_under_daily_gate() -> None:
    results = [_result("passed", model="deepseek-v4-flash")]
    per, total, resolved = cost_per_resolved(results)
    assert total == pytest.approx(0.0)
    assert per == pytest.approx(0.0)
    assert resolved == 1
