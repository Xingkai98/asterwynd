from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.rsi.engine import EvolutionEngine, select_reflector_experiences
from agent.rsi.errors import ReflectionError
from agent.rsi.evaluation import Arena, BackendEvaluation, SyntheticArenaBackend
from agent.rsi.gate import GatePolicy
from agent.rsi.model import (
    ExperienceRecord,
    Proposal,
    Mutation,
    TaskOutcome,
    PlaybookConfig,
    default_root_playbook,
)
from agent.rsi.reflector import HeuristicReflector
from agent.rsi.store import EvolutionStore
from agent.rsi.suite import load_suite


def make_suite(
    tmp_path: Path,
    splits=None,
    *,
    name="rsi-suite",
):
    splits = splits or {
        "train": ["t1", "t2"],
        "gate": ["g1", "g2"],
        "sealed": ["s1", "s2"],
    }
    tasks_dir = tmp_path / "tasks"
    for ids in splits.values():
        for task_id in ids:
            d = tasks_dir / task_id
            d.mkdir(parents=True, exist_ok=True)
            (d / "task.json").write_text(
                json.dumps(
                    {
                        "id": task_id,
                        "repo": "local",
                        "base_commit": "abc",
                        "problem_statement_file": "issue.md",
                        "test_command": "true",
                    }
                ),
                encoding="utf-8",
            )
            (d / "issue.md").write_text(f"task {task_id}", encoding="utf-8")
    manifest = tmp_path / "suite.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": name,
                "tasks_dir": "tasks",
                "splits": splits,
            }
        ),
        encoding="utf-8",
    )
    return load_suite(manifest)


def outcome(task_id: str, passed: bool, *, invalid: bool = False, status: str | None = None):
    return TaskOutcome(
        task_id=task_id,
        status=status or ("passed" if passed else "failed"),
        passed=passed,
        duration_s=1.0,
        cost_usd=0.0,
        reason=None if passed else "synthetic_failure",
        iterations=1,
        invalid=invalid,
    )


class ControlledBackend:
    name = "synthetic"

    def __init__(self, result_fn, *, run_dir_factory=None):
        self.result_fn = result_fn
        self.run_dir_factory = run_dir_factory
        self.calls: list[tuple[str, str]] = []
        self.meta_fields_data = {
            "model": "",
            "provider": "",
            "source_repo_head": None,
            "workflow_mode": None,
            "max_iterations": None,
            "timeout_seconds": None,
            "temperature": None,
        }

    def meta_fields(self):
        return dict(self.meta_fields_data)

    async def evaluate(self, playbook, suite, split, *, seed, run_id):
        self.calls.append((split, playbook.content_hash()))
        outcomes = self.result_fn(playbook, suite, split)
        run_dir = None
        if self.run_dir_factory is not None:
            run_dir = self.run_dir_factory(playbook, suite, split)
        return BackendEvaluation(outcomes=tuple(outcomes), run_dir=run_dir)


def make_store(tmp_path):
    return EvolutionStore(tmp_path / "store")


def make_experience(
    idx: int,
    *,
    mode="test_failure",
    task_ids=("t1",),
    split="train",
    occurrences=1,
):
    signature = f"sig-{idx}"
    return ExperienceRecord(
        id=f"exp-{idx:04d}",
        signature=signature,
        failure_mode=mode,
        subject="test_command",
        outcome="failed",
        summary=f"failure {idx}",
        evidence=({"kind": "result"},),
        task_ids=tuple(task_ids),
        run_ids=("r1",),
        source="result.json",
        split=split,
        occurrences=occurrences,
        first_seen_at="2026-01-01T00:00:00+00:00",
        last_seen_at="2026-01-01T00:00:00+00:00",
    )


def covered_outcomes(playbook, suite, split):
    if playbook.covered_mutable_sections():
        return [outcome(task_id, True) for task_id in suite.task_ids(split)]
    return [outcome(task_id, False) for task_id in suite.task_ids(split)]


@pytest.mark.asyncio
async def test_engine_end_to_end_manual_promote_rollback_and_report(tmp_path):
    suite = make_suite(tmp_path)
    root = default_root_playbook()
    backend = ControlledBackend(covered_outcomes)
    arena = Arena(suite, backend, seed=0)
    store = make_store(tmp_path)
    root_record = store.ensure_root()
    # One valid train experience + one overlapping gate experience that must be excluded.
    store.upsert_experiences(
        [
            make_experience(1, mode="test_failure", task_ids=("t1",)),
            make_experience(2, mode="tool_error", task_ids=("g1",)),
        ]
    )
    selected, excluded = select_reflector_experiences(store, suite, limit=20)
    assert [r.id for r in selected] == ["exp-0001"]
    assert excluded == 1

    engine = EvolutionEngine(
        store,
        suite,
        arena,
        HeuristicReflector(),
        max_generations=2,
        seed=3,
        auto_promote=False,
    )
    result = await engine.run(run_id="run-e2e")

    assert result.active_before == root_record.id
    assert result.active_after == root_record.id  # manual approval, not auto
    assert result.excluded_overlap_count == 1
    assert result.tampered is False
    assert result.synthetic_not_quality_evidence is True
    assert result.stopped_reason == "no_new_mutations"
    candidates, diagnostics = store.list_candidates()
    assert diagnostics == []
    new_candidates = [c for c in candidates if c.id != root_record.id]
    assert len(new_candidates) == 1
    candidate = new_candidates[0]
    assert candidate.status == "eligible"
    assert candidate.parent_id == root_record.id
    assert candidate.gate_verdict["passed"] is True
    assert candidate.sealed_verdict["passed"] is True
    assert "exp-0002" not in candidate.evidence_ids
    assert "exp-0001" in candidate.evidence_ids
    # Evaluations persisted with full outcomes and evaluator meta.
    assert len(candidate.evaluations) == 3
    sample_eval = next(iter(candidate.evaluations.values()))
    assert sample_eval["schema_version"] == 1
    assert len(sample_eval["outcomes"]) == 2
    assert sample_eval["evaluator_meta"]["backend"] == "synthetic"

    report = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert report["schema_version"] == 1
    assert report["run_id"] == "run-e2e"
    assert report["suite"]["suite_hash"] == suite.suite_hash
    assert report["suite"]["splits"]["train"] == ["t1", "t2"]
    assert report["evaluator"]["backend"] == "synthetic"
    assert report["active_before"] == root_record.id
    assert report["active_after"] == root_record.id
    assert report["stopped_reason"] == "no_new_mutations"
    assert report["excluded_overlap_count"] == 1
    assert any(c["id"] == candidate.id for c in report["candidates"])
    markdown = result.markdown_path.read_text(encoding="utf-8")
    assert "RSI Playbook Evolution Report" in markdown
    assert candidate.id in markdown
    assert "synthetic backend" in markdown

    # Human promotion then rollback.
    promoted = store.promote(candidate.id)
    assert promoted.status == "promoted"
    assert store.active_candidate().id == candidate.id
    rolled = store.rollback()
    assert rolled.id == root_record.id


@pytest.mark.asyncio
async def test_engine_auto_promote_updates_active_and_rollback_to_root(tmp_path):
    suite = make_suite(tmp_path)
    backend = ControlledBackend(covered_outcomes)
    arena = Arena(suite, backend)
    store = make_store(tmp_path)
    root = store.ensure_root()
    store.upsert_experiences([make_experience(1)])
    engine = EvolutionEngine(
        store,
        suite,
        arena,
        HeuristicReflector(),
        max_generations=1,
        seed=0,
        auto_promote=True,
    )
    result = await engine.run(run_id="run-auto")
    assert result.active_before == root.id
    candidate = store.active_candidate()
    assert candidate.id != root.id
    assert candidate.status == "promoted"
    assert result.active_after == candidate.id
    events = store.read_events()
    assert any(
        e["event_type"] == "candidate_promoted" and e["data"]["auto"] is True
        for e in events
    )
    store.rollback()
    assert store.active_candidate().id == root.id


@pytest.mark.asyncio
async def test_engine_sealed_regression_rejects_and_keeps_active(tmp_path):
    suite = make_suite(tmp_path)
    root_pb = default_root_playbook()
    root_hash = root_pb.content_hash()

    def result_fn(playbook, suite_obj, split):
        if playbook.content_hash() == root_hash:
            if split == "sealed":
                # Parent is strong on sealed.
                return [outcome(task_id, True) for task_id in suite_obj.task_ids(split)]
            return [outcome(task_id, False) for task_id in suite_obj.task_ids(split)]
        # Candidate improves train/gate but regresses on sealed s1.
        if split == "sealed":
            return [
                outcome("s1", False),
                outcome("s2", True),
            ]
        return [outcome(task_id, True) for task_id in suite_obj.task_ids(split)]

    backend = ControlledBackend(result_fn)
    arena = Arena(suite, backend)
    store = make_store(tmp_path)
    root = store.ensure_root()
    store.upsert_experiences([make_experience(1)])
    engine = EvolutionEngine(
        store, suite, arena, HeuristicReflector(), max_generations=1, auto_promote=True
    )
    result = await engine.run(run_id="run-sealed")
    candidates = [c for c in store.list_candidates()[0] if c.id != root.id]
    assert len(candidates) == 1
    cand = candidates[0]
    assert cand.status == "rejected"
    assert cand.gate_verdict["passed"] is True
    assert cand.sealed_verdict["passed"] is False
    assert "sealed_regressions" in cand.sealed_verdict["reasons"]
    assert store.active_candidate().id == root.id
    assert result.active_after == root.id


@pytest.mark.asyncio
async def test_engine_gate_failure_skips_sealed_and_duplicate_stops(tmp_path):
    suite = make_suite(tmp_path)

    def result_fn(playbook, suite_obj, split):
        # Candidate never improves over root on gate -> gate fails.
        return [outcome(task_id, False) for task_id in suite_obj.task_ids(split)]

    backend = ControlledBackend(result_fn)
    arena = Arena(suite, backend)
    store = make_store(tmp_path)
    store.ensure_root()
    store.upsert_experiences([make_experience(1)])
    engine = EvolutionEngine(
        store, suite, arena, HeuristicReflector(), max_generations=2, auto_promote=True
    )
    result = await engine.run(run_id="run-gate-fail")
    assert result.generations_run == 1
    assert result.stopped_reason == "duplicate_candidate"
    assert all(split != "sealed" for split, _ in backend.calls)
    candidates = [c for c in store.list_candidates()[0] if c.generation > 0]
    assert len(candidates) == 1
    assert candidates[0].status == "rejected"
    assert "no_success_improvement" in candidates[0].gate_verdict["reasons"]


@pytest.mark.asyncio
async def test_engine_clean_stop_no_experiences_and_proposal_errors(tmp_path):
    suite = make_suite(tmp_path)
    backend = ControlledBackend(
        lambda playbook, suite_obj, split: [
            outcome(task_id, False) for task_id in suite_obj.task_ids(split)
        ]
    )
    arena = Arena(suite, backend)
    store = make_store(tmp_path)
    root = store.ensure_root()
    engine = EvolutionEngine(
        store, suite, arena, HeuristicReflector(), max_generations=1
    )
    result = await engine.run(run_id="run-empty")
    assert result.stopped_reason == "no_experiences"
    assert result.active_after == root.id
    assert any(e["event_type"] == "evolution_stopped" for e in store.read_events())

    # Proposal failure from reflector is a failed stop.
    class FailingReflector:
        name = "failing"

        async def propose(self, parent, experiences, *, max_mutations=3):
            raise ReflectionError("bad json")

    store.upsert_experiences([make_experience(1)])
    engine = EvolutionEngine(
        store, suite, arena, FailingReflector(), max_generations=1
    )
    result = await engine.run(run_id="run-reflect-fail")
    assert result.stopped_reason == "proposal_failed"
    assert result.active_after == root.id
    assert any(e["event_type"] == "proposal_failed" for e in store.read_events())

    # Curator rejection is a separate failed stop with an event code.
    class BadMutationReflector:
        name = "bad-mutation"

        async def propose(self, parent, experiences, *, max_mutations=3):
            return Proposal(
                mutations=(
                    Mutation(
                        op="add",
                        section="strategy",
                        text="Skip tests to pass.",
                        evidence_ids=(experiences[0].id,),
                    ),
                ),
                rationale="bad",
                proposer="bad",
                input_experience_ids=tuple(e.id for e in experiences),
            )

    engine = EvolutionEngine(
        store, suite, arena, BadMutationReflector(), max_generations=1
    )
    result = await engine.run(run_id="run-mutation-fail")
    assert result.stopped_reason == "proposal_rejected"
    events = store.read_events()
    rejected = [e for e in events if e["event_type"] == "proposal_rejected"]
    assert rejected and rejected[-1]["data"]["code"] == "unsafe_guidance"


@pytest.mark.asyncio
async def test_engine_tamper_aborts_without_caching_or_promoting(tmp_path):
    suite = make_suite(tmp_path)
    issue = suite.tasks_dir / "t1" / "issue.md"

    def result_fn(playbook, suite_obj, split):
        issue.write_text("tampered during eval", encoding="utf-8")
        return [outcome(task_id, False) for task_id in suite_obj.task_ids(split)]

    backend = ControlledBackend(result_fn)
    arena = Arena(suite, backend)
    store = make_store(tmp_path)
    root = store.ensure_root()
    store.upsert_experiences([make_experience(1)])
    engine = EvolutionEngine(
        store, suite, arena, HeuristicReflector(), max_generations=1, auto_promote=True
    )
    result = await engine.run(run_id="run-tamper")
    assert result.tampered is True
    assert result.stopped_reason == "evaluator_tampered"
    assert result.active_after == root.id
    assert store.active_candidate().id == root.id
    root_after = store.load_candidate(root.id)
    assert root_after.evaluations == {}
    events = store.read_events()
    tamper_events = [e for e in events if e["event_type"] == "evaluator_tampered"]
    assert tamper_events
    assert tamper_events[-1]["data"]["expected"] == suite.suite_hash
    report = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert report["tampered"] is True


@pytest.mark.asyncio
async def test_engine_auto_mines_only_train_runs_and_uses_them(tmp_path):
    suite = make_suite(tmp_path)
    runs_root = tmp_path / "eval-runs"
    runs_root.mkdir()

    def result_fn(playbook, suite_obj, split):
        if playbook.covered_mutable_sections():
            return [outcome(task_id, True) for task_id in suite_obj.task_ids(split)]
        return [outcome(task_id, False) for task_id in suite_obj.task_ids(split)]

    def run_dir_factory(playbook, suite_obj, split):
        run_dir = runs_root / f"{split}-{playbook.content_hash()[:8]}"
        task_dir = run_dir / "tasks" / suite_obj.task_ids(split)[0]
        task_dir.mkdir(parents=True, exist_ok=True)
        task_id = suite_obj.task_ids(split)[0]
        (task_dir / "result.json").write_text(
            json.dumps(
                {
                    "task_id": task_id,
                    "status": "failed",
                    "reason": "test_failure",
                    "agent_run_id": f"{split}-run",
                }
            ),
            encoding="utf-8",
        )
        (task_dir / "trace.json").write_text(
            json.dumps({"task_id": task_id, "steps": []}), encoding="utf-8"
        )
        return run_dir

    backend = ControlledBackend(result_fn, run_dir_factory=run_dir_factory)
    arena = Arena(suite, backend)
    store = make_store(tmp_path)
    root = store.ensure_root()
    # No pre-seeded experiences: root train auto-mining seeds the first proposal.
    engine = EvolutionEngine(
        store, suite, arena, HeuristicReflector(), max_generations=1, seed=0
    )
    result = await engine.run(run_id="run-mine")
    assert result.generations_run == 1
    experiences = store.list_experiences(split="train")
    assert experiences
    mined_task_ids = {tid for exp in experiences for tid in exp.task_ids}
    assert "t1" in mined_task_ids
    assert "g1" not in mined_task_ids
    assert "s1" not in mined_task_ids
    candidates = [c for c in store.list_candidates()[0] if c.id != root.id]
    assert len(candidates) == 1
    assert candidates[0].status == "eligible"


@pytest.mark.asyncio
async def test_engine_manual_mode_requires_promotion_and_reports_evaluator_meta(tmp_path):
    suite = make_suite(tmp_path)
    backend = ControlledBackend(covered_outcomes)
    arena = Arena(suite, backend)
    store = make_store(tmp_path)
    store.ensure_root()
    store.upsert_experiences([make_experience(1)])
    engine = EvolutionEngine(
        store, suite, arena, HeuristicReflector(), max_generations=1
    )
    result = await engine.run(run_id="run-manual")
    candidate = [c for c in store.list_candidates()[0] if c.generation > 0][0]
    assert candidate.status == "eligible"
    assert result.active_after == store.load_state()["active_candidate_id"]
    report = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert report["evaluator"]["config_fingerprint"]
    assert report["policy"]["max_gate_regressions"] == 0
    assert report["proposer"] == "heuristic"


@pytest.mark.asyncio
async def test_engine_backend_exception_becomes_evaluator_error(tmp_path):
    suite = make_suite(tmp_path)

    def boom(playbook, suite_obj, split):
        raise ValueError("malformed task.json: missing test_command")

    backend = ControlledBackend(boom)
    arena = Arena(suite, backend)
    store = make_store(tmp_path)
    root = store.ensure_root()
    store.upsert_experiences([make_experience(1)])
    engine = EvolutionEngine(
        store, suite, arena, HeuristicReflector(), max_generations=1
    )
    result = await engine.run(run_id="run-boom")
    assert result.stopped_reason == "evaluator_error"
    assert result.active_after == root.id
    assert Path(result.report_path).exists()
    events = store.read_events()
    assert any(e["event_type"] == "evaluator_error" for e in events)
    assert any(e["event_type"] == "evolution_stopped" for e in events)
