"""Paired comparison and two-stage gate verdicts for RSI candidates."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from agent.rsi.errors import EvalIntegrityError
from agent.rsi.model import EvaluationResult, GATE_SPLIT, SEALED_SPLIT
from benchmarks.statistics import bootstrap_ci, mcnemar_exact

_EPS = 1e-9


@dataclass(frozen=True)
class GatePolicy:
    max_gate_regressions: int = 0
    min_success_delta: float = 0.0
    require_significance: bool = False
    significance_alpha: float = 0.05
    max_gate_cost_regression_ratio: float | None = None
    max_sealed_regressions: int = 0
    max_sealed_cost_regression_ratio: float | None = None

    def __post_init__(self) -> None:
        for name in ("max_gate_regressions", "max_sealed_regressions"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        for name in ("max_gate_cost_regression_ratio", "max_sealed_cost_regression_ratio"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0
            ):
                raise ValueError(f"{name} must be None or a non-negative number")
        if isinstance(self.require_significance, bool) is False:
            raise ValueError("require_significance must be a boolean")
        if (
            isinstance(self.significance_alpha, bool)
            or not isinstance(self.significance_alpha, (int, float))
            or not (0.0 < float(self.significance_alpha) < 1.0)
        ):
            raise ValueError("significance_alpha must be between 0 and 1")
        if isinstance(self.min_success_delta, bool) or not isinstance(
            self.min_success_delta, (int, float)
        ):
            raise ValueError("min_success_delta must be a number")

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_gate_regressions": self.max_gate_regressions,
            "min_success_delta": self.min_success_delta,
            "require_significance": self.require_significance,
            "significance_alpha": self.significance_alpha,
            "max_gate_cost_regression_ratio": self.max_gate_cost_regression_ratio,
            "max_sealed_regressions": self.max_sealed_regressions,
            "max_sealed_cost_regression_ratio": self.max_sealed_cost_regression_ratio,
        }


@dataclass(frozen=True)
class PairwiseComparison:
    split: str
    parent_playbook_hash: str
    candidate_playbook_hash: str
    n_tasks: int
    improvements: int
    regressions: int
    ties: int
    parent_success_rate: float
    candidate_success_rate: float
    success_delta: float
    mcnemar: dict[str, Any]
    delta_ci: tuple[float, float]
    parent_total_cost_usd: float
    candidate_total_cost_usd: float
    cost_delta_usd: float
    parent_cost_per_resolved_usd: float | None
    candidate_cost_per_resolved_usd: float | None
    cost_per_resolved_delta_usd: float | None
    parent_p95_latency_s: float
    candidate_p95_latency_s: float
    p95_delta_s: float
    parent_chars: int
    candidate_chars: int
    chars_delta: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "split": self.split,
            "parent_playbook_hash": self.parent_playbook_hash,
            "candidate_playbook_hash": self.candidate_playbook_hash,
            "n_tasks": self.n_tasks,
            "improvements": self.improvements,
            "regressions": self.regressions,
            "ties": self.ties,
            "parent_success_rate": self.parent_success_rate,
            "candidate_success_rate": self.candidate_success_rate,
            "success_delta": self.success_delta,
            "mcnemar": dict(self.mcnemar),
            "delta_ci": list(self.delta_ci),
            "parent_total_cost_usd": self.parent_total_cost_usd,
            "candidate_total_cost_usd": self.candidate_total_cost_usd,
            "cost_delta_usd": self.cost_delta_usd,
            "parent_cost_per_resolved_usd": self.parent_cost_per_resolved_usd,
            "candidate_cost_per_resolved_usd": self.candidate_cost_per_resolved_usd,
            "cost_per_resolved_delta_usd": self.cost_per_resolved_delta_usd,
            "parent_p95_latency_s": self.parent_p95_latency_s,
            "candidate_p95_latency_s": self.candidate_p95_latency_s,
            "p95_delta_s": self.p95_delta_s,
            "parent_chars": self.parent_chars,
            "candidate_chars": self.candidate_chars,
            "chars_delta": self.chars_delta,
        }


@dataclass(frozen=True)
class GateVerdict:
    stage: str
    passed: bool
    reasons: tuple[str, ...]
    comparison: PairwiseComparison | None = None
    invalid_task_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "passed": self.passed,
            "reasons": list(self.reasons),
            "invalid_task_ids": list(self.invalid_task_ids),
            "comparison": self.comparison.to_dict() if self.comparison else None,
        }


def compare_evaluations(
    parent: EvaluationResult,
    candidate: EvaluationResult,
    *,
    seed: int = 0,
    parent_chars: int = 0,
    candidate_chars: int = 0,
) -> PairwiseComparison:
    if parent.suite_hash != candidate.suite_hash or parent.split != candidate.split:
        raise EvalIntegrityError(
            "cannot compare evaluations from different suites or splits"
        )
    parent_meta = parent.evaluator_meta
    candidate_meta = candidate.evaluator_meta
    if (
        parent_meta.config_fingerprint != candidate_meta.config_fingerprint
        or parent_meta.schema_version != candidate_meta.schema_version
        or parent_meta.backend != candidate_meta.backend
        or parent_meta.model != candidate_meta.model
        or parent_meta.provider != candidate_meta.provider
        or parent_meta.seed != candidate_meta.seed
        or parent_meta.source_repo_head != candidate_meta.source_repo_head
        or parent_meta.workflow_mode != candidate_meta.workflow_mode
        or parent_meta.max_iterations != candidate_meta.max_iterations
        or parent_meta.timeout_seconds != candidate_meta.timeout_seconds
        or parent_meta.temperature != candidate_meta.temperature
    ):
        raise EvalIntegrityError(
            "cannot compare evaluations with different evaluator metadata"
        )
    parent_map = parent.outcome_map()
    candidate_map = candidate.outcome_map()
    if set(parent_map) != set(candidate_map):
        raise EvalIntegrityError(
            "parent and candidate outcomes cover different task id sets"
        )
    task_ids = sorted(parent_map)
    improvements = 0
    regressions = 0
    per_task_deltas: list[float] = []
    for task_id in task_ids:
        parent_passed = parent_map[task_id].passed
        candidate_passed = candidate_map[task_id].passed
        if candidate_passed and not parent_passed:
            improvements += 1
            per_task_deltas.append(1.0)
        elif parent_passed and not candidate_passed:
            regressions += 1
            per_task_deltas.append(-1.0)
        else:
            per_task_deltas.append(0.0)
    n_tasks = len(task_ids)
    ties = n_tasks - improvements - regressions
    parent_rate = parent.metrics.success_rate
    candidate_rate = candidate.metrics.success_rate
    delta = candidate_rate - parent_rate
    mcnemar = mcnemar_exact(regressions, improvements)
    delta_ci = bootstrap_ci(per_task_deltas, seed=seed)
    parent_cpr = parent.metrics.cost_per_resolved_usd
    candidate_cpr = candidate.metrics.cost_per_resolved_usd
    if parent_cpr is None and candidate_cpr is None:
        cpr_delta = None
    elif parent_cpr is None:
        cpr_delta = candidate_cpr
    elif candidate_cpr is None:
        cpr_delta = -parent_cpr
    else:
        cpr_delta = candidate_cpr - parent_cpr
    return PairwiseComparison(
        split=parent.split,
        parent_playbook_hash=parent.playbook_hash,
        candidate_playbook_hash=candidate.playbook_hash,
        n_tasks=n_tasks,
        improvements=improvements,
        regressions=regressions,
        ties=ties,
        parent_success_rate=parent_rate,
        candidate_success_rate=candidate_rate,
        success_delta=delta,
        mcnemar=mcnemar,
        delta_ci=delta_ci,
        parent_total_cost_usd=parent.metrics.total_cost_usd,
        candidate_total_cost_usd=candidate.metrics.total_cost_usd,
        cost_delta_usd=candidate.metrics.total_cost_usd - parent.metrics.total_cost_usd,
        parent_cost_per_resolved_usd=parent_cpr,
        candidate_cost_per_resolved_usd=candidate_cpr,
        cost_per_resolved_delta_usd=cpr_delta,
        parent_p95_latency_s=parent.metrics.p95_latency_s,
        candidate_p95_latency_s=candidate.metrics.p95_latency_s,
        p95_delta_s=candidate.metrics.p95_latency_s - parent.metrics.p95_latency_s,
        parent_chars=parent_chars,
        candidate_chars=candidate_chars,
        chars_delta=candidate_chars - parent_chars,
    )


def _cost_regressed(
    comparison: PairwiseComparison, ratio: float | None
) -> bool:
    if ratio is None:
        return False
    parent = comparison.parent_cost_per_resolved_usd
    candidate = comparison.candidate_cost_per_resolved_usd
    if parent is None:
        return False
    if candidate is None:
        return True
    return candidate > parent * (1.0 + float(ratio)) + _EPS


def judge_stage(
    stage: Literal["gate", "sealed"],
    parent: EvaluationResult,
    candidate: EvaluationResult,
    policy: GatePolicy,
    *,
    seed: int = 0,
    parent_chars: int = 0,
    candidate_chars: int = 0,
) -> GateVerdict:
    if stage not in {GATE_SPLIT, SEALED_SPLIT}:
        raise ValueError(f"unknown gate stage: {stage!r}")
    comparison = compare_evaluations(
        parent,
        candidate,
        seed=seed,
        parent_chars=parent_chars,
        candidate_chars=candidate_chars,
    )
    invalid_ids = tuple(
        sorted(
            set(parent.invalid_task_ids()) | set(candidate.invalid_task_ids())
        )
    )
    if invalid_ids:
        return GateVerdict(
            stage=stage,
            passed=False,
            reasons=("invalid_outcomes",),
            comparison=comparison,
            invalid_task_ids=invalid_ids,
        )
    reasons: list[str] = []
    if stage == GATE_SPLIT:
        if comparison.regressions > policy.max_gate_regressions:
            reasons.append("gate_regressions")
        if comparison.success_delta <= policy.min_success_delta + _EPS:
            reasons.append("no_success_improvement")
        if policy.require_significance:
            mcnemar = comparison.mcnemar
            if not (
                int(mcnemar.get("n_discordant", 0)) > 0
                and float(mcnemar.get("p_value", 1.0)) <= policy.significance_alpha
            ):
                reasons.append("not_significant")
        if _cost_regressed(comparison, policy.max_gate_cost_regression_ratio):
            reasons.append("cost_regression")
    else:
        if comparison.regressions > policy.max_sealed_regressions:
            reasons.append("sealed_regressions")
        if comparison.success_delta < -_EPS:
            reasons.append("sealed_success_regression")
        if _cost_regressed(comparison, policy.max_sealed_cost_regression_ratio):
            reasons.append("cost_regression")
    return GateVerdict(
        stage=stage,
        passed=not reasons,
        reasons=tuple(reasons),
        comparison=comparison,
        invalid_task_ids=(),
    )
