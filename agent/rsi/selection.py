"""Pareto-front archive selection and DGM-style parent sampling."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Iterable, Sequence

_EPS = 1e-9

PARENT_POOL_STATUSES = frozenset({"promoted", "eligible", "superseded", "rolled_back"})


@dataclass(frozen=True)
class SelectionPoint:
    candidate_id: str
    success_rate: float
    total_cost_usd: float
    p95_latency_s: float
    playbook_chars: int
    child_count: int = 0
    generation: int = 0
    status: str = "promoted"


def is_dominated(a: SelectionPoint, b: SelectionPoint) -> bool:
    """Whether ``b`` Pareto-dominates ``a``.

    Objectives: maximize success_rate; minimize total_cost_usd,
    p95_latency_s, playbook_chars.
    """
    ge = a.success_rate <= b.success_rate + _EPS
    cost_ok = a.total_cost_usd >= b.total_cost_usd - _EPS
    latency_ok = a.p95_latency_s >= b.p95_latency_s - _EPS
    size_ok = a.playbook_chars >= b.playbook_chars - _EPS
    if not (ge and cost_ok and latency_ok and size_ok):
        return False
    strictly_better = (
        b.success_rate > a.success_rate + _EPS
        or b.total_cost_usd < a.total_cost_usd - _EPS
        or b.p95_latency_s < a.p95_latency_s - _EPS
        or b.playbook_chars < a.playbook_chars - _EPS
    )
    return strictly_better


def pareto_front(points: Sequence[SelectionPoint]) -> list[SelectionPoint]:
    ordered = sorted(points, key=lambda point: point.candidate_id)
    return [
        point
        for point in ordered
        if not any(
            other is not point and is_dominated(point, other) for other in ordered
        )
    ]


def select_parent(
    points: Sequence[SelectionPoint],
    *,
    seed: int,
    generation: int,
) -> str | None:
    """Deterministically sample a parent from the Pareto front.

    Weight is ``(0.1 + success_rate) / (1 + child_count)`` (DGM-style inverse
    child weighting with an exploration floor).
    """
    front = pareto_front(points)
    if not front:
        return None
    rng = random.Random(int(seed) + int(generation))
    weights = [
        (0.1 + max(0.0, min(1.0, point.success_rate))) / (1.0 + point.child_count)
        for point in front
    ]
    total = sum(weights)
    if total <= 0:
        return front[0].candidate_id
    pick = rng.random() * total
    cumulative = 0.0
    for point, weight in zip(front, weights):
        cumulative += weight
        if pick <= cumulative:
            return point.candidate_id
    return front[-1].candidate_id


def child_counts(candidate_ids: Iterable[str], parent_ids: Iterable[str | None]) -> dict[str, int]:
    counts = {candidate_id: 0 for candidate_id in candidate_ids}
    for parent_id in parent_ids:
        if parent_id is not None and parent_id in counts:
            counts[parent_id] += 1
    return counts
