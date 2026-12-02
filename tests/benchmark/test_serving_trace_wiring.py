# tests/benchmark/test_serving_trace_wiring.py
import json
import subprocess
from pathlib import Path

import pytest

from agent.config import ServingConfig
from agent.llm import LLMResponse
from agent.loop import AgentLoop
from agent.message import Message
from agent.request_trace import (
    JsonlTraceSink,
    install_trace_sink,
    reset_trace_sink,
)
from agent.tools.registry import ToolRegistry
from agent.trace_recorder import TraceRecorder
from benchmarks.agent_runner import AgentRunner, AsterwyndRunner
from benchmarks.models import AgentRunResult, RunMetadata, TaskResult, render_summary
from benchmarks.runner import BenchmarkRunner
from benchmarks.task_schema import TaskSpec
from tests.support.llm_harness import ScriptedLLM


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, errors="replace"
    )


def _git_out(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, errors="replace"
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "bench@example.com")
    _git(repo, "config", "user.name", "Bench")
    (repo / "app.py").write_text("# Version 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _task_dir(tmp_path: Path, base_commit: str) -> Path:
    root = tmp_path / "tasks" / "task-1"
    root.mkdir(parents=True)
    (root / "issue.md").write_text("Update app.py to Version 2.\n", encoding="utf-8")
    (root / "task.json").write_text(
        json.dumps(
            {
                "id": "task-1",
                "repo": "local",
                "base_commit": base_commit,
                "problem_statement_file": "issue.md",
                "test_command": "grep -q 'Version 2' app.py",
                "timeout_seconds": 30,
                "gold_patch_file": "gold.patch",
                "test_patch_file": None,
            }
        ),
        encoding="utf-8",
    )
    (root / "gold.patch").write_text("gold reference\n", encoding="utf-8")
    return root


class _CompleteEditRunner(AgentRunner):
    async def run(self, task, problem_statement, workspace, output_dir, trace):
        target = workspace / "app.py"
        target.write_text(
            target.read_text(encoding="utf-8").replace("Version 1", "Version 2"),
            encoding="utf-8",
        )
        trace.record_edit("app.py", "ok", "Version 1 -> Version 2")
        return AgentRunResult(status="completed", iterations=1, tool_calls=0, edit_count=1)


@pytest.mark.asyncio
async def test_asterwynd_runner_writes_serving_trace_under_installed_sink(tmp_path):
    (tmp_path / "app.py").write_text("# Version 1\n", encoding="utf-8")
    task = TaskSpec(
        id="task",
        repo="local",
        base_commit="abc",
        problem_statement_file="issue.md",
        test_command="true",
    )
    llm = ScriptedLLM([LLMResponse(content="done", stop_reason="end_turn")])
    runner = AsterwyndRunner(llm=llm, max_iterations=2)
    sink = JsonlTraceSink(tmp_path / "serving_trace.jsonl")
    token = install_trace_sink(sink)
    try:
        await runner.run(
            task=task,
            problem_statement="noop",
            workspace=tmp_path,
            output_dir=tmp_path / "out",
            trace=TraceRecorder(task_id="task"),
        )
    finally:
        reset_trace_sink(token)
        sink.close()
    records = [
        json.loads(line)
        for line in (tmp_path / "serving_trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 1
    assert records[0]["provider"] == "fake"
    assert records[0]["status"] == "ok"


@pytest.mark.asyncio
async def test_nested_loop_inherits_sink_without_constructor_argument(tmp_path):
    class _LLM:
        provider_name = "fake"

        async def chat(self, messages, tools=None, model="gpt-4"):
            return LLMResponse(content="ok", stop_reason="stop")

    from agent.request_trace import ensure_root_session_id, reset_root_session_id

    sink = JsonlTraceSink(tmp_path / "serving_trace.jsonl")
    token = install_trace_sink(sink)
    root_token = ensure_root_session_id("root")
    try:
        parent = AgentLoop(llm=_LLM(), tool_registry=ToolRegistry())
        await parent.run([Message(role="user", content="hi")], session_id="root")
        # A nested loop built without any sink argument still writes through
        # the run-scoped ContextVar and inherits the parent's root session.
        child = AgentLoop(llm=_LLM(), tool_registry=ToolRegistry())
        await child.run([Message(role="user", content="hi")], session_id="child")
    finally:
        if root_token is not None:
            reset_root_session_id(root_token)
        reset_trace_sink(token)
        sink.close()
    records = [
        json.loads(line)
        for line in (tmp_path / "serving_trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 2
    assert {record["session_id"] for record in records} == {"root"}


@pytest.mark.asyncio
async def test_benchmark_run_aggregates_truncation(repo, tmp_path, monkeypatch):
    class _TruncatedSink:
        truncated = True
        errors = 0

        def write(self, record):
            pass

        def close(self):
            pass

    monkeypatch.setattr(
        "benchmarks.runner.JsonlTraceSink",
        lambda *args, **kwargs: _TruncatedSink(),
    )
    base_commit = _git_out(repo, "rev-parse", "HEAD")
    task_dir = _task_dir(tmp_path, base_commit)
    runner = BenchmarkRunner(
        agent_runner=_CompleteEditRunner(),
        source_repo=repo,
        runs_dir=tmp_path / "runs",
        serving_config=ServingConfig(trace_enabled=True),
    )
    metadata = await runner.run_all(tmp_path / "tasks", run_id="run-1")
    assert metadata.serving_trace_truncated is True
    assert metadata.serving_trace_truncated_tasks == ["task-1"]
    run_json = json.loads(
        (tmp_path / "runs" / "run-1" / "run.json").read_text(encoding="utf-8")
    )
    assert run_json["serving_trace_truncated"] is True
    assert run_json["serving_trace_truncated_tasks"] == ["task-1"]
    summary = (tmp_path / "runs" / "run-1" / "summary.md").read_text(encoding="utf-8")
    assert "Serving trace truncated" in summary


def test_run_metadata_truncation_roundtrip():
    metadata = RunMetadata(
        run_id="r",
        agent="fake",
        serving_trace_truncated=True,
        serving_trace_truncated_tasks=["a"],
    )
    assert RunMetadata.from_dict(metadata.to_dict()).serving_trace_truncated_tasks == ["a"]
    task = TaskResult(task_id="a", agent="fake", serving_trace_truncated=True)
    assert task.to_dict()["serving_trace_truncated"] is True
    assert "Serving trace truncated" in render_summary([task])


def test_aggregated_evaluation_report_discloses_serving_trace_truncation():
    from benchmarks.report import aggregate_results, render_report

    task = TaskResult(task_id="task-truncated", agent="fake", serving_trace_truncated=True)
    report = render_report(aggregate_results([[task]]))
    assert "Serving Trace 可用性" in report
    assert "task-truncated" in report
    assert "serving_trace_truncated" in report
