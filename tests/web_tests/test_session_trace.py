"""Unit tests for WebRunTrace / run_trace_path (change supervisor-s0-seams)."""

import json
import os
from pathlib import Path

import pytest

from web.session_trace import WebRunTrace, run_trace_path


def _make_trace(tmp_path, run_id="abc123def456", user="hello", images=0, mode="build"):
    return WebRunTrace(
        workspace_root=tmp_path,
        session_id="session-1",
        run_id=run_id,
        mode=mode,
        user_message=user,
        image_count=images,
    )


def _steps(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["steps"]


def test_run_trace_path_under_workspace(tmp_path):
    target = run_trace_path(tmp_path, "abc123")
    assert target == (tmp_path / ".asterwynd" / "traces" / "abc123.json").resolve()


def test_run_trace_path_none_workspace_uses_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = run_trace_path(None, "abc123")
    assert target == (tmp_path / ".asterwynd" / "traces" / "abc123.json").resolve()


@pytest.mark.parametrize(
    "bad",
    ["", "..", ".", "../x", "a/b", "a\\b", "a:b", "a b", "CON", "nul", "com1", "LPT9"],
)
def test_run_trace_path_rejects_unsafe_run_id(tmp_path, bad):
    with pytest.raises(ValueError):
        run_trace_path(tmp_path, bad)


def test_run_trace_path_rejects_symlink_escape(tmp_path):
    outside = tmp_path.parent / "s0-outside-traces"
    outside.mkdir(exist_ok=True)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    link = workspace / ".asterwynd"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not supported on this platform")
    with pytest.raises(ValueError):
        run_trace_path(workspace, "abc123")


def test_finalize_writes_complete_chain_and_is_idempotent(tmp_path):
    trace = _make_trace(tmp_path, user="你好🚀", images=2)
    trace.on_loop_event("run_started", {})
    trace.trace_recorder.record_iteration(
        0, assistant_preview="hi", input_tokens=1, output_tokens=2,
        model="m", finish_reason="end_turn",
    )
    assert trace.finalize("completed", "done") is True
    assert trace.finalized is True
    target = run_trace_path(tmp_path, "abc123def456")
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["schema_version"] == "1.1"
    assert data["session_id"] == "session-1"
    assert data["run_id"] == "abc123def456"
    assert [s["type"] for s in data["steps"]] == [
        "run_started", "user_message", "llm_iteration", "completion",
    ]
    assert data["steps"][1]["data"]["content"] == "你好🚀"
    assert data["steps"][1]["data"]["image_count"] == 2
    assert data["steps"][-1]["data"]["status"] == "completed"
    assert data["steps"][-1]["data"]["content"] == "done"

    before = target.read_text(encoding="utf-8")
    assert trace.finalize("error", "second") is False
    assert target.read_text(encoding="utf-8") == before


def test_error_completion_content_is_bounded(tmp_path):
    trace = _make_trace(tmp_path)
    trace.on_loop_event("run_started", {})
    long_error = "x" * 10000
    assert trace.finalize("error", long_error) is True
    steps = _steps(run_trace_path(tmp_path, "abc123def456"))
    completion = steps[-1]
    assert completion["type"] == "completion"
    assert completion["data"]["status"] == "error"
    assert completion["data"]["content"].endswith("…[truncated]")
    assert len(completion["data"]["content"]) < 5000


def test_cancelled_status(tmp_path):
    trace = _make_trace(tmp_path)
    trace.on_loop_event("run_started", {})
    assert trace.finalize("cancelled") is True
    steps = _steps(run_trace_path(tmp_path, "abc123def456"))
    assert steps[-1]["data"]["status"] == "cancelled"


def test_resume_header_is_recorded_once(tmp_path):
    trace = _make_trace(tmp_path, user="resume msg")
    trace.record_resume_header()
    trace.record_resume_header()
    assert trace.finalize("completed") is True
    steps = _steps(run_trace_path(tmp_path, "abc123def456"))
    assert [s["type"] for s in steps] == [
        "run_started", "user_message", "completion",
    ]


def test_header_is_ordered_and_renumbered_even_if_added_late(tmp_path):
    trace = _make_trace(tmp_path, user="late user")
    # Adversarial ordering: a tool step arrives before any header step.
    trace.trace_recorder.record_tool_call("Read", {"path": "a.py"})
    assert trace.finalize("completed") is True
    steps = _steps(run_trace_path(tmp_path, "abc123def456"))
    assert [s["type"] for s in steps] == [
        "run_started", "user_message", "tool_call", "completion",
    ]
    assert [s["step"] for s in steps] == [1, 2, 3, 4]


def test_write_failure_is_isolated_and_cleans_temp(tmp_path, monkeypatch):
    import web.session_trace as st

    def boom(target, text):
        raise OSError("disk full")

    monkeypatch.setattr(st, "_atomic_write_text", boom)
    trace = _make_trace(tmp_path)
    trace.on_loop_event("run_started", {})
    assert trace.finalize("completed", "done") is False
    traces_dir = tmp_path / ".asterwynd" / "traces"
    assert not traces_dir.exists() or list(traces_dir.iterdir()) == []


def test_atomic_write_failure_removes_temp_file(tmp_path, monkeypatch):
    import web.session_trace as st

    def fail_replace(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(st.os, "replace", fail_replace)
    trace = _make_trace(tmp_path)
    trace.on_loop_event("run_started", {})
    assert trace.finalize("completed") is False
    traces_dir = tmp_path / ".asterwynd" / "traces"
    assert list(traces_dir.iterdir()) == []


def test_invalid_run_id_finalize_returns_false(tmp_path):
    trace = _make_trace(tmp_path, run_id="../escape")
    assert trace.finalize("completed") is False


def test_run_trace_path_rejects_junction_escape(tmp_path):
    import subprocess

    if os.name != "nt":
        pytest.skip("Windows junction test")
    outside = tmp_path.parent / "s0-junction-outside"
    outside.mkdir(exist_ok=True)
    workspace = tmp_path / "ws-junction"
    workspace.mkdir()
    link = workspace / ".asterwynd"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        pytest.skip(f"junction creation unavailable: {proc.stderr or proc.stdout}")
    with pytest.raises(ValueError):
        run_trace_path(workspace, "abc123")
