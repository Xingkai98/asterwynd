"""Workspace persistence for trigger source state + event evidence (S3).

These files are operational state/evidence for trigger sources, not a new
transcript/ledger/Thread log: messages stay in SessionStore/Thread RoomLog,
money stays in CostLedger, workflow events stay in WorkflowStore.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from agent.file_lock import append_jsonl_with_seq
from agent.triggers import paths

logger = logging.getLogger("asterwynd.triggers.store")


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    try:
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TriggerStateStore:
    """Per-source state JSON + append-only trigger evidence JSONL."""

    def __init__(self, workspace_root: Path | str) -> None:
        self.workspace_root = Path(workspace_root).resolve()

    def read_source_state(self, source_id: str) -> dict:
        path = paths.source_state_path(self.workspace_root, source_id)
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            logger.warning("trigger state 读取失败 %s: %s", source_id, exc)
            return {}
        return data if isinstance(data, dict) else {}

    def save_source_state(self, source_id: str, state: dict) -> None:
        atomic_write_json(
            paths.source_state_path(self.workspace_root, source_id),
            state,
        )

    def append_evidence(self, record: dict) -> dict:
        payload = dict(record)
        payload.setdefault("schema", "trigger-evidence/v1")
        payload.setdefault("ts", _now_iso())
        written = append_jsonl_with_seq(
            paths.evidence_path(self.workspace_root), payload
        )
        return written

    def read_evidence(self, *, limit: int | None = None) -> list[dict]:
        path = paths.evidence_path(self.workspace_root)
        if not path.is_file():
            return []
        entries: list[dict] = []
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(data, dict):
                        entries.append(data)
        except OSError as exc:
            logger.warning("trigger evidence 读取失败: %s", exc)
            return []
        if limit is not None and limit >= 0:
            return entries[-limit:] if limit else []
        return entries
