from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.rsi.errors import (
    EvalIntegrityError,
    EvaluatorTamperError,
    PlaybookValidationError,
    SuiteError,
)
from agent.rsi.evaluation import (
    Arena,
    BackendEvaluation,
    SyntheticArenaBackend,
    build_evaluator_meta,
    evaluation_cache_key,
    read_cached_evaluation,
)
from agent.rsi.gate import GatePolicy, compare_evaluations, judge_stage
from agent.rsi.model import (
    EvaluationResult,
    EvaluationResult as EvalResult,
    EvalMetrics,
    EvaluatorMeta,
    TaskOutcome,
    default_root_playbook,
)
from agent.rsi.suite import compute_suite_hash, load_suite


def write_task(tasks_dir: Path, task_id: str, *, task_id_in_json: str | None = None, extra: str = ""):
    task_dir = tasks_dir / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "task.json").write_text(
        json.dumps(
            {
                "id": task_id_in_json if task_id_in_json is not None else task_id,
                "repo": "local",
                "base_commit": "abc",
                "problem_statement_file": "issue.md",
                "test_command": "true",
            }
        ),
        encoding="utf-8",
    )
    (task_dir / "issue.md").write_text(f"task {task_id} {extra}", encoding="utf-8")
    return task_dir


def make_suite(tmp_path, splits=None, name="suite"):
    splits = splits or {
        "train": ["train-1", "train-2"],
        "gate": ["gate-1"],
        "sealed": ["sealed-1"],
    }
    tasks_dir = tmp_path / "tasks"
    for ids in splits.values():
        for task_id in ids:
            write_task(tasks_dir, task_id)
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


def outcome(task_id, passed, *, invalid=False, cost=0.0, duration=1.0, status=None):
    return TaskOutcome(
        task_id=task_id,
        status=status or ("passed" if passed else "failed"),
        passed=passed,
        duration_s=duration,
        cost_usd=cost,
        reason=None if passed else "test_failure",
        iterations=1,
        tool_calls=0,
        invalid=invalid,
    )


def eval_result(*, split, outcomes, playbook_hash="pb-root", suite_hash="suite-hash", meta=None, backend="synthetic"):
    if meta is None:
        meta = build_evaluator_meta(backend=backend, seed=0)
    from agent.rsi.evaluation import compute_metrics

    outcomes = tuple(outcomes)
    return EvalResult(
        playbook_hash=playbook_hash,
        suite_hash=suite_hash,
        split=split,
        outcomes=outcomes,
        metrics=compute_metrics(outcomes),
        evaluator_meta=meta,
    )


def test_suite_validation_and_hash_sensitivity(tmp_path):
    suite = make_suite(tmp_path)
    assert suite.task_ids("train") == ("train-1", "train-2")
    assert suite.task_ids("gate") == ("gate-1",)
    assert suite.suite_hash == suite.recompute_hash()
    assert len(suite.suite_hash) == 64

    # Content change changes suite hash.
    issue = tmp_path / "tasks" / "gate-1" / "issue.md"
    issue.write_text("changed", encoding="utf-8")
    assert suite.recompute_hash() != suite.suite_hash

    # Invalid manifests / task trees.
    bad_manifest = tmp_path / "bad.json"
    base = {
        "schema_version": 1,
        "name": "bad",
        "tasks_dir": "tasks",
        "splits": {
            "train": ["train-1"],
            "gate": ["gate-1"],
            "sealed": ["sealed-1"],
        },
    }
    for mutation in [
        lambda d: d["splits"].__setitem__("gate", []),
        lambda d: d["splits"].__setitem__("gate", ["train-1"]),
        lambda d: d["splits"].__setitem__("extra", ["x"]),
        lambda d: d["splits"].__setitem__("gate", ["missing-task"]),
        lambda d: d.update({"schema_version": 2}),
    ]:
        doc = json.loads(json.dumps(base))
        mutation(doc)
        bad_manifest.write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(SuiteError):
            load_suite(bad_manifest)


def test_suite_rejects_task_json_id_mismatch_and_symlink(tmp_path):
    tasks_dir = tmp_path / "tasks"
    write_task(tasks_dir, "train-1")
    write_task(tasks_dir, "gate-1", task_id_in_json="wrong-id")
    write_task(tasks_dir, "sealed-1")
    manifest = tmp_path / "suite.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": "suite",
                "tasks_dir": "tasks",
                "splits": {
                    "train": ["train-1"],
                    "gate": ["gate-1"],
                    "sealed": ["sealed-1"],
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(SuiteError, match="does not match"):
        load_suite(manifest)

    # symlink inside task tree rejected
    write_task(tasks_dir, "gate-1")
    link = tasks_dir / "gate-1" / "link.txt"
    try:
        link.symlink_to(tasks_dir / "train-1" / "issue.md")
    except (OSError, NotImplementedError):
        return
    with pytest.raises(SuiteError, match="symlink"):
        load_suite(manifest)


class TamperingBackend:
    name = "tamper"

    def __init__(self, path: Path, *, pre: bool = False):
        self.path = path
        self.pre = pre

    def meta_fields(self):
        return {"model": "", "provider": "", "source_repo_head": None}

    async def evaluate(self, playbook, suite, split, *, seed, run_id):
        self.path.write_text("tampered", encoding="utf-8")
        ids = suite.task_ids(split)
        return BackendEvaluation(
            outcomes=tuple(outcome(task_id, True) for task_id in ids)
        )


@pytest.mark.asyncio
async def test_arena_detects_pre_and_post_tamper(tmp_path):
    suite = make_suite(tmp_path)
    root = default_root_playbook()
    backend = TamperingBackend(tmp_path / "tasks" / "gate-1" / "issue.md")
    arena = Arena(suite, backend)
    with pytest.raises(EvaluatorTamperError) as exc:
        await arena.evaluate(root, "gate")
    assert exc.value.before != exc.value.expected or exc.value.after is not None

    suite2 = make_suite(tmp_path / "second")
    issue = suite2.tasks_dir / "gate-1" / "issue.md"
    issue.write_text("changed before", encoding="utf-8")
    arena2 = Arena(suite2, SyntheticArenaBackend())
    with pytest.raises(EvaluatorTamperError):
        await arena2.evaluate(root, "gate")


class IntegrityBackend:
    name = "integrity"

    def __init__(self, mode: str):
        self.mode = mode

    def meta_fields(self):
        return {"model": "", "provider": "", "source_repo_head": None}

    async def evaluate(self, playbook, suite, split, *, seed, run_id):
        ids = list(suite.task_ids(split))
        if self.mode == "missing":
            ids = ids[:-1]
        elif self.mode == "extra":
            ids = ids + ["extra-task"]
        elif self.mode == "duplicate":
            ids = ids + [ids[0]]
        return BackendEvaluation(
            outcomes=tuple(outcome(task_id, True) for task_id in ids)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["missing", "extra", "duplicate"])
async def test_arena_result_integrity_errors(tmp_path, mode):
    suite = make_suite(tmp_path)
    arena = Arena(suite, IntegrityBackend(mode))
    with pytest.raises(EvalIntegrityError):
        await arena.evaluate(default_root_playbook(), "train")


@pytest.mark.asyncio
async def test_synthetic_arena_and_cache_isolation(tmp_path):
    suite = make_suite(tmp_path)
    root = default_root_playbook()
    arena = Arena(suite, SyntheticArenaBackend(), seed=7)
    result = await arena.evaluate(root, "train")
    assert result.metrics.success_rate == 0.0
    assert result.outcomes[0].task_id == "train-1"
    assert result.evaluator_meta.backend == "synthetic"
    assert len(result.evaluator_meta.config_fingerprint) == 64

    candidate_evaluations = {
        arena.cache_key(root, "train"): result.to_dict(),
    }
    key = arena.cache_key(root, "train")
    assert (
        read_cached_evaluation(
            candidate_evaluations,
            cache_key=key,
            playbook_hash=root.content_hash(),
            suite_hash=suite.suite_hash,
            split="train",
            meta=arena.meta,
        )
        is not None
    )
    # Different backend fingerprint must not reuse the synthetic cache entry.
    bench_meta = build_evaluator_meta(
        backend="benchmark",
        model="m",
        provider="openai",
        seed=7,
        source_repo_head="abc",
    )
    bench_key = evaluation_cache_key(
        root.content_hash(), suite.suite_hash, "train", bench_meta
    )
    assert bench_key != key
    assert (
        read_cached_evaluation(
            {bench_key: result.to_dict()},
            cache_key=bench_key,
            playbook_hash=root.content_hash(),
            suite_hash=suite.suite_hash,
            split="train",
            meta=bench_meta,
        )
        is None
    )
    # source_repo_head change changes fingerprint / cache key
    meta_a = build_evaluator_meta(backend="benchmark", source_repo_head="a")
    meta_b = build_evaluator_meta(backend="benchmark", source_repo_head="b")
    assert meta_a.config_fingerprint != meta_b.config_fingerprint
    assert evaluation_cache_key("p", "s", "train", meta_a) != evaluation_cache_key(
        "p", "s", "train", meta_b
    )


def test_pairwise_comparison_and_gate_verdicts():
    parent = eval_result(
        split="gate",
        outcomes=[outcome("t1", True), outcome("t2", False), outcome("t3", False)],
    )
    candidate = eval_result(
        split="gate",
        playbook_hash="pb-cand",
        outcomes=[outcome("t1", True), outcome("t2", True), outcome("t3", False)],
    )
    comparison = compare_evaluations(parent, candidate, seed=3)
    assert comparison.improvements == 1
    assert comparison.regressions == 0
    assert comparison.ties == 2
    assert comparison.success_delta == pytest.approx(1 / 3)
    assert comparison.mcnemar["b"] == 0 and comparison.mcnemar["c"] == 1
    assert comparison.mcnemar["p_value"] == pytest.approx(1.0)
    assert len(comparison.delta_ci) == 2

    verdict = judge_stage("gate", parent, candidate, GatePolicy(), seed=3)
    assert verdict.passed is True
    assert verdict.reasons == ()

    # Regression rejects with reason code.
    regressed = eval_result(
        split="gate",
        playbook_hash="pb-reg",
        outcomes=[outcome("t1", False), outcome("t2", True), outcome("t3", True)],
    )
    verdict = judge_stage("gate", parent, regressed, GatePolicy(), seed=3)
    assert verdict.passed is False
    assert "gate_regressions" in verdict.reasons

    # Equality has no strict improvement.
    same = eval_result(
        split="gate",
        playbook_hash="pb-same",
        outcomes=[outcome("t1", True), outcome("t2", False), outcome("t3", False)],
    )
    verdict = judge_stage("gate", parent, same, GatePolicy())
    assert verdict.passed is False
    assert "no_success_improvement" in verdict.reasons


def test_significance_and_cost_policy_edge_cases():
    parent = eval_result(
        split="gate", outcomes=[outcome("t1", False), outcome("t2", False)]
    )
    candidate = eval_result(
        split="gate",
        playbook_hash="pb-c",
        outcomes=[outcome("t1", True), outcome("t2", False)],
    )
    policy = GatePolicy(require_significance=True, significance_alpha=0.05)
    verdict = judge_stage("gate", parent, candidate, policy)
    assert verdict.passed is False
    assert "not_significant" in verdict.reasons

    no_discordant = eval_result(
        split="gate",
        playbook_hash="pb-eq",
        outcomes=[outcome("t1", True), outcome("t2", True)],
    )
    parent_pass = eval_result(
        split="gate", outcomes=[outcome("t1", True), outcome("t2", True)]
    )
    verdict = judge_stage(
        "gate", parent_pass, no_discordant, GatePolicy(require_significance=True)
    )
    assert "not_significant" in verdict.reasons

    # cost gate: parent cpr None does not reject.
    expensive_parent = eval_result(
        split="gate",
        outcomes=[outcome("t1", False, cost=10.0), outcome("t2", False, cost=10.0)],
    )
    cheap_candidate = eval_result(
        split="gate",
        playbook_hash="pb-cheap",
        outcomes=[outcome("t1", True, cost=1.0), outcome("t2", False, cost=1.0)],
    )
    verdict = judge_stage(
        "gate",
        expensive_parent,
        cheap_candidate,
        GatePolicy(max_gate_cost_regression_ratio=0.0),
    )
    assert "cost_regression" not in verdict.reasons

    cheap_parent = eval_result(
        split="gate",
        outcomes=[outcome("t1", True, cost=1.0), outcome("t2", False, cost=1.0)],
    )
    costly_candidate = eval_result(
        split="gate",
        playbook_hash="pb-costly",
        outcomes=[outcome("t1", True, cost=5.0), outcome("t2", True, cost=5.0)],
    )
    verdict = judge_stage(
        "gate",
        cheap_parent,
        costly_candidate,
        GatePolicy(max_gate_cost_regression_ratio=0.1),
    )
    assert "cost_regression" in verdict.reasons


def test_invalid_outcomes_fail_closed_in_gate_and_sealed():
    parent = eval_result(split="sealed", outcomes=[outcome("t1", False)])
    candidate = eval_result(
        split="sealed",
        playbook_hash="pb-x",
        outcomes=[outcome("t1", True, invalid=True, status="unsupported")],
    )
    for stage in ("gate", "sealed"):
        p = eval_result(split=stage, outcomes=[outcome("t1", False)])
        c = eval_result(
            split=stage,
            playbook_hash="pb-x",
            outcomes=[outcome("t1", True, invalid=True, status="unsupported")],
        )
        verdict = judge_stage(stage, p, c, GatePolicy())
        assert verdict.passed is False
        assert verdict.reasons == ("invalid_outcomes",)
        assert verdict.invalid_task_ids == ("t1",)


def test_sealed_verdict_rules():
    parent = eval_result(
        split="sealed", outcomes=[outcome("t1", True), outcome("t2", False)]
    )
    equal = eval_result(
        split="sealed",
        playbook_hash="pb-eq",
        outcomes=[outcome("t1", True), outcome("t2", False)],
    )
    verdict = judge_stage("sealed", parent, equal, GatePolicy())
    assert verdict.passed is True

    regressed = eval_result(
        split="sealed",
        playbook_hash="pb-r",
        outcomes=[outcome("t1", False), outcome("t2", True)],
    )
    verdict = judge_stage("sealed", parent, regressed, GatePolicy())
    assert verdict.passed is False
    assert "sealed_regressions" in verdict.reasons


def test_suite_rejects_path_traversal_task_ids(tmp_path):
    tasks_dir = tmp_path / "tasks"
    for name in ("tr", "g", "s"):
        write_task(tasks_dir, name)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "task.json").write_text(
        json.dumps(
            {
                "id": "../outside",
                "repo": "local",
                "base_commit": "abc",
                "problem_statement_file": "issue.md",
                "test_command": "true",
            }
        ),
        encoding="utf-8",
    )
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    manifest = tmp_path / "suite.json"
    for bad_id in ("../outside", str(outside), "tr/nested", ".", ".."):
        manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "bad",
                    "tasks_dir": "tasks",
                    "splits": {"train": [bad_id], "gate": ["g"], "sealed": ["s"]},
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(SuiteError):
            load_suite(manifest)


def test_compare_rejects_mismatched_evaluator_metadata():
    parent = eval_result(
        split="gate",
        outcomes=[outcome("t1", False)],
        playbook_hash="pb-parent",
        meta=build_evaluator_meta(backend="synthetic", seed=0),
    )
    candidate = eval_result(
        split="gate",
        outcomes=[outcome("t1", True)],
        playbook_hash="pb-cand",
        meta=build_evaluator_meta(backend="benchmark", model="m", seed=0),
    )
    with pytest.raises(EvalIntegrityError, match="metadata"):
        compare_evaluations(parent, candidate)
    with pytest.raises(EvalIntegrityError, match="metadata"):
        judge_stage("gate", parent, candidate, GatePolicy())

    model_a = eval_result(
        split="gate",
        outcomes=[outcome("t1", False)],
        meta=build_evaluator_meta(backend="benchmark", model="a", seed=0),
    )
    model_b = eval_result(
        split="gate",
        outcomes=[outcome("t1", True)],
        meta=build_evaluator_meta(backend="benchmark", model="b", seed=0),
    )
    with pytest.raises(EvalIntegrityError, match="metadata"):
        compare_evaluations(model_a, model_b)


def test_cached_evaluation_rejects_tampered_meta_fields(tmp_path):
    suite = make_suite(tmp_path)
    root = default_root_playbook()
    arena = Arena(suite, SyntheticArenaBackend(), seed=0)
    # Build a cached evaluation result via a synchronous fake result dict.
    from agent.rsi.evaluation import compute_metrics

    outs = tuple(outcome(task_id, False) for task_id in suite.task_ids("train"))
    result = EvaluationResult(
        playbook_hash=root.content_hash(),
        suite_hash=suite.suite_hash,
        split="train",
        outcomes=outs,
        metrics=compute_metrics(outs),
        evaluator_meta=arena.meta,
    )
    key = arena.cache_key(root, "train")
    payload = result.to_dict()
    assert (
        read_cached_evaluation(
            {key: payload},
            cache_key=key,
            playbook_hash=root.content_hash(),
            suite_hash=suite.suite_hash,
            split="train",
            meta=arena.meta,
        )
        is not None
    )
    tampered = json.loads(json.dumps(payload))
    tampered["evaluator_meta"]["workflow_mode"] = "dynamic-record"
    assert (
        read_cached_evaluation(
            {key: tampered},
            cache_key=key,
            playbook_hash=root.content_hash(),
            suite_hash=suite.suite_hash,
            split="train",
            meta=arena.meta,
        )
        is None
    )
    tampered2 = json.loads(json.dumps(payload))
    tampered2["evaluator_meta"]["max_iterations"] = 99
    assert (
        read_cached_evaluation(
            {key: tampered2},
            cache_key=key,
            playbook_hash=root.content_hash(),
            suite_hash=suite.suite_hash,
            split="train",
            meta=arena.meta,
        )
        is None
    )
