from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from benchmarks.agent_runner import FakeAgentRunner
from benchmarks.runner import BenchmarkRunner


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        errors="replace",
    ).stdout.strip()


def make_tasks(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "b@example.com")
    _git(repo, "config", "user.name", "B")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    base = _git(repo, "rev-parse", "HEAD")
    tasks_dir = tmp_path / "tasks"
    for name in ("task-a", "task-b", "task-c"):
        d = tasks_dir / name
        d.mkdir(parents=True)
        (d / "issue.md").write_text(f"task {name}", encoding="utf-8")
        (d / "task.json").write_text(
            json.dumps(
                {
                    "id": name,
                    "repo": "local",
                    "base_commit": base,
                    "problem_statement_file": "issue.md",
                    "test_command": "git status --porcelain",
                    "timeout_seconds": 30,
                }
            ),
            encoding="utf-8",
        )
    return repo, tasks_dir


@pytest.mark.asyncio
async def test_run_all_task_ids_none_runs_all(tmp_path):
    repo, tasks_dir = make_tasks(tmp_path)
    runner = BenchmarkRunner(
        agent_runner=FakeAgentRunner(),
        source_repo=repo,
        runs_dir=tmp_path / "runs",
    )
    metadata = await runner.run_all(tasks_dir, run_id="all")
    assert metadata.task_count == 3
    done = sorted(p.name for p in (tmp_path / "runs" / "all" / "tasks").iterdir())
    assert done == ["task-a", "task-b", "task-c"]


@pytest.mark.asyncio
async def test_run_all_task_ids_subset_and_empty_and_unknown(tmp_path):
    repo, tasks_dir = make_tasks(tmp_path)
    runner = BenchmarkRunner(
        agent_runner=FakeAgentRunner(),
        source_repo=repo,
        runs_dir=tmp_path / "runs",
    )
    metadata = await runner.run_all(tasks_dir, run_id="subset", task_ids={"task-b"})
    assert metadata.task_count == 1
    assert metadata.passed == 1
    done = sorted(p.name for p in (tmp_path / "runs" / "subset" / "tasks").iterdir())
    assert done == ["task-b"]

    empty = await runner.run_all(tasks_dir, run_id="empty", task_ids=set())
    assert empty.task_count == 0
    assert (tmp_path / "runs" / "empty" / "run.json").exists()
    assert (tmp_path / "runs" / "empty" / "summary.md").exists()

    with pytest.raises(ValueError, match="missing-task"):
        await runner.run_all(
            tasks_dir,
            run_id="unknown",
            task_ids={"task-b", "missing-task"},
        )
    assert not (tmp_path / "runs" / "unknown").exists()
