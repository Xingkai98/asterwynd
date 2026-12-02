"""Workflow DAG 结构优先级/slack proxy 纯函数（change agentic-serving-schedule）。

覆盖 tasks 5.1/5.2：钻石图、不等长分支、route 目标子图根、route 控制边不计入、
route 环有界不发散，以及 workflow 级 deadline 的 TTL 换算（剩余 <= 0 → 1 ms）。
所有用例不 sleep、不依赖真实时间。
"""
from __future__ import annotations

import pytest

from agent.subagent.aggregation import ExecutionPlan
from agent.subagent.serving import (
    StructuralMetrics,
    WorkflowServingOverrides,
    derive_priority,
    remaining_deadline_ms,
    serving_plan,
    structural_metrics,
)
from agent.subagent.workflow import parse_workflow_spec


def _plan(spec: dict) -> ExecutionPlan:
    return ExecutionPlan.build(parse_workflow_spec(spec))


def _diamond() -> ExecutionPlan:
    return _plan(
        {
            "goal": "g",
            "nodes": [
                {"id": "planner", "kind": "subagent", "task": "plan"},
                {"id": "a", "kind": "subagent", "task": "a"},
                {"id": "b", "kind": "subagent", "task": "b"},
                {"id": "collect", "kind": "aggregate", "join": "all_required", "strategy": "collect"},
            ],
            "edges": [
                {"from": "planner", "to": "a"},
                {"from": "planner", "to": "b"},
                {"from": "a", "to": "collect", "reducer": "concat"},
                {"from": "b", "to": "collect", "reducer": "concat"},
            ],
        }
    )


def _unequal() -> ExecutionPlan:
    return _plan(
        {
            "goal": "g",
            "nodes": [
                {"id": "planner", "kind": "subagent", "task": "plan"},
                {"id": "a", "kind": "subagent", "task": "a"},
                {"id": "a1", "kind": "subagent", "task": "a1"},
                {"id": "b", "kind": "subagent", "task": "b"},
                {"id": "collect", "kind": "aggregate", "join": "all_required", "strategy": "collect"},
            ],
            "edges": [
                {"from": "planner", "to": "a"},
                {"from": "a", "to": "a1"},
                {"from": "planner", "to": "b"},
                {"from": "a1", "to": "collect", "reducer": "concat"},
                {"from": "b", "to": "collect", "reducer": "concat"},
            ],
        }
    )


def _route_subgraph() -> ExecutionPlan:
    return _plan(
        {
            "goal": "g",
            "nodes": [
                {"id": "entry", "kind": "subagent", "task": "entry"},
                {"id": "a", "kind": "subagent", "task": "a"},
                {"id": "route", "kind": "route", "cases": [{"when": "x", "to": "b"}]},
                {"id": "b", "kind": "subagent", "task": "b"},
                {"id": "collect", "kind": "aggregate", "join": "all_required", "strategy": "collect"},
            ],
            "edges": [
                {"from": "entry", "to": "a"},
                {"from": "a", "to": "route"},
                {"from": "route", "to": "b"},
                {"from": "b", "to": "collect", "reducer": "concat"},
            ],
        }
    )


def _route_cycle() -> ExecutionPlan:
    return _plan(
        {
            "goal": "g",
            "nodes": [
                {"id": "entry", "kind": "subagent", "task": "entry"},
                {"id": "a", "kind": "subagent", "task": "a"},
                {"id": "route", "kind": "route", "cases": [{"when": "x", "to": "b"}]},
                {"id": "b", "kind": "subagent", "task": "b"},
            ],
            "edges": [
                {"from": "entry", "to": "a", "reducer": "last"},
                {"from": "a", "to": "route", "required": False},
                {"from": "route", "to": "b"},
                {"from": "b", "to": "a", "reducer": "last", "required": False},
            ],
        }
    )


def _priority_map(plan: ExecutionPlan, **overrides) -> dict[str, int]:
    return {
        node_id: value.priority
        for node_id, value in serving_plan(plan, **overrides).items()
    }


# ── 钻石图：A/B 同优先级，collect 更高 ───────────────────────────────


def test_diamond_metrics_and_priorities():
    plan = _diamond()
    metrics = structural_metrics(plan)
    assert metrics["planner"] == StructuralMetrics(upstream_depth=0, downstream_hops=2, slack_proxy=0)
    assert metrics["a"] == StructuralMetrics(upstream_depth=1, downstream_hops=1, slack_proxy=0)
    assert metrics["a"] == metrics["b"]
    assert metrics["collect"] == StructuralMetrics(upstream_depth=2, downstream_hops=0, slack_proxy=0)

    # 默认 base=0 / critical_bonus=3 / depth_cap=6
    assert _priority_map(plan) == {
        "planner": 3,
        "a": 4,
        "b": 4,
        "collect": 5,
    }


def test_priority_clamps_to_nine_and_respects_base():
    plan = _diamond()
    priorities = _priority_map(
        plan, base_priority=8, critical_bonus=3, depth_cap=6
    )
    # 8 + bonus 3 + depth 2 被钳到 9；off-critical 在更大的 base 下也不会越界。
    assert priorities["collect"] == 9
    assert all(0 <= value <= 9 for value in priorities.values())


# ── 不等长分支：off critical path 更低 ───────────────────────────────


def test_unequal_branches_off_critical_path_is_lower():
    plan = _unequal()
    metrics = structural_metrics(plan)
    assert metrics["b"].slack_proxy == 1
    assert metrics["a"].slack_proxy == 0
    assert metrics["a1"].slack_proxy == 0
    assert metrics["collect"].slack_proxy == 0

    priorities = _priority_map(plan)
    assert priorities["b"] == 1
    assert priorities["planner"] == 3
    assert priorities["a"] == 4
    assert priorities["a1"] == 5
    assert priorities["collect"] == 6
    assert priorities["b"] < priorities["a"] < priorities["a1"] < priorities["collect"]


# ── route：目标节点是新数据子图的根，控制边不计入 ───────────────────


def test_route_target_is_new_data_subgraph_root_and_control_edge_excluded():
    plan = _route_subgraph()
    metrics = structural_metrics(plan)
    # route -> b 是控制边，不得把 b 的 upstream_depth 抬到 route 之下。
    assert metrics["route"].downstream_hops == 0
    assert metrics["b"].upstream_depth == 0
    assert metrics["b"].downstream_hops == 1
    assert metrics["route"].upstream_depth == 2
    # b 属于短的独立数据子图，slack 由全图 critical_len 决定。
    assert metrics["b"].slack_proxy == 1

    a = plan.node("a")
    entry = plan.node("entry")
    assert entry.kind == "subagent"
    assert a.kind == "subagent"


# ── route 环：有界固定点，不发散 ─────────────────────────────────────


def test_route_cycle_converges_to_finite_values():
    plan = _route_cycle()
    metrics = structural_metrics(plan)
    assert set(metrics) == {"entry", "a", "route", "b"}
    for value in metrics.values():
        assert value.upstream_depth >= 0
        assert value.downstream_hops >= 0
        assert value.slack_proxy >= 0
        # 图只有 4 个节点：环上距离必须收敛在有限小值内。
        assert value.upstream_depth <= len(metrics)
        assert value.downstream_hops <= len(metrics)


def test_derive_priority_is_pure_and_deterministic():
    metrics = StructuralMetrics(upstream_depth=2, downstream_hops=1, slack_proxy=0)
    assert derive_priority(metrics, base_priority=0, critical_bonus=3, depth_cap=6) == 5
    off_path = StructuralMetrics(upstream_depth=0, downstream_hops=1, slack_proxy=2)
    assert derive_priority(off_path, base_priority=0, critical_bonus=3, depth_cap=6) == 0


# ── deadline TTL：相对 TTL 随读取时刻递减，剩余 <= 0 发 1 ms ────────


def test_remaining_deadline_ms_ceils_and_never_sends_zero():
    assert remaining_deadline_ms(None, now=10.0) is None
    assert remaining_deadline_ms(10.0, now=8.5) == 1500
    assert remaining_deadline_ms(10.0001, now=10.0) == 1  # ceil 后仍 >= 1
    assert remaining_deadline_ms(10.0, now=10.0) == 1
    assert remaining_deadline_ms(10.0, now=12.0) == 1


def test_serving_overrides_recompute_deadline_per_read():
    clock = {"now": 100.0}
    overrides = WorkflowServingOverrides(
        priority=7,
        deadline_at=101.5,
        prefix_epoch=4,
        clock=lambda: clock["now"],
    )
    assert overrides.priority == 7
    assert overrides.prefix_epoch == 4
    assert overrides.deadline_ms == 1500
    clock["now"] = 100.75
    assert overrides.deadline_ms == 750
    clock["now"] = 102.0
    assert overrides.deadline_ms == 1


def test_serving_overrides_without_deadline_omits_ttl():
    overrides = WorkflowServingOverrides(priority=0, deadline_at=None)
    assert overrides.deadline_ms is None


@pytest.mark.parametrize(
    "base,critical,depth,expected",
    [
        (0, 3, 6, 3),
        (9, 3, 6, 9),
        (2, 0, 6, 2),
    ],
)
def test_derive_priority_boundaries(base, critical, depth, expected):
    metrics = StructuralMetrics(upstream_depth=0, downstream_hops=0, slack_proxy=0)
    assert (
        derive_priority(
            metrics,
            base_priority=base,
            critical_bonus=critical,
            depth_cap=depth,
        )
        == expected
    )
