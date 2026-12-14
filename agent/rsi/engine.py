"""End-to-end bounded RSI evolution engine."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from agent.rsi.errors import (
    EvalIntegrityError,
    EvaluatorConfigError,
    EvaluatorExecutionError,
    EvaluatorTamperError,
    MutationError,
    ReflectionError,
    SuiteError,
)
from agent.rsi.evaluation import (
    Arena,
    read_cached_evaluation,
)
from agent.rsi.gate import GatePolicy, judge_stage
from agent.rsi.guard import apply_proposal
from agent.rsi.mining import mine_path, mine_paths
from agent.rsi.model import (
    TRAIN_SPLIT,
    GATE_SPLIT,
    SEALED_SPLIT,
    CandidateRecord,
    EvaluationResult,
    ExperienceRecord,
    PlaybookConfig,
    candidate_id_for_playbook,
)
from agent.rsi.selection import (
    PARENT_POOL_STATUSES,
    SelectionPoint,
    child_counts,
    select_parent,
)
from agent.rsi.store import EvolutionStore

logger = logging.getLogger("asterwynd.rsi.engine")


@dataclass(frozen=True)
class EvolutionResult:
    run_id: str
    report_path: Path
    markdown_path: Path
    active_before: str
    active_after: str
    generations_run: int
    stopped_reason: str | None
    tampered: bool
    excluded_overlap_count: int
    synthetic_not_quality_evidence: bool
    candidates: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "report_path": str(self.report_path),
            "markdown_path": str(self.markdown_path),
            "active_before": self.active_before,
            "active_after": self.active_after,
            "generations_run": self.generations_run,
            "stopped_reason": self.stopped_reason,
            "tampered": self.tampered,
            "excluded_overlap_count": self.excluded_overlap_count,
            "synthetic_not_quality_evidence": self.synthetic_not_quality_evidence,
            "candidates": list(self.candidates),
        }


def select_reflector_experiences(
    store: EvolutionStore,
    suite: Any,
    *,
    limit: int = 20,
) -> tuple[list[ExperienceRecord], int]:
    """Authoritative deterministic train experience list + overlap exclusion count."""
    records = store.list_experiences(split=TRAIN_SPLIT)
    excluded_ids = suite.excluded_from_reflection_task_ids()
    filtered: list[ExperienceRecord] = []
    for record in records:
        if set(record.task_ids) & excluded_ids:
            continue
        filtered.append(record)
    excluded_count = len(records) - len(filtered)
    ordered = sorted(filtered, key=lambda item: (-item.occurrences, item.id))
    return ordered[: max(0, int(limit))], excluded_count


def _evaluation_summary_from_candidate(
    candidate: CandidateRecord,
) -> dict[str, dict[str, Any]]:
    by_split: dict[str, dict[str, Any]] = {}
    for key, payload in candidate.evaluations.items():
        if not isinstance(payload, dict):
            continue
        metrics = payload.get("metrics")
        if not isinstance(metrics, dict):
            continue
        parts = key.split(":")
        split = parts[3] if len(parts) >= 5 else ""
        backend = (payload.get("evaluator_meta") or {}).get("backend", "")
        by_split[split] = {
            "success_rate": metrics.get("success_rate"),
            "n_tasks": metrics.get("n_tasks"),
            "n_passed": metrics.get("n_passed"),
            "total_cost_usd": metrics.get("total_cost_usd"),
            "p95_latency_s": metrics.get("p95_latency_s"),
            "backend": backend,
        }
    return by_split


class EvolutionEngine:
    def __init__(
        self,
        store: EvolutionStore,
        suite: Any,
        arena: Arena,
        reflector: Any,
        *,
        policy: GatePolicy | None = None,
        playbook_config: PlaybookConfig | None = None,
        max_generations: int = 3,
        seed: int = 0,
        auto_promote: bool = False,
        experience_limit: int = 20,
        max_mutations: int = 3,
        mine_after_train_eval: bool = True,
        time_source=None,
    ) -> None:
        if isinstance(max_generations, bool) or not isinstance(max_generations, int) or max_generations < 1:
            raise ValueError("max_generations must be a positive integer")
        if isinstance(experience_limit, bool) or not isinstance(experience_limit, int) or experience_limit < 1:
            raise ValueError("experience_limit must be a positive integer")
        self.store = store
        self.suite = suite
        self.arena = arena
        self.reflector = reflector
        self.policy = policy or GatePolicy()
        self.playbook_config = playbook_config or PlaybookConfig()
        self.max_generations = max_generations
        self.seed = int(seed)
        self.auto_promote = bool(auto_promote)
        self.experience_limit = experience_limit
        self.max_mutations = max_mutations
        self.mine_after_train_eval = mine_after_train_eval
        self.time_source = time_source

    def _now(self) -> str:
        return self.store.now_iso()

    async def _ensure_eval(
        self,
        candidate_id: str,
        split: str,
        *,
        allow_mine: bool,
    ) -> tuple[CandidateRecord, EvaluationResult]:
        candidate = self.store.load_candidate(candidate_id)
        cache_key = self.arena.cache_key(candidate.playbook, split)
        cached = read_cached_evaluation(
            candidate.evaluations,
            cache_key=cache_key,
            playbook_hash=candidate.playbook.content_hash(),
            suite_hash=self.suite.suite_hash,
            split=split,
            meta=self.arena.meta,
        )
        if cached is not None:
            return candidate, cached
        result = await self.arena.evaluate(candidate.playbook, split)
        evaluations = dict(candidate.evaluations)
        evaluations[cache_key] = result.to_dict()
        candidate = candidate.with_updates(
            evaluations=evaluations,
            updated_at=self._now(),
        )
        self.store.save_candidate(candidate)
        self.store.append_event(
            "candidate_evaluated",
            candidate_id=candidate.id,
            data={
                "split": split,
                "success_rate": result.metrics.success_rate,
                "n_tasks": result.metrics.n_tasks,
                "n_passed": result.metrics.n_passed,
                "total_cost_usd": result.metrics.total_cost_usd,
                "p95_latency_s": result.metrics.p95_latency_s,
                "backend": result.backend,
                "run_dir": result.run_dir,
                "cache_key": cache_key,
            },
        )
        if (
            split == TRAIN_SPLIT
            and allow_mine
            and self.mine_after_train_eval
            and result.run_dir
        ):
            batch = mine_path(
                result.run_dir,
                split=TRAIN_SPLIT,
                time_source=self.time_source,
            )
            added, merged = self.store.upsert_experiences(batch.records)
            self.store.append_event(
                "experiences_mined",
                candidate_id=candidate.id,
                data={
                    "split": TRAIN_SPLIT,
                    "run_dir": result.run_dir,
                    "files_scanned": batch.files_scanned,
                    "records": len(batch.records),
                    "added": added,
                    "merged": merged,
                    "skipped": list(batch.skipped),
                },
            )
        return candidate, result

    async def run(
        self,
        *,
        experience_paths: Iterable[str | Path] | None = None,
        run_id: str | None = None,
    ) -> EvolutionResult:
        run_id = run_id or (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        started_at = self._now()
        root = self.store.ensure_root()
        state = self.store.load_state()
        active_before = state["active_candidate_id"]
        skipped_exp: list[str] = []
        mine_stats: dict[str, Any] = {}
        if experience_paths:
            batch = mine_paths(
                list(experience_paths),
                split=TRAIN_SPLIT,
                time_source=self.time_source,
            )
            added, merged = self.store.upsert_experiences(batch.records)
            skipped_exp = list(batch.skipped)
            mine_stats = {
                "files_scanned": batch.files_scanned,
                "records": len(batch.records),
                "added": added,
                "merged": merged,
            }
            self.store.append_event(
                "experiences_mined",
                candidate_id=active_before,
                data={"split": TRAIN_SPLIT, **mine_stats, "skipped": skipped_exp},
            )

        self.store.append_event(
            "evolution_started",
            candidate_id=active_before,
            data={
                "run_id": run_id,
                "suite_hash": self.suite.suite_hash,
                "seed": self.seed,
                "max_generations": self.max_generations,
                "policy": self.policy.to_dict(),
                "auto_promote": self.auto_promote,
                "proposer": getattr(self.reflector, "name", type(self.reflector).__name__),
                "evaluator": self.arena.meta.to_dict(),
            },
        )

        stopped_reason: str | None = None
        tampered = False
        generations_run = 0
        excluded_overlap_count = 0
        try:
            # Ensure root and active train evaluations before parent selection.
            root_record, _ = await self._ensure_eval(
                root.id, TRAIN_SPLIT, allow_mine=True
            )
            if active_before != root_record.id:
                await self._ensure_eval(active_before, TRAIN_SPLIT, allow_mine=True)

            for generation in range(1, self.max_generations + 1):
                experiences, excluded_overlap_count = select_reflector_experiences(
                    self.store,
                    self.suite,
                    limit=self.experience_limit,
                )
                if not experiences:
                    stopped_reason = "no_experiences"
                    self.store.append_event(
                        "evolution_stopped",
                        candidate_id=active_before,
                        data={
                            "run_id": run_id,
                            "stopped_reason": stopped_reason,
                            "excluded_overlap_count": excluded_overlap_count,
                        },
                    )
                    break

                all_candidates, _diagnostics = self.store.list_candidates()
                child_map = child_counts(
                    [candidate.id for candidate in all_candidates],
                    [candidate.parent_id for candidate in all_candidates],
                )
                points: list[SelectionPoint] = []
                for existing in all_candidates:
                    if existing.id != root_record.id and existing.status not in PARENT_POOL_STATUSES:
                        continue
                    try:
                        existing_record, train_eval = await self._ensure_eval(
                            existing.id, TRAIN_SPLIT, allow_mine=True
                        )
                    except EvaluatorTamperError:
                        raise
                    points.append(
                        SelectionPoint(
                            candidate_id=existing_record.id,
                            success_rate=train_eval.metrics.success_rate,
                            total_cost_usd=train_eval.metrics.total_cost_usd,
                            p95_latency_s=train_eval.metrics.p95_latency_s,
                            playbook_chars=existing_record.playbook.char_count,
                            child_count=child_map.get(existing_record.id, 0),
                            generation=existing_record.generation,
                            status=existing_record.status,
                        )
                    )
                parent_id = select_parent(points, seed=self.seed, generation=generation)
                if parent_id is None:
                    parent = root_record
                else:
                    parent = self.store.load_candidate(parent_id)

                try:
                    proposal = await self.reflector.propose(
                        parent.playbook,
                        experiences,
                        max_mutations=self.max_mutations,
                    )
                except ReflectionError as exc:
                    stopped_reason = "proposal_failed"
                    self.store.append_event(
                        "proposal_failed",
                        candidate_id=parent.id,
                        data={
                            "run_id": run_id,
                            "generation": generation,
                            "error": str(exc),
                            "proposer": getattr(self.reflector, "name", "unknown"),
                        },
                    )
                    break

                if not proposal.mutations:
                    stopped_reason = "no_new_mutations"
                    self.store.append_event(
                        "proposal_empty",
                        candidate_id=parent.id,
                        data={"run_id": run_id, "generation": generation},
                    )
                    break

                allowed_ids = frozenset(experience.id for experience in experiences)
                try:
                    applied = apply_proposal(
                        parent.playbook,
                        proposal,
                        allowed_experience_ids=allowed_ids,
                        config=self.playbook_config,
                        generation=generation,
                    )
                except MutationError as exc:
                    stopped_reason = "proposal_rejected"
                    self.store.append_event(
                        "proposal_rejected",
                        candidate_id=parent.id,
                        data={
                            "run_id": run_id,
                            "generation": generation,
                            "code": exc.code,
                            "message": exc.message,
                        },
                    )
                    break

                new_playbook = applied.playbook
                candidate_id = candidate_id_for_playbook(new_playbook)
                if self.store.candidate_exists(candidate_id):
                    stopped_reason = "duplicate_candidate"
                    self.store.append_event(
                        "duplicate_candidate",
                        candidate_id=candidate_id,
                        data={
                            "run_id": run_id,
                            "generation": generation,
                            "parent_id": parent.id,
                        },
                    )
                    break
                now = self._now()
                evidence_ids = tuple(
                    dict.fromkeys(
                        evidence_id
                        for mutation in applied.mutations
                        for evidence_id in mutation.evidence_ids
                    )
                )
                candidate = CandidateRecord(
                    id=candidate_id,
                    parent_id=parent.id,
                    generation=generation,
                    playbook=new_playbook,
                    status="proposed",
                    mutations=applied.mutations,
                    rationale=proposal.rationale,
                    proposer=proposal.proposer,
                    evidence_ids=evidence_ids,
                    created_at=now,
                    updated_at=now,
                    evaluations={},
                )
                self.store.save_candidate(candidate)
                self.store.append_event(
                    "candidate_proposed",
                    candidate_id=candidate.id,
                    data={
                        "run_id": run_id,
                        "parent_id": parent.id,
                        "generation": generation,
                        "mutation_count": len(applied.mutations),
                        "proposer": proposal.proposer,
                        "rationale": proposal.rationale,
                    },
                )
                generations_run = generation

                candidate, _train_eval = await self._ensure_eval(
                    candidate.id, TRAIN_SPLIT, allow_mine=True
                )
                parent, parent_gate = await self._ensure_eval(
                    parent.id, GATE_SPLIT, allow_mine=False
                )
                candidate, candidate_gate = await self._ensure_eval(
                    candidate.id, GATE_SPLIT, allow_mine=False
                )
                gate_verdict = judge_stage(
                    GATE_SPLIT,
                    parent_gate,
                    candidate_gate,
                    self.policy,
                    seed=self.seed,
                    parent_chars=parent.playbook.char_count,
                    candidate_chars=candidate.playbook.char_count,
                )
                candidate = candidate.with_updates(
                    gate_verdict=gate_verdict.to_dict(),
                    updated_at=self._now(),
                )
                if not gate_verdict.passed:
                    candidate = candidate.with_updates(
                        status="rejected", updated_at=self._now()
                    )
                    self.store.save_candidate(candidate)
                    self.store.append_event(
                        "candidate_rejected",
                        candidate_id=candidate.id,
                        data={
                            "run_id": run_id,
                            "stage": GATE_SPLIT,
                            "reasons": list(gate_verdict.reasons),
                            "comparison": (
                                gate_verdict.comparison.to_dict()
                                if gate_verdict.comparison
                                else None
                            ),
                        },
                    )
                    continue
                self.store.save_candidate(candidate)

                parent, parent_sealed = await self._ensure_eval(
                    parent.id, SEALED_SPLIT, allow_mine=False
                )
                candidate, candidate_sealed = await self._ensure_eval(
                    candidate.id, SEALED_SPLIT, allow_mine=False
                )
                sealed_verdict = judge_stage(
                    SEALED_SPLIT,
                    parent_sealed,
                    candidate_sealed,
                    self.policy,
                    seed=self.seed,
                    parent_chars=parent.playbook.char_count,
                    candidate_chars=candidate.playbook.char_count,
                )
                candidate = candidate.with_updates(
                    sealed_verdict=sealed_verdict.to_dict(),
                    updated_at=self._now(),
                )
                if not sealed_verdict.passed:
                    candidate = candidate.with_updates(
                        status="rejected", updated_at=self._now()
                    )
                    self.store.save_candidate(candidate)
                    self.store.append_event(
                        "candidate_rejected",
                        candidate_id=candidate.id,
                        data={
                            "run_id": run_id,
                            "stage": SEALED_SPLIT,
                            "reasons": list(sealed_verdict.reasons),
                            "comparison": (
                                sealed_verdict.comparison.to_dict()
                                if sealed_verdict.comparison
                                else None
                            ),
                        },
                    )
                    continue

                candidate = candidate.with_updates(
                    status="eligible", updated_at=self._now()
                )
                self.store.save_candidate(candidate)
                self.store.append_event(
                    "candidate_eligible",
                    candidate_id=candidate.id,
                    data={
                        "run_id": run_id,
                        "gate_reasons": list(gate_verdict.reasons),
                        "sealed_reasons": list(sealed_verdict.reasons),
                    },
                )
                if self.auto_promote:
                    self.store.promote(candidate.id, auto=True)
            else:
                if stopped_reason is None:
                    stopped_reason = None

            # If no loop break set a terminal reason after max generations.
        except EvaluatorTamperError as exc:
            tampered = True
            stopped_reason = "evaluator_tampered"
            self.store.append_event(
                "evaluator_tampered",
                candidate_id=active_before,
                data={
                    "run_id": run_id,
                    "error": str(exc),
                    "expected": exc.expected,
                    "before": exc.before,
                    "after": exc.after,
                },
            )
        except (
            EvalIntegrityError,
            EvaluatorConfigError,
            EvaluatorExecutionError,
            SuiteError,
        ) as exc:
            stopped_reason = "evaluator_error"
            self.store.append_event(
                "evaluator_error",
                candidate_id=active_before,
                data={"run_id": run_id, "error": str(exc), "type": type(exc).__name__},
            )

        if stopped_reason is not None and not any(
            event.get("event_type") == "evolution_stopped"
            and event.get("data", {}).get("run_id") == run_id
            for event in self.store.read_events()[-5:]
        ):
            self.store.append_event(
                "evolution_stopped",
                candidate_id=active_before,
                data={
                    "run_id": run_id,
                    "stopped_reason": stopped_reason,
                    "tampered": tampered,
                    "excluded_overlap_count": excluded_overlap_count,
                },
            )
        elif stopped_reason is None:
            self.store.append_event(
                "evolution_stopped",
                candidate_id=active_before,
                data={
                    "run_id": run_id,
                    "stopped_reason": None,
                    "tampered": tampered,
                    "excluded_overlap_count": excluded_overlap_count,
                },
            )

        active_after = self.store.active_candidate().id
        finished_at = self._now()
        all_candidates, diagnostics = self.store.list_candidates()
        candidate_summaries: list[dict[str, Any]] = []
        for candidate in sorted(
            all_candidates, key=lambda item: (item.generation, item.id)
        ):
            candidate_summaries.append(
                {
                    "id": candidate.id,
                    "parent_id": candidate.parent_id,
                    "generation": candidate.generation,
                    "status": candidate.status,
                    "proposer": candidate.proposer,
                    "rationale": candidate.rationale,
                    "mutation_count": len(candidate.mutations),
                    "mutations": [mutation.to_dict() for mutation in candidate.mutations],
                    "evidence_ids": list(candidate.evidence_ids),
                    "playbook_hash": candidate.playbook.content_hash(),
                    "playbook_chars": candidate.playbook.char_count,
                    "entry_count": len(candidate.playbook.entries),
                    "created_at": candidate.created_at,
                    "updated_at": candidate.updated_at,
                    "evaluations": _evaluation_summary_from_candidate(candidate),
                    "gate_verdict": candidate.gate_verdict,
                    "sealed_verdict": candidate.sealed_verdict,
                }
            )
        synthetic = self.arena.backend.name == "synthetic"
        events = self.store.read_events()
        report: dict[str, Any] = {
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "seed": self.seed,
            "suite": {
                "name": self.suite.name,
                "suite_hash": self.suite.suite_hash,
                "task_tree_hash": self.suite.task_tree_hash,
                "tasks_dir": str(self.suite.tasks_dir),
                "splits": {
                    split: list(self.suite.task_ids(split))
                    for split in (TRAIN_SPLIT, GATE_SPLIT, SEALED_SPLIT)
                },
            },
            "evaluator": {
                **self.arena.meta.to_dict(),
                "synthetic_not_quality_evidence": synthetic,
            },
            "proposer": getattr(self.reflector, "name", type(self.reflector).__name__),
            "policy": self.policy.to_dict(),
            "max_generations": self.max_generations,
            "generations_run": generations_run,
            "active_before": active_before,
            "active_after": active_after,
            "stopped_reason": stopped_reason,
            "tampered": tampered,
            "excluded_overlap_count": excluded_overlap_count,
            "synthetic_not_quality_evidence": synthetic,
            "mining": mine_stats,
            "skipped_experience_paths": skipped_exp,
            "candidates": candidate_summaries,
            "events_count": len(events),
            "diagnostics": diagnostics,
        }
        markdown = _render_report_markdown(report)
        report_path, markdown_path = self.store.write_run_report(
            run_id, report, markdown
        )
        return EvolutionResult(
            run_id=run_id,
            report_path=report_path,
            markdown_path=markdown_path,
            active_before=active_before,
            active_after=active_after,
            generations_run=generations_run,
            stopped_reason=stopped_reason,
            tampered=tampered,
            excluded_overlap_count=excluded_overlap_count,
            synthetic_not_quality_evidence=synthetic,
            candidates=tuple(candidate_summaries),
        )


def _fmt_rate(value: Any) -> str:
    if isinstance(value, (int, float)):
        return f"{value:.2f}"
    return "-"


def _render_report_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# RSI Playbook Evolution Report: {report['run_id']}",
        "",
        f"- Suite: `{report['suite']['name']}` (`{report['suite']['suite_hash']}`)",
        f"- Evaluator: `{report['evaluator']['backend']}` "
        f"(model={report['evaluator'].get('model') or '-'}, "
        f"provider={report['evaluator'].get('provider') or '-'}, "
        f"seed={report['seed']})",
        f"- Proposer: `{report['proposer']}`",
        f"- Active before: `{report['active_before']}`",
        f"- Active after: `{report['active_after']}`",
        f"- Generations run: {report['generations_run']} / {report['max_generations']}",
        f"- Stopped reason: {report['stopped_reason'] or '-'}",
        f"- Tampered: {report['tampered']}",
        f"- Excluded overlap experiences: {report['excluded_overlap_count']}",
    ]
    if report.get("synthetic_not_quality_evidence"):
        lines.append(
            "- **Note**: synthetic backend is an offline wiring smoke; its scores are "
            "not evidence of real model quality."
        )
    lines.extend(
        [
            "",
            "## Candidates",
            "",
            "| Candidate | Parent | Gen | Status | Mutations | Train | Gate | Sealed | Reasons |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for candidate in report["candidates"]:
        evals = candidate.get("evaluations") or {}
        reasons: list[str] = []
        for stage in ("gate", "sealed"):
            verdict = candidate.get(f"{stage}_verdict")
            if isinstance(verdict, dict) and verdict.get("reasons"):
                reasons.extend(f"{stage}:{r}" for r in verdict["reasons"])
        lines.append(
            "| {id} | {parent} | {gen} | {status} | {muts} | {train} | {gate} | {sealed} | {reasons} |".format(
                id=candidate["id"],
                parent=candidate.get("parent_id") or "-",
                gen=candidate["generation"],
                status=candidate["status"],
                muts=candidate["mutation_count"],
                train=_fmt_rate(evals.get("train", {}).get("success_rate")),
                gate=_fmt_rate(evals.get("gate", {}).get("success_rate")),
                sealed=_fmt_rate(evals.get("sealed", {}).get("success_rate")),
                reasons=", ".join(reasons) or "-",
            )
        )
    lines.extend(
        [
            "",
            "## Split task ids",
            "",
        ]
    )
    for split in (TRAIN_SPLIT, GATE_SPLIT, SEALED_SPLIT):
        lines.append(
            f"- `{split}`: " + ", ".join(report["suite"]["splits"][split])
        )
    lines.append("")
    return "\n".join(lines)
