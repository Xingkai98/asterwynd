"""Workspace-scoped paths for supervisor / bot / thread state (S2)."""
from __future__ import annotations

import re
from pathlib import Path

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _safe_segment(value: str) -> str:
    if not isinstance(value, str) or not SAFE_ID_RE.fullmatch(value):
        raise ValueError(f"invalid supervisor path segment: {value!r}")
    return value


def supervisor_dir(workspace_root: Path | str) -> Path:
    return Path(workspace_root) / ".asterwynd" / "supervisor"


def bots_dir(workspace_root: Path | str) -> Path:
    return supervisor_dir(workspace_root) / "bots"


def bot_record_path(workspace_root: Path | str, bot_id: str) -> Path:
    return bots_dir(workspace_root) / f"{_safe_segment(bot_id)}.json"


def bot_home_dir(workspace_root: Path | str, bot_id: str) -> Path:
    return bots_dir(workspace_root) / _safe_segment(bot_id)


def bot_home_memory_dir(workspace_root: Path | str, bot_id: str) -> Path:
    return bot_home_dir(workspace_root, bot_id) / "memory"


def bot_sessions_dir(workspace_root: Path | str, bot_id: str) -> Path:
    return bot_home_dir(workspace_root, bot_id) / "sessions"


def threads_dir(workspace_root: Path | str) -> Path:
    return supervisor_dir(workspace_root) / "threads"


def thread_record_path(workspace_root: Path | str, thread_id: str) -> Path:
    return threads_dir(workspace_root) / f"{_safe_segment(thread_id)}.json"


def thread_log_path(workspace_root: Path | str, thread_id: str) -> Path:
    return threads_dir(workspace_root) / f"{_safe_segment(thread_id)}.jsonl"


def traces_dir(workspace_root: Path | str) -> Path:
    return Path(workspace_root) / ".asterwynd" / "traces"


def worker_trace_path(workspace_root: Path | str, run_id: str) -> Path:
    return traces_dir(workspace_root) / f"{_safe_segment(run_id)}.json"
