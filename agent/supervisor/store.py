"""Workspace-scoped persistence for Supervisor S2 (Bot + Thread + Thread log).

Thread logs reuse the team ``RoomEntry`` JSONL schema (seq/speaker/kind/text/ts)
and the S1 ``append_jsonl_with_seq`` single-allocator lock. No fourth log format
is introduced: ``threads.py`` drives the existing ``RoomLog`` over this store.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path

from agent.file_lock import append_jsonl_with_seq
from agent.supervisor import paths
from agent.supervisor.models import Bot, Thread
from agent.team.models import ENTRY_KINDS, RoomEntry

logger = logging.getLogger("asterwynd.supervisor.store")


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    try:
        tmp.write_text(text, encoding="utf-8", errors="replace")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class SupervisorStore:
    def __init__(self, workspace_root: Path | str) -> None:
        self.workspace_root = Path(workspace_root).resolve()

    # ------------------------------------------------------------------
    # Bots
    # ------------------------------------------------------------------

    def save_bot(self, bot: Bot) -> None:
        atomic_write_text(
            paths.bot_record_path(self.workspace_root, bot.id),
            json.dumps(bot.to_dict(), ensure_ascii=False, indent=2),
        )

    def get_bot(self, bot_id: str) -> Bot | None:
        try:
            path = paths.bot_record_path(self.workspace_root, bot_id)
        except ValueError:
            return None
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            logger.warning("bot record 读取失败 %s: %s", bot_id, exc)
            return None
        return Bot.from_dict(data) if isinstance(data, dict) else None

    def list_bots(self) -> list[Bot]:
        directory = paths.bots_dir(self.workspace_root)
        if not directory.is_dir():
            return []
        bots: list[Bot] = []
        for name in sorted(os.listdir(directory)):
            if not name.endswith(".json"):
                continue
            bot = self.get_bot(name[:-len(".json")])
            if bot is not None:
                bots.append(bot)
        return bots

    # ------------------------------------------------------------------
    # Threads metadata
    # ------------------------------------------------------------------

    def save_thread(self, thread: Thread) -> None:
        thread.touch()
        atomic_write_text(
            paths.thread_record_path(self.workspace_root, thread.id),
            json.dumps(thread.to_dict(), ensure_ascii=False, indent=2),
        )

    def get_thread(self, thread_id: str) -> Thread | None:
        try:
            path = paths.thread_record_path(self.workspace_root, thread_id)
        except ValueError:
            return None
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            logger.warning("thread record 读取失败 %s: %s", thread_id, exc)
            return None
        if not isinstance(data, dict):
            return None
        return Thread.from_dict(data)

    def list_threads(self, bot_id: str | None = None) -> list[Thread]:
        directory = paths.threads_dir(self.workspace_root)
        if not directory.is_dir():
            return []
        threads: list[Thread] = []
        for name in sorted(os.listdir(directory)):
            if not name.endswith(".json"):
                continue
            thread = self.get_thread(name[:-len(".json")])
            if thread is None:
                continue
            if bot_id is not None and thread.bot_id != bot_id:
                continue
            threads.append(thread)
        threads.sort(key=lambda t: t.updated_at, reverse=True)
        return threads

    def find_thread_by_dedupe(self, bot_id: str, canonical_key: str) -> Thread | None:
        for thread in self.list_threads(bot_id=bot_id):
            if canonical_key == thread.dedupe_key or canonical_key in thread.dedupe_keys:
                return thread
        return None

    def find_thread_for_worker(self, subagent_id: str, run_id: str | None = None) -> Thread | None:
        for thread in self.list_threads():
            worker = thread.worker or {}
            if worker.get("subagent_id") != subagent_id:
                continue
            if run_id is None or worker.get("run_id") == run_id or run_id in (worker.get("run_ids") or []):
                return thread
        return None

    # ------------------------------------------------------------------
    # Thread log (RoomEntry JSONL; reused by RoomLog via adapter)
    # ------------------------------------------------------------------

    def append_thread_log(
        self,
        thread_id: str,
        *,
        speaker: str | None,
        kind: str,
        text: str,
        ts: str,
    ) -> RoomEntry:
        if kind not in ENTRY_KINDS:
            raise ValueError(f"unknown thread log kind: {kind!r}")
        record = {
            "speaker": speaker,
            "kind": kind,
            "text": text,
            "ts": ts,
        }
        written = append_jsonl_with_seq(
            paths.thread_log_path(self.workspace_root, thread_id),
            record,
        )
        return RoomEntry.from_dict(written)

    def read_thread_log(self, thread_id: str) -> list[RoomEntry]:
        try:
            path = paths.thread_log_path(self.workspace_root, thread_id)
        except ValueError:
            return []
        if not path.is_file():
            return []
        entries: list[RoomEntry] = []
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    entries.append(RoomEntry.from_dict(data))
        return entries


class ThreadRoomStoreAdapter:
    """Adapter that lets the existing ``RoomLog`` drive a Thread's metadata + log."""

    def __init__(self, store: SupervisorStore) -> None:
        self._store = store

    def read_room_log(self, thread_id: str) -> list[RoomEntry]:
        return self._store.read_thread_log(thread_id)

    def append_room_log(
        self,
        thread_id: str,
        *,
        speaker: str | None,
        kind: str,
        text: str,
        ts: str,
    ) -> RoomEntry:
        return self._store.append_thread_log(
            thread_id, speaker=speaker, kind=kind, text=text, ts=ts
        )

    def get_room(self, thread_id: str) -> Thread | None:
        return self._store.get_thread(thread_id)

    def save_room(self, thread: Thread) -> None:
        self._store.save_thread(thread)
