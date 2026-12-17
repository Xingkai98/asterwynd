"""Pure data models for the read-only Trigger subsystem (S3)."""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field

#: Source kinds with a concrete read-only implementation.
IMPLEMENTED_SOURCE_KINDS = ("cron", "fs")
#: Reserved interfaces: declared in config only with ``enabled: false``.
RESERVED_SOURCE_KINDS = ("benchmark", "ci", "im")
ALL_SOURCE_KINDS = (*IMPLEMENTED_SOURCE_KINDS, *RESERVED_SOURCE_KINDS)
#: Read-only sources may only request normal dispatch (no write/approval actions).
READONLY_ALLOWED_ACTIONS = (None, "dispatch")


@dataclass
class TriggerEvent:
    """One event emitted by a read-only trigger source or injected for tests.

    ``source`` is the source kind (``cron``/``fs``); the message provenance
    delivered to the Bot/Worker is always ``Message.source == "trigger"``
    (via ``SupervisorService.send_message``), never ``user``.
    """
    source: str = ""
    source_id: str = ""
    event_type: str = ""
    dedupe_key: str = ""
    text: str = ""
    bot_id: str | None = None
    thread_id: str | None = None
    actor_run_id: str | None = None
    explicit_action: str | None = None
    evidence: dict = field(default_factory=dict)
    read_only: bool = True
    suppressed: bool = False
    suppression_reason: str = ""
    created_at: float = field(default_factory=time.time)
    event_id: str = ""

    def __post_init__(self) -> None:
        if not self.event_id:
            self.event_id = "evt-" + uuid.uuid4().hex[:12]

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id,
            "source": self.source,
            "source_id": self.source_id,
            "event_type": self.event_type,
            "dedupe_key": self.dedupe_key,
            "text": self.text,
            "bot_id": self.bot_id,
            "thread_id": self.thread_id,
            "actor_run_id": self.actor_run_id,
            "explicit_action": self.explicit_action,
            "evidence": self.evidence,
            "read_only": self.read_only,
            "suppressed": self.suppressed,
            "suppression_reason": self.suppression_reason,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TriggerEvent":
        return cls(
            event_id=str(data.get("event_id") or ""),
            source=str(data.get("source") or ""),
            source_id=str(data.get("source_id") or ""),
            event_type=str(data.get("event_type") or ""),
            dedupe_key=str(data.get("dedupe_key") or ""),
            text=str(data.get("text") or ""),
            bot_id=data.get("bot_id") or None,
            thread_id=data.get("thread_id") or None,
            actor_run_id=data.get("actor_run_id") or None,
            explicit_action=data.get("explicit_action") or None,
            evidence=dict(data.get("evidence") or {}),
            read_only=bool(data.get("read_only", True)),
            suppressed=bool(data.get("suppressed", False)),
            suppression_reason=str(data.get("suppression_reason") or ""),
            created_at=float(data.get("created_at") or time.time()),
        )


@dataclass
class PlannedEvent:
    """A filtered/validated event ready for service dispatch."""
    event: TriggerEvent
    route: str
    bot_id: str
    thread_id: str | None = None
    reason: str = ""
    matched_rules: tuple[str, ...] = ()


@dataclass
class CollectResult:
    """Summary of one TriggerBus.collect() pass."""
    collected: int = 0
    queued: int = 0
    suppressed: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    queue_full: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
