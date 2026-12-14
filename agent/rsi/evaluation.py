"""Evaluation arena, backend adapters, metrics, and cache-key isolation."""

from __future__ import annotations

import subprocess
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from agent.rsi.errors import (
    EvalIntegrityError,
    EvaluatorConfigError,
    EvaluatorExecutionError,
    EvaluatorTamperError,
    PlaybookValidationError,
    RsiError,
    SuiteError,
)
from agent.rsi.model import (
    EvaluationResult,
    EvalMetrics,
    EvaluatorMeta,
    Playbook,
    SPLITS,
    TaskOutcome,
    candidate_id_for_playbook,
    sha256_canonical,
    sha256_text,
)
from agent.rsi.suite import RsiSuite

CACHE_KEY_PREFIX = "eval-cache-v1"
SUPPORTED_BENCHMARK_WORKFLOW_MODES = (None, "dynamic-record")


def compute_metrics(outcomes: tuple[TaskOutcome, ...] | list[TaskOutcome]) -> EvalMetrics:
    n_tasks = len(outcomes)
    passed = [outcome for outcome in outcomes if outcome.passed]
    n_passed = len(passed)
    n_invalid = sum(1 for outcome in outcomes if outcome.invalid)
    n_failed = sum(
        1 for outcome in outcomes if not outcome.passed and not outcome.invalid
    )
    success_rate = (n_passed / n_tasks) if n_tasks else 0.0
    total_cost = sum(float(outcome.cost_usd) for outcome in outcomes)
    cost_per_resolved = (total_cost / n_passed) if n_passed else None
    passed_durations = sorted(float(outcome.duration_s) for outcome in passed)
    if passed_durations:
        index = min(int(len(passed_durations) * 0.95), len(passed_durations) - 1)
        p95 = passed_durations[index]
    else:
        p95 = 0.0
    mean_duration = (
        sum(float(outcome.duration_s) for outcome in outcomes) / n_tasks
        if n_tasks
        else 0.0
    )
    return EvalMetrics(
        n_tasks=n_tasks,
        n_passed=n_passed,
        n_failed=n_failed,
        n_invalid=n_invalid,
        success_rate=success_rate,
        total_cost_usd=total_cost,
        cost_per_resolved_usd=cost_per_resolved,
        p95_latency_s=p95,
        mean_duration_s=mean_duration,
    )


def make_task_outcome_from_result(result: Any, *, model: str = "") -> TaskOutcome:
    """Convert a benchmark ``TaskResult`` into a bounded ``TaskOutcome``."""
    from agent.cost_tracker import compute_cost_cached
    from benchmarks.report import PASS_STATUSES, REPLAY_STATUS
    from benchmarks.statistics import is_valid_round

    status = str(result.status)
    reason = result.reason
    model_name = getattr(result, "model", "") or model
    estimate = compute_cost_cached(
        model_name,
        input_tokens=int(getattr(result, "input_tokens", 0) or 0),
        cache_read_tokens=int(getattr(result, "cache_read_tokens", 0) or 0),
        cache_write_tokens=int(getattr(result, "cache_write_tokens", 0) or 0),
        output_tokens=int(getattr(result, "output_tokens", 0) or 0),
    )
    passed = status in PASS_STATUSES
    invalid = (not is_valid_round(status, reason)) or status == REPLAY_STATUS
    return TaskOutcome(
        task_id=str(result.task_id),
        status=status,
        passed=passed,
        duration_s=float(getattr(result, "duration_seconds", 0.0) or 0.0),
        cost_usd=float(estimate.cost),
        reason=str(reason) if reason is not None else None,
        iterations=int(getattr(result, "iterations", 0) or 0),
        tool_calls=int(getattr(result, "tool_calls", 0) or 0),
        invalid=invalid,
    )


def build_evaluator_meta(
    *,
    backend: str,
    model: str = "",
    provider: str = "",
    seed: int = 0,
    source_repo_head: str | None = None,
    workflow_mode: str | None = None,
    max_iterations: int | None = None,
    timeout_seconds: float | None = None,
    temperature: float | None = None,
) -> EvaluatorMeta:
    meta = EvaluatorMeta(
        backend=backend,
        model=model,
        provider=provider,
        seed=seed,
        source_repo_head=source_repo_head,
        workflow_mode=workflow_mode,
        max_iterations=max_iterations,
        timeout_seconds=timeout_seconds,
        temperature=temperature,
    )
    return replace(meta, config_fingerprint=sha256_canonical(meta.fingerprint_payload()))


def evaluation_cache_key(
    playbook_hash: str,
    suite_hash: str,
    split: str,
    meta: EvaluatorMeta,
) -> str:
    fingerprint = meta.config_fingerprint or sha256_canonical(meta.fingerprint_payload())
    return f"{CACHE_KEY_PREFIX}:{playbook_hash}:{suite_hash}:{split}:{fingerprint}"


def read_cached_evaluation(
    candidate_evaluations: dict[str, dict[str, Any]],
    *,
    cache_key: str,
    playbook_hash: str,
    suite_hash: str,
    split: str,
    meta: EvaluatorMeta,
) -> EvaluationResult | None:
    payload = candidate_evaluations.get(cache_key)
    if not isinstance(payload, dict):
        return None
    try:
        result = EvaluationResult.from_dict(payload)
    except (PlaybookValidationError, TypeError, ValueError):
        return None
    cached_meta = result.evaluator_meta
    recomputed = sha256_canonical(cached_meta.fingerprint_payload())
    if cached_meta.config_fingerprint != recomputed:
        return None
    if (
        result.playbook_hash != playbook_hash
        or result.suite_hash != suite_hash
        or result.split != split
        or cached_meta.schema_version != meta.schema_version
        or cached_meta.backend != meta.backend
        or cached_meta.model != meta.model
        or cached_meta.provider != meta.provider
        or cached_meta.seed != meta.seed
        or cached_meta.source_repo_head != meta.source_repo_head
        or cached_meta.workflow_mode != meta.workflow_mode
        or cached_meta.max_iterations != meta.max_iterations
        or cached_meta.timeout_seconds != meta.timeout_seconds
        or cached_meta.temperature != meta.temperature
        or recomputed != meta.config_fingerprint
    ):
        return None
    return result


@dataclass(frozen=True)
class BackendEvaluation:
    outcomes: tuple[TaskOutcome, ...]
    run_dir: Path | None = None
    extra_meta: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class EvaluationBackend(Protocol):
    name: str

    def meta_fields(self) -> dict[str, Any]:
        ...

    async def evaluate(
        self,
        playbook: Playbook,
        suite: RsiSuite,
        split: str,
        *,
        seed: int,
        run_id: str,
    ) -> BackendEvaluation:
        ...


class SyntheticArenaBackend:
    """Deterministic offline wiring smoke backend (not a quality benchmark)."""

    name = "synthetic"

    def meta_fields(self) -> dict[str, Any]:
        return {
            "model": "",
            "provider": "",
            "source_repo_head": None,
            "workflow_mode": None,
            "max_iterations": None,
            "timeout_seconds": None,
            "temperature": None,
        }

    async def evaluate(
        self,
        playbook: Playbook,
        suite: RsiSuite,
        split: str,
        *,
        seed: int,
        run_id: str,
    ) -> BackendEvaluation:
        covered = len(playbook.covered_mutable_sections()) >= 2
        outcomes: list[TaskOutcome] = []
        for task_id in suite.task_ids(split):
            digest = sha256_text(f"{task_id}:{seed}")
            duration = round(0.05 + (int(digest[:4], 16) % 50) / 1000.0, 4)
            outcomes.append(
                TaskOutcome(
                    task_id=task_id,
                    status="passed" if covered else "failed",
                    passed=covered,
                    duration_s=duration,
                    cost_usd=0.0,
                    reason=None if covered else "synthetic_missing_guidance",
                    iterations=1,
                    tool_calls=0,
                    invalid=False,
                )
            )
        return BackendEvaluation(outcomes=tuple(outcomes), run_dir=None)


def _git_head(source_repo: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=source_repo,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else None


class BenchmarkArenaBackend:
    """Runs candidate playbooks through the existing benchmark runner."""

    name = "benchmark"

    def __init__(
        self,
        *,
        source_repo: str | Path,
        runs_dir: str | Path,
        runner_factory: Callable[[Playbook], Any],
        agent_name: str = "asterwynd",
        model: str = "",
        provider: str = "",
        workflow_mode: str | None = None,
        max_iterations: int | None = None,
        timeout_seconds: float | None = None,
        temperature: float | None = None,
        parallel: int = 1,
    ) -> None:
        if workflow_mode not in SUPPORTED_BENCHMARK_WORKFLOW_MODES:
            raise EvaluatorConfigError(
                f"workflow_mode {workflow_mode!r} bypasses the root AgentLoop; "
                "playbook evaluation supports only None or 'dynamic-record'"
            )
        self.source_repo = Path(source_repo).expanduser().resolve()
        self.runs_dir = Path(runs_dir).expanduser().resolve()
        self.runner_factory = runner_factory
        self.agent_name = agent_name
        self.model = model
        self.provider = provider
        self.workflow_mode = workflow_mode
        self.max_iterations = max_iterations
        self.timeout_seconds = timeout_seconds
        self.temperature = temperature
        self.parallel = parallel
        self.source_repo_head = _git_head(self.source_repo)

    def meta_fields(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "provider": self.provider,
            "source_repo_head": self.source_repo_head,
            "workflow_mode": self.workflow_mode,
            "max_iterations": self.max_iterations,
            "timeout_seconds": self.timeout_seconds,
            "temperature": self.temperature,
        }

    async def evaluate(
        self,
        playbook: Playbook,
        suite: RsiSuite,
        split: str,
        *,
        seed: int,
        run_id: str,
    ) -> BackendEvaluation:
        from benchmarks.report import collect_run_results
        from benchmarks.runner import BenchmarkRunner

        runner = self.runner_factory(playbook)
        benchmark_runner = BenchmarkRunner(
            agent_runner=runner,
            source_repo=self.source_repo,
            runs_dir=self.runs_dir,
            agent_name=self.agent_name,
            model=self.model,
            mode="build",
            parallel=self.parallel,
            timeout_seconds=self.timeout_seconds,
            max_iterations=self.max_iterations,
            provider=self.provider,
            workflow_mode=self.workflow_mode,
            temperature=self.temperature,
        )
        try:
            await benchmark_runner.run_all(
                suite.tasks_dir,
                run_id=run_id,
                seed=seed,
                task_ids=set(suite.task_ids(split)),
            )
        finally:
            close = getattr(runner, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:  # noqa: BLE001 - close is best effort
                    pass
        run_dir = self.runs_dir / run_id
        results = collect_run_results(run_dir)
        outcomes = tuple(
            make_task_outcome_from_result(result, model=self.model) for result in results
        )
        return BackendEvaluation(outcomes=outcomes, run_dir=run_dir)


class Arena:
    """Evaluates a playbook against one split with pre/post tamper checks."""

    def __init__(
        self,
        suite: RsiSuite,
        backend: EvaluationBackend,
        *,
        seed: int = 0,
    ) -> None:
        self.suite = suite
        self.backend = backend
        self.seed = int(seed)
        fields = dict(backend.meta_fields())
        self.meta = build_evaluator_meta(
            backend=backend.name,
            model=str(fields.get("model") or ""),
            provider=str(fields.get("provider") or ""),
            seed=self.seed,
            source_repo_head=fields.get("source_repo_head"),
            workflow_mode=fields.get("workflow_mode"),
            max_iterations=fields.get("max_iterations"),
            timeout_seconds=fields.get("timeout_seconds"),
            temperature=fields.get("temperature"),
        )

    def cache_key(self, playbook: Playbook, split: str) -> str:
        return evaluation_cache_key(
            playbook.content_hash(),
            self.suite.suite_hash,
            split,
            self.meta,
        )

    async def evaluate(self, playbook: Playbook, split: str) -> EvaluationResult:
        if split not in SPLITS:
            raise SuiteError(f"unknown split: {split!r}")
        playbook.validate_structure()
        expected_hash = self.suite.suite_hash
        before_hash = self.suite.recompute_hash()
        if before_hash != expected_hash:
            raise EvaluatorTamperError(
                "task tree snapshot changed before evaluation",
                expected=expected_hash,
                before=before_hash,
                after=None,
            )
        run_id = (
            f"{expected_hash[:8]}-{split}-{playbook.content_hash()[:8]}-"
            f"{uuid.uuid4().hex[:8]}"
        )
        try:
            backend_result = await self.backend.evaluate(
                playbook,
                self.suite,
                split,
                seed=self.seed,
                run_id=run_id,
            )
        except EvaluatorTamperError:
            raise
        except RsiError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize backend failures
            raise EvaluatorExecutionError(
                f"evaluation backend {self.backend.name!r} failed: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        after_hash = self.suite.recompute_hash()
        if after_hash != expected_hash or after_hash != before_hash:
            raise EvaluatorTamperError(
                "task tree snapshot changed during evaluation",
                expected=expected_hash,
                before=before_hash,
                after=after_hash,
            )
        expected_task_ids = self.suite.task_ids(split)
        expected_set = set(expected_task_ids)
        outcomes = list(backend_result.outcomes)
        task_ids = [outcome.task_id for outcome in outcomes]
        if len(task_ids) != len(set(task_ids)):
            raise EvalIntegrityError(
                f"duplicate task outcomes returned for split {split!r}: {task_ids}"
            )
        got_set = set(task_ids)
        if got_set != expected_set:
            missing = sorted(expected_set - got_set)
            extra = sorted(got_set - expected_set)
            raise EvalIntegrityError(
                f"outcome task id mismatch for split {split!r}: "
                f"missing={missing} extra={extra}"
            )
        order = {task_id: index for index, task_id in enumerate(expected_task_ids)}
        ordered_outcomes = tuple(sorted(outcomes, key=lambda item: order[item.task_id]))
        metrics = compute_metrics(ordered_outcomes)
        return EvaluationResult(
            playbook_hash=playbook.content_hash(),
            suite_hash=expected_hash,
            split=split,
            outcomes=ordered_outcomes,
            metrics=metrics,
            evaluator_meta=self.meta,
            run_dir=(
                str(backend_result.run_dir) if backend_result.run_dir is not None else None
            ),
        )


def candidate_id(playbook: Playbook) -> str:
    return candidate_id_for_playbook(playbook)
