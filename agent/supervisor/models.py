"""Pure data models for Supervisor S2: Bot identity and Thread metadata.

Thread stores ownership + summaries/refs only. Messages stay in the
``RoomLog`` JSONL entries (``RoomEntry`` schema), amounts stay authoritative in
``CostLedger`` (``budget`` here is a display cache), workflow node events stay
in ``WorkflowStore``. See design.md "四真相源边界".
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

SUPERVISOR_SOURCES = ("user", "inbox", "trigger", "watchdog")
SUBSCRIBER_MODES = ("digest", "live")
GATE_STATES = ("open", "blocked", "passed")


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _new_bot_id() -> str:
    return "b" + uuid.uuid4().hex[:12]


def _new_thread_id() -> str:
    return "t" + uuid.uuid4().hex[:12]


@dataclass
class Bot:
    """Persistent personal-agent identity (id/name/persona/system prompt/home)."""
    name: str
    persona: str = ""
    system_prompt: str = ""
    id: str = ""
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = _new_bot_id()
        now = _now_iso()
        if not self.created_at:
            self.created_at = now
        if not self.updated_at:
            self.updated_at = self.created_at

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "persona": self.persona,
            "system_prompt": self.system_prompt,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Bot":
        return cls(
            id=str(data.get("id", "")),
            name=str(data.get("name", "")),
            persona=str(data.get("persona", "")),
            system_prompt=str(data.get("system_prompt", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


@dataclass
class Thread:
    """Thread metadata (<200 lines): ownership, goal/gate/budget/dedupe/subscriber."""
    bot_id: str
    goal: str = ""
    gate: str = "open"
    budget: dict = field(
        default_factory=lambda: {"used": {"tokens": 0, "runs": 0}, "display_cache": True}
    )
    dedupe_key: str | None = None
    dedupe_keys: list[str] = field(default_factory=list)
    subscriber_mode: str = "digest"
    #: Display-only routing badge: "fast" | "router" | "" (updated on dispatch).
    route: str = ""
    #: worker refs only: subagent_id/run_id/run_ids/result_refs/trace_refs
    worker: dict = field(
        default_factory=lambda: {
            "subagent_id": None,
            "run_id": None,
            "run_ids": [],
            "result_refs": [],
            "trace_refs": [],
        }
    )
    #: RoomLog per-member injection cursor (member_id -> seq)
    seen: dict[str, int] = field(default_factory=dict)
    status: str = "open"
    id: str = ""
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = _new_thread_id()
        now = _now_iso()
        if not self.created_at:
            self.created_at = now
        if not self.updated_at:
            self.updated_at = self.created_at
        if self.dedupe_key and self.dedupe_key not in self.dedupe_keys:
            self.dedupe_keys.append(self.dedupe_key)

    def touch(self) -> None:
        self.updated_at = _now_iso()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "bot_id": self.bot_id,
            "goal": self.goal,
            "gate": self.gate,
            "budget": self.budget,
            "dedupe_key": self.dedupe_key,
            "dedupe_keys": list(self.dedupe_keys),
            "subscriber_mode": self.subscriber_mode,
            "route": self.route,
            "worker": self.worker,
            "seen": dict(self.seen),
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Thread":
        return cls(
            id=str(data.get("id", "")),
            bot_id=str(data.get("bot_id", "")),
            goal=str(data.get("goal", "")),
            gate=str(data.get("gate") or "open"),
            budget=data.get("budget") or {"used": {"tokens": 0, "runs": 0}, "display_cache": True},
            dedupe_key=data.get("dedupe_key") or None,
            dedupe_keys=[str(k) for k in (data.get("dedupe_keys") or [])],
            subscriber_mode=str(data.get("subscriber_mode") or "digest"),
            route=str(data.get("route") or ""),
            worker={
                "subagent_id": None, "run_id": None, "run_ids": [],
                "result_refs": [], "trace_refs": [],
                **{
                    key: (list(value) if isinstance(value, list) else value)
                    for key, value in (data.get("worker") or {}).items()
                },
            },
            seen={str(k): int(v) for k, v in (data.get("seen") or {}).items()},
            status=str(data.get("status") or "open"),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


@dataclass
class SupervisorRequest:
    bot_id: str
    text: str
    source: str = "user"
    thread_id: str | None = None
    dedupe_key: str | None = None
    actor_run_id: str | None = None
    explicit_action: str | None = None
