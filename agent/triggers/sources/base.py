"""Read-only trigger source base protocol (S3)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from agent.config import TriggerSourceConfig
from agent.triggers.errors import TriggerSourceNotImplementedError
from agent.triggers.models import TriggerEvent
from agent.triggers.self_write import SelfWriteRegistry
from agent.triggers.store import TriggerStateStore


class TriggerSource(ABC):
    """A read-only event source.

    Sources may only observe the world in ``poll(now)`` and return events;
    they never receive ``SupervisorService``, tools or approval handlers, so a
    source structurally cannot perform writes or approvals.
    """

    kind: str = ""
    read_only: bool = True
    implemented: bool = True

    def __init__(
        self,
        config: TriggerSourceConfig,
        *,
        workspace_root: Path | str,
        state_store: TriggerStateStore,
        self_writes: SelfWriteRegistry | None = None,
    ) -> None:
        self.config = config
        self.source_id = config.id
        self.bot_id = config.bot_id or None
        self.thread_id = config.thread_id or None
        self.workspace_root = Path(workspace_root).resolve()
        self.state_store = state_store
        self.self_writes = self_writes

    @abstractmethod
    def poll(self, now: float) -> list[TriggerEvent]:
        """Poll once at timestamp ``now`` and return zero or more events."""
        raise NotImplementedError

    def ack(self, event: TriggerEvent) -> None:
        """Mark ``event`` handled so a stateful source can commit it."""
        return None

    def release(self, event: TriggerEvent) -> None:
        """Release an unhandled event for retry on a later poll (default no-op)."""
        return None

    def render_text(self, context: dict, default_text: str) -> str:
        template = (self.config.prompt or "").strip()
        if not template:
            return default_text
        try:
            return template.format(**context)
        except (KeyError, IndexError, ValueError):
            return template

    def describe(self) -> dict:
        return {
            "id": self.source_id,
            "type": self.kind,
            "kind": self.kind,
            "enabled": bool(self.config.enabled),
            "implemented": bool(self.implemented),
            "read_only": bool(self.read_only),
            "bot_id": self.config.bot_id,
            "thread_id": self.config.thread_id,
            "schedule": self.config.schedule,
            "every_seconds": self.config.every_seconds,
            "paths": list(self.config.paths),
            "ignore_patterns": list(self.config.ignore_patterns),
        }


class ReservedTriggerSource(TriggerSource):
    """Reserved interface for future benchmark/ci/im sources (not implemented)."""

    implemented = False
    read_only = True

    def poll(self, now: float) -> list[TriggerEvent]:
        raise TriggerSourceNotImplementedError(
            f"trigger source {self.kind!r} is reserved and not implemented"
        )
