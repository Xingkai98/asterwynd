"""Workspace-scoped paths for read-only Trigger state and evidence (S3)."""
from __future__ import annotations

import re
from pathlib import Path

SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _safe_segment(value: str) -> str:
    if not isinstance(value, str) or not SAFE_SEGMENT_RE.fullmatch(value):
        raise ValueError(f"invalid trigger path segment: {value!r}")
    return value


def triggers_dir(workspace_root: Path | str) -> Path:
    return Path(workspace_root) / ".asterwynd" / "supervisor" / "triggers"


def state_dir(workspace_root: Path | str) -> Path:
    return triggers_dir(workspace_root) / "state"


def source_state_path(workspace_root: Path | str, source_id: str) -> Path:
    return state_dir(workspace_root) / f"{_safe_segment(source_id)}.json"


def evidence_path(workspace_root: Path | str) -> Path:
    return triggers_dir(workspace_root) / "evidence.jsonl"


def self_writes_path(workspace_root: Path | str) -> Path:
    return triggers_dir(workspace_root) / "self_writes.json"
