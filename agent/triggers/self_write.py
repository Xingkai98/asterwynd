"""Persistent self-write fingerprints for fs trigger suppression (S3).

``Write``/``Edit`` notify ``WorkspacePolicy.record_write``; the observer is
mounted on the SupervisorService WorkspacePolicy (used by Web/CLI supervisor
send and Worker runs independent of TriggerRuntime) and records the resulting
file fingerprint here (persisted across processes). The fs source consumes a
matching fingerprint instead of emitting a trigger event, so the agent's own
writes never re-trigger itself.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from agent.triggers import paths
from agent.triggers.fingerprint import (
    file_fingerprint,
    self_write_fingerprint_matches,
)
from agent.triggers.store import atomic_write_json

logger = logging.getLogger("asterwynd.triggers.self_write")

DEFAULT_MAX_SELF_WRITE_ENTRIES = 500


class SelfWriteRegistry:
    def __init__(
        self,
        workspace_root: Path | str,
        *,
        max_entries: int = DEFAULT_MAX_SELF_WRITE_ENTRIES,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.path = paths.self_writes_path(self.workspace_root)
        self.max_entries = int(max_entries)
        self._entries: list[dict] = self._load()

    def _load(self) -> list[dict]:
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            logger.warning("self-write registry 读取失败: %s", exc)
            return []
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []
        return [entry for entry in entries if isinstance(entry, dict)]

    def _save(self) -> None:
        try:
            atomic_write_json(
                self.path,
                {"schema": "trigger-self-writes/v1", "entries": self._entries},
            )
        except Exception:  # noqa: BLE001 - self-write evidence must not break tools
            logger.warning("self-write registry 写入失败", exc_info=True)

    def observe(self, path, info: dict) -> dict | None:
        """WorkspacePolicy write observer compatible with all worker paths."""
        from agent.subagent.context import current_run_id

        actor_run_id = info.get("actor_run_id") or current_run_id()
        return self.record(
            path,
            tool=str(info.get("tool") or ""),
            actor_run_id=actor_run_id,
            relative_path=info.get("relative_path"),
        )

    def record(
        self,
        path: str | Path,
        *,
        tool: str = "",
        actor_run_id: str | None = None,
        relative_path: str | None = None,
    ) -> dict | None:
        # Refresh from disk so markers written by another process are not
        # clobbered (atomic whole-file write, single-writer last-write-wins).
        self._entries = self._load()
        target = Path(path)
        if not target.is_absolute():
            target = self.workspace_root / target
        try:
            resolved = target.resolve()
            rel = relative_path or resolved.relative_to(self.workspace_root).as_posix()
        except (OSError, ValueError):
            return None
        try:
            fingerprint = file_fingerprint(resolved)
        except OSError as exc:
            logger.warning("self-write fingerprint 失败 %s: %s", rel, exc)
            return None
        entry = {
            "relative_path": rel,
            "sha256": fingerprint["sha256"],
            "size": fingerprint["size"],
            "mtime_ns": fingerprint["mtime_ns"],
            "tool": tool or "",
            "actor_run_id": actor_run_id,
            "recorded_at": time.time(),
        }
        # Latest write per path wins; intermediate states are never observed
        # by the poll-based fs source anyway.
        self._entries = [
            existing
            for existing in self._entries
            if existing.get("relative_path") != rel
        ]
        self._entries.append(entry)
        if len(self._entries) > self.max_entries:
            self._entries = self._entries[-self.max_entries:]
        self._save()
        return dict(entry)

    def consume_if_match(
        self, relative_path: str, fingerprint: dict | None
    ) -> dict | None:
        if not fingerprint:
            return None
        self._entries = self._load()
        match_index = None
        for index, entry in enumerate(self._entries):
            if entry.get("relative_path") != relative_path:
                continue
            if self_write_fingerprint_matches(entry, fingerprint):
                match_index = index
                break
        if match_index is None:
            return None
        matched = dict(self._entries[match_index])
        # Consume every marker for this path so a later external write of the
        # same content is not suppressed by a stale entry.
        self._entries = [
            entry
            for entry in self._entries
            if entry.get("relative_path") != relative_path
        ]
        self._save()
        return matched

    def entries(self) -> list[dict]:
        return [dict(entry) for entry in self._entries]

    def reload(self) -> None:
        self._entries = self._load()
