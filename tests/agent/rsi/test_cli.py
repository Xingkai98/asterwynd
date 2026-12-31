from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

import agent.main as cli


def _json(result):
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    for line in reversed(lines):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    raise AssertionError(f"no JSON line in output: {result.stdout!r} stderr={result.stderr!r}")


def make_runs(tmp_path: Path) -> Path:
    runs = tmp_path / "fixture-runs" / "run-1" / "tasks"
    task1 = runs / "mine-1"
    task1.mkdir(parents=True)
    (task1 / "result.json").write_text(
        json.dumps(
            {
                "task_id": "mine-1",
                "agent_run_id": "run-1",
                "status": "failed",
                "reason": "test_failure",
            }
        ),
        encoding="utf-8",
    )
    task2 = runs / "mine-2"
    task2.mkdir(parents=True)
    (task2 / "trace.json").write_text(
        json.dumps(
            {
                "task_id": "mine-2",
                "run_id": "run-1",
                "steps": [
                    {
                        "step": 1,
                        "type": "tool_result",
                        "data": {
                            "tool_name": "Read",
                            "status": "error",
                            "error_type": "permission_denied",
                            "observation": "Permission denied",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (task2 / "result.json").write_text(
        json.dumps({"task_id": "mine-2", "status": "failed", "reason": "tool_error"}),
        encoding="utf-8",
    )
    return tmp_path / "fixture-runs"


def make_suite(tmp_path: Path) -> Path:
    tasks_dir = tmp_path / "suite-tasks"
    for group, ids in {
        "train": ["t1", "t2"],
        "gate": ["g1", "g2"],
        "sealed": ["s1", "s2"],
    }.items():
        for task_id in ids:
            d = tasks_dir / task_id
            d.mkdir(parents=True)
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
            (d / "issue.md").write_text(f"{group} {task_id}", encoding="utf-8")
    manifest = tmp_path / "suite.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": "cli-suite",
                "tasks_dir": "suite-tasks",
                "splits": {
                    "train": ["t1", "t2"],
                    "gate": ["g1", "g2"],
                    "sealed": ["s1", "s2"],
                },
            }
        ),
        encoding="utf-8",
    )
    return manifest


def test_cli_status_list_missing_store_are_readonly(tmp_path):
    store_dir = tmp_path / "store"
    runner = CliRunner()
    status = runner.invoke(
        cli.app,
        ["rsi", "status", "--store-dir", str(store_dir), "--json"],
    )
    assert status.exit_code == 0, status.output
    payload = _json(status)
    assert payload["ok"] is True and payload["store_exists"] is False
    assert not store_dir.exists()

    listed = runner.invoke(
        cli.app,
        ["rsi", "list", "--store-dir", str(store_dir), "--json"],
    )
    assert listed.exit_code == 0
    payload = _json(listed)
    assert payload["candidates"] == [] and payload["store_exists"] is False
    assert not store_dir.exists()


def test_cli_mine_evolve_promote_rollback_end_to_end(tmp_path):
    store_dir = tmp_path / "store"
    runs = make_runs(tmp_path)
    suite = make_suite(tmp_path)
    runner = CliRunner()

    mine = runner.invoke(
        cli.app,
        ["rsi", "mine", str(runs), "--store-dir", str(store_dir), "--json"],
    )
    assert mine.exit_code == 0, mine.output
    payload = _json(mine)
    assert payload["ok"] is True and payload["records"] >= 2
    assert payload["added"] >= 2

    evolve = runner.invoke(
        cli.app,
        [
            "rsi",
            "evolve",
            "--suite",
            str(suite),
            "--evaluator",
            "synthetic",
            "--proposer",
            "heuristic",
            "--store-dir",
            str(store_dir),
            "--generations",
            "1",
            "--seed",
            "5",
            "--json",
        ],
    )
    assert evolve.exit_code == 0, evolve.output
    evolve_payload = _json(evolve)
    assert evolve_payload["ok"] is True
    assert evolve_payload["stopped_reason"] is None
    assert evolve_payload["active_before"] == evolve_payload["active_after"]
    assert evolve_payload["synthetic_not_quality_evidence"] is True
    report_path = Path(evolve_payload["report_path"])
    assert report_path.exists()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["schema_version"] == 1
    assert report["evaluator"]["synthetic_not_quality_evidence"] is True
    candidate = [c for c in evolve_payload["candidates"] if c["generation"] > 0][0]
    assert candidate["status"] == "eligible"
    candidate_id = candidate["id"]
    root_id = evolve_payload["active_before"]

    status = runner.invoke(
        cli.app, ["rsi", "status", "--store-dir", str(store_dir), "--json"]
    )
    assert status.exit_code == 0
    status_payload = _json(status)
    assert status_payload["active_candidate_id"] == root_id
    assert status_payload["playbook"]["candidate_id"] == root_id

    listed = runner.invoke(
        cli.app, ["rsi", "list", "--store-dir", str(store_dir), "--json"]
    )
    assert listed.exit_code == 0
    listed_candidates = _json(listed)["candidates"]
    ids = {item["id"] for item in listed_candidates}
    assert {root_id, candidate_id} <= ids
    listed_candidate = [item for item in listed_candidates if item["id"] == candidate_id][0]
    assert set(listed_candidate["evaluations"]) == {"train", "gate", "sealed"}
    assert listed_candidate["evaluations"]["gate"] == 1.0

    shown = runner.invoke(
        cli.app,
        ["rsi", "show", candidate_id, "--store-dir", str(store_dir), "--json"],
    )
    assert shown.exit_code == 0, shown.output
    assert _json(shown)["candidate"]["status"] == "eligible"

    promoted = runner.invoke(
        cli.app,
        ["rsi", "promote", candidate_id, "--store-dir", str(store_dir), "--json"],
    )
    assert promoted.exit_code == 0, promoted.output
    promo_payload = _json(promoted)
    assert promo_payload["active_candidate_id"] == candidate_id
    assert promo_payload["previous_active_candidate_id"] == root_id
    promote_again = runner.invoke(
        cli.app,
        ["rsi", "promote", candidate_id, "--store-dir", str(store_dir), "--json"],
    )
    assert promote_again.exit_code != 0
    assert _json(promote_again)["error"]["code"] == "already_active"

    rolled = runner.invoke(
        cli.app, ["rsi", "rollback", "--store-dir", str(store_dir), "--json"]
    )
    assert rolled.exit_code == 0, rolled.output
    roll_payload = _json(rolled)
    assert roll_payload["active_candidate_id"] == root_id
    assert roll_payload["previous_active_candidate_id"] == candidate_id

    # Candidate is now rolled_back -> not eligible for promotion again.
    reject = runner.invoke(
        cli.app,
        ["rsi", "promote", candidate_id, "--store-dir", str(store_dir), "--json"],
    )
    assert reject.exit_code != 0
    err = _json(reject)
    assert err["ok"] is False and err["error"]["code"] == "not_eligible"

    # Rollback right after promote is testable in a second store with --auto-promote.
    store2 = tmp_path / "store-auto"
    mine2 = runner.invoke(
        cli.app,
        ["rsi", "mine", str(runs), "--store-dir", str(store2), "--json"],
    )
    assert mine2.exit_code == 0, mine2.output
    auto = runner.invoke(
        cli.app,
        [
            "rsi",
            "evolve",
            "--suite",
            str(suite),
            "--evaluator",
            "synthetic",
            "--proposer",
            "heuristic",
            "--store-dir",
            str(store2),
            "--generations",
            "1",
            "--auto-promote",
            "--json",
        ],
    )
    assert auto.exit_code == 0, auto.output
    auto_payload = _json(auto)
    assert auto_payload["active_after"] != auto_payload["active_before"]
    rb = runner.invoke(
        cli.app, ["rsi", "rollback", "--store-dir", str(store2), "--json"]
    )
    assert rb.exit_code == 0, rb.output
    assert _json(rb)["active_candidate_id"] == auto_payload["active_before"]


def test_cli_errors_and_clean_stops(tmp_path):
    store_dir = tmp_path / "store"
    suite = make_suite(tmp_path)
    runs = make_runs(tmp_path)
    runner = CliRunner()

    # Missing mining path
    mine_missing = runner.invoke(
        cli.app,
        [
            "rsi",
            "mine",
            str(tmp_path / "missing"),
            "--store-dir",
            str(store_dir),
            "--json",
        ],
    )
    assert mine_missing.exit_code != 0
    assert _json(mine_missing)["error"]["code"] == "not_found"

    # evolve without experiences stops cleanly with exit 0
    empty = runner.invoke(
        cli.app,
        [
            "rsi",
            "evolve",
            "--suite",
            str(suite),
            "--evaluator",
            "synthetic",
            "--store-dir",
            str(store_dir),
            "--generations",
            "1",
            "--json",
        ],
    )
    assert empty.exit_code == 0, empty.output
    empty_payload = _json(empty)
    assert empty_payload["stopped_reason"] == "no_experiences"
    assert Path(empty_payload["report_path"]).exists()

    # rollback without previous -> nonzero
    rollback = runner.invoke(
        cli.app, ["rsi", "rollback", "--store-dir", str(store_dir), "--json"]
    )
    assert rollback.exit_code != 0
    assert _json(rollback)["error"]["code"] in {"no_previous", "invalid_target"}

    # invalid suite -> suite_invalid
    bad_manifest = tmp_path / "bad-suite.json"
    bad_manifest.write_text('{"schema_version": 1, "splits": {}}', encoding="utf-8")
    bad = runner.invoke(
        cli.app,
        [
            "rsi",
            "evolve",
            "--suite",
            str(bad_manifest),
            "--evaluator",
            "synthetic",
            "--store-dir",
            str(store_dir),
            "--json",
        ],
    )
    assert bad.exit_code != 0
    assert _json(bad)["error"]["code"] == "suite_invalid"

    # Candidate that fails gate is rejected and cannot be promoted.
    store_reject = tmp_path / "store-reject"
    only_one = tmp_path / "one-run"
    only_one.mkdir()
    (only_one / "result.json").write_text(
        json.dumps(
            {
                "task_id": "mine-1",
                "status": "failed",
                "reason": "test_failure",
            }
        ),
        encoding="utf-8",
    )
    assert (
        runner.invoke(
            cli.app,
            ["rsi", "mine", str(only_one), "--store-dir", str(store_reject), "--json"],
        ).exit_code
        == 0
    )
    rejected_evolve = runner.invoke(
        cli.app,
        [
            "rsi",
            "evolve",
            "--suite",
            str(suite),
            "--evaluator",
            "synthetic",
            "--store-dir",
            str(store_reject),
            "--generations",
            "1",
            "--json",
        ],
    )
    assert rejected_evolve.exit_code == 0, rejected_evolve.output
    rejected_candidate = [
        c for c in _json(rejected_evolve)["candidates"] if c["generation"] > 0
    ][0]
    assert rejected_candidate["status"] == "rejected"
    promote = runner.invoke(
        cli.app,
        [
            "rsi",
            "promote",
            rejected_candidate["id"],
            "--store-dir",
            str(store_reject),
            "--json",
        ],
    )
    assert promote.exit_code != 0
    assert _json(promote)["error"]["code"] == "not_eligible"

    # invalid argument
    bad_split = runner.invoke(
        cli.app,
        [
            "rsi",
            "mine",
            str(runs),
            "--split",
            "nope",
            "--store-dir",
            str(store_dir),
            "--json",
        ],
    )
    assert bad_split.exit_code != 0
    assert _json(bad_split)["error"]["code"] == "invalid_argument"


def test_cli_config_store_dir_precedence(tmp_path):
    config_path = tmp_path / "asterwynd.yaml"
    config_path.write_text(
        "rsi:\n  enabled: false\n  store_dir: ./cfg-store\n", encoding="utf-8"
    )
    result = CliRunner().invoke(
        cli.app,
        [
            "rsi",
            "status",
            "--config",
            str(config_path),
            "--workspace",
            str(tmp_path),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = _json(result)
    assert Path(payload["store_dir"]) == (tmp_path / "cfg-store").resolve()
    # --store-dir overrides config
    override = tmp_path / "override-store"
    result2 = CliRunner().invoke(
        cli.app,
        [
            "rsi",
            "status",
            "--config",
            str(config_path),
            "--workspace",
            str(tmp_path),
            "--store-dir",
            str(override),
            "--json",
        ],
    )
    assert result2.exit_code == 0
    assert Path(_json(result2)["store_dir"]) == override.resolve()


def test_cli_duplicate_candidate_clean_stop_and_invalid_targets(tmp_path):
    store_dir = tmp_path / "store-reject2"
    suite = make_suite(tmp_path)
    one_dir = tmp_path / "one-run-2"
    one_dir.mkdir()
    (one_dir / "result.json").write_text(
        json.dumps({"task_id": "mine-1", "status": "failed", "reason": "test_failure"}),
        encoding="utf-8",
    )
    runner = CliRunner()
    assert (
        runner.invoke(
            cli.app,
            ["rsi", "mine", str(one_dir), "--store-dir", str(store_dir), "--json"],
        ).exit_code
        == 0
    )
    args = [
        "rsi",
        "evolve",
        "--suite",
        str(suite),
        "--evaluator",
        "synthetic",
        "--store-dir",
        str(store_dir),
        "--generations",
        "1",
        "--json",
    ]
    first = runner.invoke(cli.app, args)
    assert first.exit_code == 0, first.output
    first_payload = _json(first)
    rejected = [c for c in first_payload["candidates"] if c["generation"] > 0][0]
    assert rejected["status"] == "rejected"

    second = runner.invoke(cli.app, args)
    assert second.exit_code == 0, second.output
    second_payload = _json(second)
    assert second_payload["stopped_reason"] == "duplicate_candidate"

    # rollback --to rejected is invalid_target
    rb = runner.invoke(
        cli.app,
        [
            "rsi",
            "rollback",
            "--to",
            rejected["id"],
            "--store-dir",
            str(store_dir),
            "--json",
        ],
    )
    assert rb.exit_code != 0
    assert _json(rb)["error"]["code"] == "invalid_target"

    # show unknown id -> not_found
    show = runner.invoke(
        cli.app,
        ["rsi", "show", "missing-id", "--store-dir", str(store_dir), "--json"],
    )
    assert show.exit_code != 0
    assert _json(show)["error"]["code"] == "not_found"

    # invalid candidate id chars also map to not_found
    show_bad = runner.invoke(
        cli.app,
        ["rsi", "show", "../etc", "--store-dir", str(store_dir), "--json"],
    )
    assert show_bad.exit_code != 0
    assert _json(show_bad)["error"]["code"] == "not_found"

    # provider validation when LLM/benchmark is needed
    bad_provider = runner.invoke(
        cli.app,
        [
            "rsi",
            "evolve",
            "--suite",
            str(suite),
            "--evaluator",
            "benchmark",
            "--proposer",
            "heuristic",
            "--provider",
            "nope",
            "--store-dir",
            str(store_dir),
            "--json",
        ],
    )
    assert bad_provider.exit_code != 0
    assert _json(bad_provider)["error"]["code"] == "invalid_argument"


def test_cli_benchmark_backend_error_returns_json_evaluator_error(tmp_path, monkeypatch):
    import agent.main as main_cli
    from tests.support.llm_harness import ScriptedLLM

    monkeypatch.setattr(
        main_cli,
        "build_llm",
        lambda provider, model=None, config=None: ScriptedLLM(),
    )
    tasks_dir = tmp_path / "bad-tasks"
    for task_id in ("t1", "g1", "s1"):
        d = tasks_dir / task_id
        d.mkdir(parents=True)
        # Valid suite id but malformed benchmark task schema (missing fields).
        (d / "task.json").write_text(json.dumps({"id": task_id}), encoding="utf-8")
        (d / "issue.md").write_text("task", encoding="utf-8")
    manifest = tmp_path / "bad-suite.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": "bad-tasks",
                "tasks_dir": "bad-tasks",
                "splits": {"train": ["t1"], "gate": ["g1"], "sealed": ["s1"]},
            }
        ),
        encoding="utf-8",
    )
    store_dir = tmp_path / "store"
    runner = CliRunner()
    result = runner.invoke(
        cli.app,
        [
            "rsi",
            "evolve",
            "--suite",
            str(manifest),
            "--evaluator",
            "benchmark",
            "--proposer",
            "heuristic",
            "--store-dir",
            str(store_dir),
            "--generations",
            "1",
            "--json",
        ],
    )
    assert result.exit_code != 0, result.output
    payload = _json(result)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "evaluator_error"


def test_resolve_effective_model_flows_into_arena_meta_and_cache_key(tmp_path, monkeypatch):
    from agent.config import AsterwyndConfig
    from agent.rsi.cli import _build_evolve_arena, _resolve_effective_model
    from agent.rsi.store import EvolutionStore
    from agent.rsi.suite import load_suite
    from agent.rsi.model import default_root_playbook

    monkeypatch.delenv("ASTERWYND_MODEL", raising=False)
    assert _resolve_effective_model("openai", "explicit") == "explicit"
    assert _resolve_effective_model("openai", None) == "gpt-4"
    assert _resolve_effective_model("anthropic", None) == "claude-sonnet-4-20250514"
    monkeypatch.setenv("ASTERWYND_MODEL", "env-model-a")
    assert _resolve_effective_model("openai", None) == "env-model-a"

    suite = load_suite(make_suite(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    store = EvolutionStore(tmp_path / "store")
    config = AsterwyndConfig()
    arena_a = _build_evolve_arena(
        evaluator="benchmark",
        config=config,
        suite=suite,
        seed=0,
        provider="openai",
        model=None,
        source_repo=repo,
        runs_dir=tmp_path / "runs",
        store=store,
    )
    assert arena_a.meta.model == "env-model-a"
    key_a = arena_a.cache_key(default_root_playbook(), "train")

    monkeypatch.setenv("ASTERWYND_MODEL", "env-model-b")
    arena_b = _build_evolve_arena(
        evaluator="benchmark",
        config=config,
        suite=suite,
        seed=0,
        provider="openai",
        model=None,
        source_repo=repo,
        runs_dir=tmp_path / "runs",
        store=store,
    )
    assert arena_b.meta.model == "env-model-b"
    assert arena_b.cache_key(default_root_playbook(), "train") != key_a
