"""Trigger bus: read-only source registry, collect/filter, bounded queue, evidence."""
from __future__ import annotations

import json
import logging
import time
from collections import deque
from collections.abc import Callable

from agent.config import TriggersConfig
from agent.triggers.errors import (
    ReadOnlySourceError,
    TriggerSourceNotImplementedError,
)
from agent.triggers.filters import TriggerFilter
from agent.triggers.models import (
    IMPLEMENTED_SOURCE_KINDS,
    CollectResult,
    PlannedEvent,
    TriggerEvent,
)
from agent.triggers.store import TriggerStateStore

logger = logging.getLogger("asterwynd.triggers.bus")


def _bound_preview(text: str, limit: int = 240) -> str:
    text = str(text or "")
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _json_safe_reason(reason) -> object:
    if reason is None or isinstance(reason, str):
        return reason
    try:
        return json.loads(json.dumps(reason, ensure_ascii=False, default=str))
    except Exception:  # noqa: BLE001
        return str(reason)


class TriggerBus:
    def __init__(
        self,
        config: TriggersConfig,
        *,
        state_store: TriggerStateStore,
        filter: TriggerFilter | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self.state_store = state_store
        self.filter = filter or TriggerFilter(config)
        self._clock = clock or time.time
        self.max_pending_events = int(config.max_pending_events)
        self._sources: list = []
        self.pending: deque[PlannedEvent] = deque()

    # -- source registry -------------------------------------------------

    def register_source(self, source) -> None:
        if not bool(getattr(source, "read_only", False)):
            raise ReadOnlySourceError(
                f"trigger source {getattr(source, 'source_id', source)!r} is not read-only"
            )
        if getattr(source, "implemented", True) is not True:
            raise TriggerSourceNotImplementedError(
                f"trigger source kind {getattr(source, 'kind', '')!r} is not implemented"
            )
        kind = getattr(source, "kind", "")
        if kind not in IMPLEMENTED_SOURCE_KINDS:
            raise ReadOnlySourceError(
                f"trigger source kind {kind!r} is not an implemented read-only source"
            )
        source_id = getattr(source, "source_id", "")
        if not source_id:
            raise ValueError("trigger source must have a non-empty source_id")
        if any(existing.source_id == source_id for existing in self._sources):
            raise ValueError(f"duplicate trigger source id: {source_id!r}")
        self._sources.append(source)

    @property
    def sources(self) -> list:
        return list(self._sources)

    def pending_count(self) -> int:
        return len(self.pending)

    def drain_pending(self, *, only_source_id: str | None = None) -> list[PlannedEvent]:
        if only_source_id is None:
            items = list(self.pending)
            self.pending.clear()
            return items
        selected: list[PlannedEvent] = []
        remaining: deque[PlannedEvent] = deque()
        while self.pending:
            item = self.pending.popleft()
            if item.event.source_id == only_source_id:
                selected.append(item)
            else:
                remaining.append(item)
        self.pending = remaining
        return selected

    # -- evidence --------------------------------------------------------

    def record_evidence(
        self,
        event: TriggerEvent,
        *,
        summary: str,
        route: str,
        status: str,
        reason=None,
        bot_id: str | None = None,
        thread_id: str | None = None,
        run_id: str | None = None,
        canonical_dedupe_key: str | None = None,
        extra: dict | None = None,
    ) -> dict:
        record = {
            "schema": "trigger-evidence/v1",
            "source": event.source,
            "source_id": event.source_id,
            "event_id": event.event_id,
            "event_type": event.event_type,
            "dedupe_key": event.dedupe_key,
            "canonical_dedupe_key": canonical_dedupe_key,
            "summary": summary,
            "route": route,
            "status": status,
            "reason": _json_safe_reason(reason),
            "bot_id": bot_id or event.bot_id or "",
            "thread_id": thread_id or event.thread_id or "",
            "run_id": run_id or "",
            "actor_run_id": event.actor_run_id,
            "read_only_source": bool(event.read_only),
            "evidence": event.evidence or {},
            "text_preview": _bound_preview(event.text),
        }
        if extra:
            record.update(extra)
        try:
            written = self.state_store.append_evidence(record)
            return written
        except Exception:  # noqa: BLE001 - evidence failure must not crash dispatch
            logger.warning("trigger evidence 写入失败", exc_info=True)
            return record

    def _record_source_error(self, source, exc: Exception) -> dict:
        record = {
            "schema": "trigger-evidence/v1",
            "source": getattr(source, "kind", ""),
            "source_id": getattr(source, "source_id", ""),
            "event_id": "",
            "event_type": "source_poll_error",
            "dedupe_key": "",
            "canonical_dedupe_key": None,
            "summary": "error",
            "route": "bus",
            "status": "error",
            "reason": _json_safe_reason(f"{type(exc).__name__}: {exc}"),
            "bot_id": "",
            "thread_id": "",
            "run_id": "",
            "actor_run_id": None,
            "read_only_source": bool(getattr(source, "read_only", False)),
            "evidence": {},
            "text_preview": "",
        }
        try:
            return self.state_store.append_evidence(record)
        except Exception:  # noqa: BLE001
            logger.warning("trigger source error evidence 写入失败", exc_info=True)
            return record

    # -- prepare / collect ----------------------------------------------

    def prepare_event(
        self, event: TriggerEvent, *, now: float | None = None
    ) -> tuple[PlannedEvent | None, str | None, dict | None]:
        """Validate/filter one event.

        Returns ``(planned, outcome_kind, payload)`` where ``outcome_kind`` is
        ``None`` for a dispatchable event or ``suppressed``/``rejected`` with
        the evidence payload.
        """
        if not event.read_only:
            return self._reject(event, "readonly_source_violation")
        if event.source not in IMPLEMENTED_SOURCE_KINDS:
            return self._reject(event, "source_not_implemented")
        if not (event.source_id or "").strip():
            return self._reject(event, "missing_source_id")
        if event.explicit_action not in (None, "dispatch"):
            return self._reject(event, "readonly_source_action_forbidden")

        if event.suppressed:
            reason = event.suppression_reason or "source_suppressed"
            summary = (
                "self_write_suppressed" if reason == "self_write" else "suppressed"
            )
            payload = self.record_evidence(
                event,
                summary=summary,
                route="suppression",
                status="suppressed",
                reason=reason,
                bot_id=event.bot_id,
                thread_id=event.thread_id,
            )
            payload["outcome"] = "suppressed"
            return None, "suppressed", payload

        decision = self.filter.resolve(event)
        if decision.route == "reject":
            return self._reject(event, decision.reason or "filter_rejected")
        if decision.route not in ("fast", "slow"):
            return self._reject(event, "filter_rejected")
        planned = PlannedEvent(
            event=event,
            route=decision.route,
            bot_id=decision.bot_id or "",
            thread_id=decision.thread_id,
            reason=decision.reason,
            matched_rules=decision.matched_rules,
        )
        return planned, None, None

    def _reject(
        self, event: TriggerEvent, reason: str
    ) -> tuple[None, str, dict]:
        payload = self.record_evidence(
            event,
            summary="rejected",
            route="filter",
            status="rejected",
            reason=reason,
            bot_id=event.bot_id,
            thread_id=event.thread_id,
        )
        payload["outcome"] = "rejected"
        return None, "rejected", payload

    @staticmethod
    def _source_ack(source, event: TriggerEvent) -> None:
        ack = getattr(source, "ack", None)
        if callable(ack):
            try:
                ack(event)
            except Exception:  # noqa: BLE001 - source commit must not break collect
                logger.warning("trigger source ack failed", exc_info=True)

    @staticmethod
    def _source_release(source, event: TriggerEvent) -> None:
        release = getattr(source, "release", None)
        if callable(release):
            try:
                release(event)
            except Exception:  # noqa: BLE001
                logger.warning("trigger source release failed", exc_info=True)

    def record_queue_full(self, planned: PlannedEvent, *, reason: str) -> dict:
        payload = self.record_evidence(
            planned.event,
            summary="queue_full",
            route="bus",
            status="queue_full",
            reason=reason,
            bot_id=planned.bot_id,
            thread_id=planned.thread_id,
            extra={
                "route_decision": planned.route,
                "matched_rules": list(planned.matched_rules),
            },
        )
        payload["outcome"] = "queue_full"
        return payload

    def collect(
        self, *, now: float | None = None, only_source_id: str | None = None
    ) -> CollectResult:
        timestamp = self._clock() if now is None else float(now)
        result = CollectResult()
        for source in list(self._sources):
            if only_source_id is not None and source.source_id != only_source_id:
                continue
            if not bool(getattr(source, "read_only", False)):
                error_payload = self._record_source_error(
                    source, ReadOnlySourceError("non-read-only source in bus")
                )
                result.errors.append(error_payload)
                continue
            try:
                polled = source.poll(timestamp)
            except Exception as exc:  # noqa: BLE001 - isolate one broken source
                logger.warning(
                    "trigger source poll failed source_id=%s",
                    source.source_id,
                    exc_info=True,
                )
                result.errors.append(self._record_source_error(source, exc))
                continue
            for event in polled or ():
                if not isinstance(event, TriggerEvent):
                    result.errors.append(
                        self._record_source_error(
                            source, TypeError("source.poll returned a non-TriggerEvent")
                        )
                    )
                    continue
                if not event.source:
                    event.source = source.kind
                if not event.source_id:
                    event.source_id = source.source_id
                if not event.bot_id:
                    event.bot_id = source.bot_id
                if not event.thread_id:
                    event.thread_id = source.thread_id
                result.collected += 1
                planned, outcome, payload = self.prepare_event(event, now=timestamp)
                if outcome == "suppressed":
                    result.suppressed.append(payload or {})
                    self._source_ack(source, event)
                elif outcome == "rejected":
                    result.rejected.append(payload or {})
                    self._source_ack(source, event)
                elif planned is not None:
                    if len(self.pending) >= self.max_pending_events:
                        result.queue_full.append(
                            self.record_queue_full(
                                planned, reason="trigger queue is full"
                            )
                        )
                        # Not queued: release the source event for retry.
                        self._source_release(source, event)
                    else:
                        self.pending.append(planned)
                        result.queued += 1
        return result
