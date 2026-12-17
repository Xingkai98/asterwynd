"""Thread metadata + RoomLog reuse (Supervisor S2).

Threads reuse the team ``RoomLog`` for seq allocation, per-member cursors,
bounded injection slices and rendered lines. This module only adds the small
Thread metadata surface (goal / gate / budget.used display cache / dedupe_key /
subscriber_mode / worker refs) — no new log format, no message copies.
"""
from __future__ import annotations

from agent.supervisor.models import (
    GATE_STATES,
    SUBSCRIBER_MODES,
    Thread,
)
from agent.supervisor.store import SupervisorStore, ThreadRoomStoreAdapter
from agent.team.models import RoomEntry
from agent.team.roomlog import RoomLog, render_lines

DEFAULT_WORKER_SUMMARY_CHARS = 100
#: Hard upper bound for any non-worker text written into a Thread log entry.
#: Thread logs keep bounded excerpts/summaries + refs only (never full
#: transcripts); the full task stays in the Worker/AgentLoop transcript.
THREAD_LOG_TEXT_LIMIT = 240


def bounded_thread_text(text: str, limit: int = THREAD_LOG_TEXT_LIMIT) -> str:
    text = "" if text is None else str(text)
    if limit <= 0 or len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1] + "…"


def bounded_worker_summary(text: str, limit: int = DEFAULT_WORKER_SUMMARY_CHARS) -> str:
    text = " ".join((text or "").split())
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1] + "…"


class ThreadManager:
    def __init__(self, workspace_root, *, time_source=None) -> None:
        self.store = SupervisorStore(workspace_root)
        self.workspace_root = self.store.workspace_root
        self._adapter = ThreadRoomStoreAdapter(self.store)
        self._time_source = time_source

    # -- metadata ------------------------------------------------------

    def create_thread(
        self,
        bot_id: str,
        *,
        goal: str = "",
        gate: str = "open",
        dedupe_key: str | None = None,
        subscriber_mode: str = "digest",
    ) -> Thread:
        if gate not in GATE_STATES:
            raise ValueError(f"invalid thread gate: {gate!r}")
        if subscriber_mode not in SUBSCRIBER_MODES:
            raise ValueError(f"invalid subscriber_mode: {subscriber_mode!r}")
        thread = Thread(
            bot_id=bot_id,
            goal=goal,
            gate=gate,
            dedupe_key=dedupe_key,
            dedupe_keys=[dedupe_key] if dedupe_key else [],
            subscriber_mode=subscriber_mode,
        )
        self.store.save_thread(thread)
        return thread

    def get_thread(self, thread_id: str) -> Thread | None:
        return self.store.get_thread(thread_id)

    def list_threads(self, bot_id: str | None = None) -> list[Thread]:
        return self.store.list_threads(bot_id=bot_id)

    def save_thread(self, thread: Thread) -> None:
        self.store.save_thread(thread)

    def update_thread(
        self,
        thread_id: str,
        *,
        goal: str | None = None,
        gate: str | None = None,
        subscriber_mode: str | None = None,
        dedupe_key: str | None = None,
    ) -> Thread:
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(f"unknown thread: {thread_id}")
        if goal is not None:
            thread.goal = goal
        if gate is not None:
            if gate not in GATE_STATES:
                raise ValueError(f"invalid thread gate: {gate!r}")
            thread.gate = gate
        if subscriber_mode is not None:
            if subscriber_mode not in SUBSCRIBER_MODES:
                raise ValueError(f"invalid subscriber_mode: {subscriber_mode!r}")
            thread.subscriber_mode = subscriber_mode
        if dedupe_key is not None:
            thread.dedupe_key = dedupe_key
            if dedupe_key not in thread.dedupe_keys:
                thread.dedupe_keys.append(dedupe_key)
        self.store.save_thread(thread)
        return thread

    @staticmethod
    def canonical_dedupe_key(source: str, dedupe_key: str | None) -> str | None:
        if not dedupe_key:
            return None
        return f"{source}:{dedupe_key}"

    def find_by_dedupe(self, bot_id: str, canonical_key: str | None) -> Thread | None:
        if not canonical_key:
            return None
        return self.store.find_thread_by_dedupe(bot_id, canonical_key)

    # -- RoomLog log surface ------------------------------------------

    def log(self, thread_id: str) -> RoomLog:
        return RoomLog(
            self._adapter,
            thread_id,
            time_source=self._time_source,
        )

    def entries(self, thread_id: str) -> list[RoomEntry]:
        return self.log(thread_id).entries()

    def append_user(self, thread_id: str, text: str, *, source: str = "user") -> RoomEntry:
        log = self.log(thread_id)
        bounded = bounded_thread_text(text)
        if source == "user":
            return log.append_user(bounded)
        return log.append(speaker=source, kind="post", text=bounded)

    def append_system(self, thread_id: str, text: str) -> RoomEntry:
        return self.log(thread_id).append_system(bounded_thread_text(text))

    def append_worker_result(
        self,
        thread_id: str,
        *,
        subagent_id: str,
        run_id: str,
        status: str,
        summary: str,
        trace_ref: str | None = None,
        result_ref: str | None = None,
        tokens: int = 0,
        summary_limit: int = DEFAULT_WORKER_SUMMARY_CHARS,
    ) -> RoomEntry:
        bounded = bounded_worker_summary(summary, limit=summary_limit)
        text = f"[{status}] {bounded}"
        if trace_ref:
            text += f" | trace: {trace_ref}"
        entry = self.log(thread_id).append(
            speaker=f"worker:{subagent_id}", kind="post", text=text
        )
        thread = self.store.get_thread(thread_id)
        if thread is not None:
            worker = thread.worker
            worker["subagent_id"] = subagent_id
            worker["run_id"] = run_id
            run_ids = list(worker.get("run_ids") or [])
            if run_id not in run_ids:
                run_ids.append(run_id)
            worker["run_ids"] = run_ids
            if result_ref:
                result_refs = list(worker.get("result_refs") or [])
                if result_ref not in result_refs:
                    result_refs.append(result_ref)
                worker["result_refs"] = result_refs
            if trace_ref:
                trace_refs = list(worker.get("trace_refs") or [])
                if trace_ref not in trace_refs:
                    trace_refs.append(trace_ref)
                worker["trace_refs"] = trace_refs
            used = thread.budget.setdefault("used", {"tokens": 0, "runs": 0})
            used["tokens"] = int(used.get("tokens", 0)) + int(tokens or 0)
            used["runs"] = int(used.get("runs", 0)) + 1
            thread.budget["display_cache"] = True
            thread.status = "idle"
            self.store.save_thread(thread)
        return entry

    # -- RoomLog cursor / bounded injection ---------------------------

    def advance_seen(self, thread_id: str, member_id: str) -> None:
        self.log(thread_id).advance_seen(member_id)

    def seen_cursor(self, thread_id: str, member_id: str) -> int | None:
        return self.log(thread_id).seen_cursor(member_id)

    def build_injection(
        self,
        thread_id: str,
        member_id: str,
        *,
        round_start: int | None = None,
    ) -> dict:
        log = self.log(thread_id)
        if round_start is None:
            round_start = log.seq or 1
        view = log.build_injection(member_id, round_start=round_start)
        names = {"user": "User"}
        view["rendered"] = {
            "earlier": render_lines(view["earlier"], speaker_names=names),
            "current": render_lines(view["current"], speaker_names=names),
        }
        return view

    def read_thread(self, thread_id: str, *, limit: int = 24) -> dict:
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(f"unknown thread: {thread_id}")
        entries = self.store.read_thread_log(thread_id)
        bounded_limit = max(1, min(int(limit), 100))
        return {
            "thread": thread.to_dict(),
            "seq": entries[-1].seq if entries else 0,
            "entries": [e.to_dict() for e in entries[-bounded_limit:]],
            "truncated": len(entries) > bounded_limit,
        }
