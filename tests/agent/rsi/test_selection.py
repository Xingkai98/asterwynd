from __future__ import annotations

from agent.rsi.selection import (
    SelectionPoint,
    child_counts,
    is_dominated,
    pareto_front,
    select_parent,
)


def point(cid, success=1.0, cost=0.0, latency=1.0, size=100, children=0):
    return SelectionPoint(
        candidate_id=cid,
        success_rate=success,
        total_cost_usd=cost,
        p95_latency_s=latency,
        playbook_chars=size,
        child_count=children,
    )


def test_pareto_keeps_tradeoff_candidates_and_filters_dominated():
    a = point("a", success=1.0, size=200)
    b = point("b", success=1.0, size=100)
    c = point("c", success=0.5, size=100)
    assert is_dominated(c, b)
    assert is_dominated(a, b) is True  # same success, b smaller => b dominates a
    assert not is_dominated(b, a)
    front = pareto_front([a, b, c])
    assert [p.candidate_id for p in front] == ["b"]

    # Trade-off: higher success but larger size => both on front.
    high = point("high", success=1.0, size=300)
    compact = point("compact", success=0.8, size=50)
    front = pareto_front([high, compact])
    assert {p.candidate_id for p in front} == {"high", "compact"}

    # Cost/latency trade-off
    cheap_slow = point("cheap", success=0.8, cost=0.1, latency=5.0, size=100)
    pricey_fast = point("fast", success=0.8, cost=1.0, latency=1.0, size=100)
    front = pareto_front([cheap_slow, pricey_fast])
    assert {p.candidate_id for p in front} == {"cheap", "fast"}


def test_select_parent_is_deterministic_and_penalizes_child_count():
    a = point("a", 1.0, children=0)
    b = point("b", 1.0, children=3)
    first = select_parent([a, b], seed=4, generation=2)
    second = select_parent([a, b], seed=4, generation=2)
    assert first == second
    picks = [select_parent([a, b], seed=4, generation=g) for g in range(50)]
    assert picks.count("a") > picks.count("b")
    assert select_parent([], seed=1, generation=1) is None


def test_child_counts_helper():
    counts = child_counts(["a", "b", "c"], ["a", "a", None, "b"])
    assert counts == {"a": 2, "b": 1, "c": 0}
