from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agent.llm import LLMResponse, ToolCallDelta
from agent.message import extract_text
from agent.rsi.engine import EvolutionEngine
from agent.rsi.errors import EvaluatorConfigError, EvaluatorTamperError
from agent.rsi.evaluation import Arena, BenchmarkArenaBackend
from agent.rsi.model import (
    ExperienceRecord,
    Playbook,
    PlaybookEntry,
    default_root_playbook,
)
from agent.rsi.reflector import HeuristicReflector
from agent.rsi.store import EvolutionStore
from agent.rsi.suite import load_suite
from benchmarks.agent_runner import AsterwyndRunner
from agent.run_config import AgentMode
from agent.trace_recorder import TraceRecorder
from benchmarks.task_schema import TaskSpec
from tests.support.llm_harness import ScriptedLLM

MARKER = "task's validation command"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        errors="replace",
    )
    return proc.stdout.strip()


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "rsi@example.com")
    _git(repo, "config", "user.name", "RSI")
    (repo / "app.py").write_text("# Version 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    return repo


def make_task(tasks_dir: Path, task_id: str, base_commit: str) -> None:
    d = tasks_dir / task_id
    d.mkdir(parents=True)
    (d / "issue.md").write_text("Update app.py to Version 2.\n", encoding="utf-8")
    (d / "task.json").write_text(
        json.dumps(
            {
                "id": task_id,
                "repo": "local",
                "base_commit": base_commit,
                "problem_statement_file": "issue.md",
                "test_command": "grep -q 'Version 2' app.py",
                "timeout_seconds": 30,
            }
        ),
        encoding="utf-8",
    )


def make_suite(tmp_path: Path, repo: Path):
    tasks_dir = tmp_path / "tasks"
    base_commit = _git(repo, "rev-parse", "HEAD")
    for task_id in ("train-1", "gate-1", "sealed-1"):
        make_task(tasks_dir, task_id, base_commit)
    manifest = tmp_path / "suite.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": "real-suite",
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
    return load_suite(manifest)


def guided_playbook() -> Playbook:
    root = default_root_playbook()
    return Playbook(
        entries=(
            *root.entries,
            PlaybookEntry(
                id="b-verify",
                section="verification",
                text="Before finishing, run the task's validation command and fix any failing checks.",
                evidence_ids=("exp-1",),
            ),
        )
    )


class PlaybookAwareLLM:
    """Deterministic scripted model: edits only when the playbook marker is visible."""

    model = "scripted-eval"
    stream = False

    def __init__(self) -> None:
        self.calls = []
        self.edited = False

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.calls.append(list(messages))
        joined = "\n".join(
            extract_text(message.content)
            if isinstance(message.content, list)
            else str(message.content)
            for message in messages
        )
        has_marker = MARKER in joined
        if has_marker and not self.edited:
            self.edited = True
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCallDelta(
                        id="edit-1",
                        name="Edit",
                        arguments=json.dumps(
                            {
                                "path": "app.py",
                                "old_string": "# Version 1",
                                "new_string": "# Version 2",
                            }
                        ),
                    )
                ],
                stop_reason="tool_calls",
            )
        return LLMResponse(content="Done.", stop_reason="end_turn")

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_benchmark_arena_runs_split_tasks_and_scripted_playbook_changes_score(tmp_path):
    repo = make_repo(tmp_path)
    suite = make_suite(tmp_path, repo)
    runs_dir = tmp_path / "runs"

    def runner_factory(playbook):
        return AsterwyndRunner(
            llm=PlaybookAwareLLM(),
            max_iterations=5,
            playbook=playbook,
            playbook_max_chars=4000,
        )

    backend = BenchmarkArenaBackend(
        source_repo=repo,
        runs_dir=runs_dir,
        runner_factory=runner_factory,
        model="scripted-eval",
        timeout_seconds=30,
    )
    arena = Arena(suite, backend, seed=0)
    root = default_root_playbook()
    root_result = await arena.evaluate(root, "train")
    assert root_result.metrics.success_rate == 0.0
    assert root_result.outcomes[0].task_id == "train-1"
    assert Path(root_result.run_dir).name != ""

    guided = guided_playbook()
    guided_result = await arena.evaluate(guided, "train")
    assert guided_result.metrics.success_rate == 1.0
    assert guided_result.playbook_hash == guided.content_hash()
    assert guided_result.evaluator_meta.backend == "benchmark"
    assert guided_result.evaluator_meta.source_repo_head == _git(repo, "rev-parse", "HEAD")
    # A second evaluation must use a distinct run dir (no second-level collision).
    assert Path(guided_result.run_dir) != Path(root_result.run_dir)
    # Each split run only executed its own task.
    task_dirs = sorted(
        p.name for p in (Path(guided_result.run_dir) / "tasks").iterdir()
    )
    assert task_dirs == ["train-1"]

    # Tamper detection on real suite: modify a task file after suite load.
    (suite.tasks_dir / "gate-1" / "issue.md").write_text("tampered", encoding="utf-8")
    with pytest.raises(EvaluatorTamperError):
        await arena.evaluate(guided, "gate")


def test_benchmark_arena_rejects_unsupported_workflow_mode(tmp_path):
    repo = make_repo(tmp_path)
    for mode in ("template", "dynamic-replay"):
        with pytest.raises(EvaluatorConfigError):
            BenchmarkArenaBackend(
                source_repo=repo,
                runs_dir=tmp_path / "runs",
                runner_factory=lambda pb: AsterwyndRunner(llm=ScriptedLLM()),
                workflow_mode=mode,
            )


@pytest.mark.asyncio
async def test_asterwynd_runner_playbook_injection_changes_behavior(tmp_path):
    (tmp_path / "app.py").write_text("# Version 1\n", encoding="utf-8")
    task = TaskSpec(
        id="task",
        repo="local",
        base_commit="abc",
        problem_statement_file="issue.md",
        test_command="grep -q 'Version 2' app.py",
    )
    llm = PlaybookAwareLLM()
    runner = AsterwyndRunner(
        llm=llm,
        max_iterations=5,
        playbook=guided_playbook(),
        playbook_max_chars=4000,
    )
    trace = TraceRecorder(task_id="task")
    result = await runner.run(
        task=task,
        problem_statement="Update app.py to Version 2.",
        workspace=tmp_path,
        output_dir=tmp_path / "out",
        trace=trace,
    )
    assert result.status == "completed"
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "# Version 2\n"
    assert "## Active Playbook (evolved guidance)" in "\n".join(
        extract_text(m.content) if isinstance(m.content, list) else str(m.content)
        for m in llm.calls[0]
    )

    # Without a playbook the scripted model does not see the marker and makes no edit.
    other = tmp_path / "other"
    other.mkdir()
    (other / "app.py").write_text("# Version 1\n", encoding="utf-8")
    no_playbook_llm = ScriptedLLM(
        [LLMResponse(content="No change needed.", stop_reason="end_turn")]
    )
    runner_no_pb = AsterwyndRunner(llm=no_playbook_llm, max_iterations=5)
    await runner_no_pb.run(
        task=task,
        problem_statement="Update app.py to Version 2.",
        workspace=other,
        output_dir=other / "out",
        trace=TraceRecorder(task_id="task"),
    )
    assert "## Active Playbook" not in "\n".join(
        extract_text(m.content) if isinstance(m.content, list) else str(m.content)
        for m in no_playbook_llm.calls[0].messages
    )
    assert (other / "app.py").read_text(encoding="utf-8") == "# Version 1\n"


@pytest.mark.asyncio
async def test_full_engine_with_real_benchmark_background_is_end_to_end(tmp_path):
    repo = make_repo(tmp_path)
    suite = make_suite(tmp_path, repo)
    store = EvolutionStore(tmp_path / "store")
    store.ensure_root()
    store.upsert_experiences(
        [
            ExperienceRecord(
                id="exp-0001",
                signature="sig-1",
                failure_mode="test_failure",
                subject="test_command",
                outcome="failed",
                summary="validation failed",
                evidence=({"kind": "result"},),
                task_ids=("train-1",),
                run_ids=("r1",),
                source="result.json",
                split="train",
                occurrences=1,
                first_seen_at="2026-01-01T00:00:00+00:00",
                last_seen_at="2026-01-01T00:00:00+00:00",
            )
        ]
    )

    def runner_factory(playbook):
        return AsterwyndRunner(
            llm=PlaybookAwareLLM(),
            max_iterations=5,
            playbook=playbook,
            playbook_max_chars=4000,
        )

    backend = BenchmarkArenaBackend(
        source_repo=repo,
        runs_dir=tmp_path / "eval-runs",
        runner_factory=runner_factory,
        model="scripted-eval",
        timeout_seconds=30,
    )
    arena = Arena(suite, backend, seed=0)
    engine = EvolutionEngine(
        store,
        suite,
        arena,
        HeuristicReflector(),
        max_generations=1,
        seed=0,
        auto_promote=True,
    )
    result = await engine.run(run_id="run-real-e2e")
    assert result.active_after != result.active_before
    assert result.stopped_reason is None
    candidate = store.active_candidate()
    assert candidate.status == "promoted"
    assert candidate.gate_verdict["passed"] is True
    assert candidate.sealed_verdict["passed"] is True
    assert any(
        key.startswith("eval-cache-v1:" + candidate.playbook.content_hash() + ":")
        for key in candidate.evaluations
    )
    report = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert report["evaluator"]["backend"] == "benchmark"
    assert report["synthetic_not_quality_evidence"] is False
