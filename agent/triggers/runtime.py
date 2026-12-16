"""Non-daemon TriggerRuntime for read-only trigger events (S3).

``run_once`` performs exactly one poll -> filter -> dispatch pass and returns
structured results/evidence. It never starts a background loop/daemon.
Events are dispatched through the existing S2 ``SupervisorService`` with
``Message.source == "trigger"``; Fast/Slow routing, dedupe, actor
self-stimulus suppression, Worker inbox and iteration-top injection are all
reused unchanged.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent.message import MESSAGE_SOURCE_TRIGGER
from agent.triggers.bus import TriggerBus
from agent.triggers.errors import TriggersDisabledError
from agent.triggers.filters import TriggerFilter
from agent.triggers.models import PlannedEvent, TriggerEvent
from agent.triggers.self_write import SelfWriteRegistry
from agent.triggers.sources import (
    build_sources,
    describe_triggers_config,
)
from agent.triggers.store import TriggerStateStore

if TYPE_CHECKING:
    from agent.config import TriggersConfig
    from agent.supervisor.service import SupervisorService

logger = logging.getLogger("asterwynd.triggers.runtime")


def coerce_timestamp(value: Any, clock=None) -> float:
    if value is None:
        return float((clock or time.time)())
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, bool):
        raise ValueError(f"invalid trigger timestamp: {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("invalid trigger timestamp: empty string")
        try:
            return float(stripped)
        except ValueError:
            pass
        iso = stripped[:-1] + "+00:00" if stripped.endswith("Z") else stripped
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError as exc:
            raise ValueError(f"invalid trigger timestamp: {value!r}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise ValueError(f"invalid trigger timestamp: {value!r}")


class TriggerRuntime:
    def __init__(
        self,
        service: "SupervisorService",
        config: "TriggersConfig | None" = None,
        *,
        clock=None,
    ) -> None:
        self.service = service
        service_config = getattr(service, "config", None)
        self.config = config or getattr(service_config, "triggers", None)
        if self.config is None:
            raise TriggersDisabledError(
                "triggers is disabled; set triggers.enabled: true in config"
            )
        if not bool(getattr(self.config, "enabled", False)):
            raise TriggersDisabledError(
                "triggers is disabled; set triggers.enabled: true in config"
            )
        supervisor_settings = getattr(service_config, "supervisor", None)
        if supervisor_settings is not None and not getattr(
            supervisor_settings, "enabled", False
        ):
            raise TriggersDisabledError(
                "supervisor is disabled; set supervisor.enabled: true in config"
            )
        self.workspace_root = Path(service.workspace_root).resolve()
        self._clock = clock or time.time
        self.store = TriggerStateStore(self.workspace_root)
        service_registry_getter = getattr(service, "self_write_registry", None)
        if callable(service_registry_getter):
            self.self_writes = service_registry_getter()
        else:
            self.self_writes = SelfWriteRegistry(self.workspace_root)
        self.filter = TriggerFilter(self.config)
        self.bus = TriggerBus(
            self.config,
            state_store=self.store,
            filter=self.filter,
            clock=self._clock,
        )
        self._observer_attached = False
        self._attach_write_observer()
        self.sources = build_sources(
            self.config,
            workspace_root=self.workspace_root,
            state_store=self.store,
            self_writes=self.self_writes,
        )
        self._sources_by_id = {source.source_id: source for source in self.sources}
        for source in self.sources:
            self.bus.register_source(source)

    # -- self-write observer --------------------------------------------

    def _attach_write_observer(self) -> None:
        policy = getattr(self.service, "workspace_policy", None)
        if policy is None or not hasattr(policy, "add_write_observer"):
            return
        observer = self.self_writes.observe
        observers = getattr(policy, "_write_observers", [])
        if observer in observers:
            return
        policy.add_write_observer(observer)
        self._observer_attached = True

    def detach(self) -> None:
        policy = getattr(self.service, "workspace_policy", None)
        if self._observer_attached and policy is not None and hasattr(
            policy, "remove_write_observer"
        ):
            policy.remove_write_observer(self.self_writes.observe)
            self._observer_attached = False

    # -- introspection ---------------------------------------------------

    def describe(self) -> dict:
        payload = describe_triggers_config(self.config)
        payload["registered_sources"] = [s.source_id for s in self.sources]
        return payload

    # -- dispatch --------------------------------------------------------

    def _finish_source_event(self, event: TriggerEvent, *, retry: bool) -> None:
        source = getattr(self, "_sources_by_id", {}).get(event.source_id)
        if source is None:
            return
        method = getattr(source, "release" if retry else "ack", None)
        if not callable(method):
            return
        try:
            method(event)
        except Exception:  # noqa: BLE001 - source state errors must not break dispatch
            logger.warning(
                "trigger source %s failed source_id=%s",
                "release" if retry else "ack",
                event.source_id,
                exc_info=True,
            )

    async def _dispatch_planned(
        self,
        planned: PlannedEvent,
        *,
        wait: bool = False,
        timeout_s: float | None = None,
    ) -> dict:
        event = planned.event
        service_dedupe_key = (
            f"{event.source}:{event.source_id}:{event.dedupe_key}"
            if event.dedupe_key
            else None
        )
        canonical_dedupe = (
            f"{MESSAGE_SOURCE_TRIGGER}:{service_dedupe_key}"
            if service_dedupe_key
            else None
        )
        try:
            result = await self.service.send_message(
                planned.bot_id,
                event.text,
                source=MESSAGE_SOURCE_TRIGGER,
                thread_id=planned.thread_id,
                dedupe_key=service_dedupe_key,
                actor_run_id=event.actor_run_id,
                wait=wait,
                timeout_s=timeout_s,
            )
        except KeyError as exc:
            result = {
                "status": "error",
                "error": "unknown_bot",
                "reason": str(exc),
            }
        except ValueError as exc:
            result = {
                "status": "error",
                "error": "invalid_event",
                "reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001 - one event must not kill run-once
            logger.warning("trigger dispatch failed", exc_info=True)
            result = {
                "status": "error",
                "error": type(exc).__name__,
                "reason": str(exc),
            }

        status = str(result.get("status") or "unknown")
        service_route = result.get("route")
        dispatched = result.get("dispatched")
        if not isinstance(dispatched, dict):
            dispatched = {}
        run_id = result.get("run_id") or dispatched.get("run_id")
        active_run_id = result.get("active_run_id") or dispatched.get("active_run_id")
        thread_id = result.get("thread_id") or dispatched.get("thread_id") or planned.thread_id
        queued = bool(
            result.get("queued")
            or status in {"queued", "inbox_queued"}
        )
        waited = result.get("waited")
        waited_status = (
            waited.get("status") if isinstance(waited, dict) else None
        )
        error = result.get("error")
        reason = result.get("reason")
        if status.lower() == "duplicate" or service_route == "dedupe":
            summary = "duplicate"
            evidence_route = "dedupe"
        elif status.lower() == "suppressed" or service_route == "suppression":
            summary = "suppressed"
            evidence_route = "suppression"
        elif status.lower() == "queue_full":
            summary = "queue_full"
            evidence_route = str(service_route or planned.route)
        elif queued:
            summary = "queued"
            evidence_route = str(service_route or planned.route)
        elif error or status.lower() in {
            "error",
            "router_error",
            "unknown_thread",
            "budget_exceeded",
        }:
            summary = "error"
            evidence_route = str(service_route or planned.route)
        else:
            summary = "routed"
            evidence_route = "slow" if service_route == "router" else str(
                service_route or planned.route
            )

        evidence_payload = self.bus.record_evidence(
            event,
            summary=summary,
            route=evidence_route,
            status=status,
            reason=reason if reason is not None else error,
            bot_id=planned.bot_id,
            thread_id=thread_id,
            run_id=run_id,
            canonical_dedupe_key=canonical_dedupe,
            extra={
                "route_decision": planned.route,
                "service_route": service_route,
                "matched_rules": list(planned.matched_rules),
                "queued": queued,
                "inbox_position": result.get("inbox_position"),
                "waited_status": waited_status,
            },
        )
        event_result = {
            "event_id": event.event_id,
            "source": event.source,
            "source_id": event.source_id,
            "event_type": event.event_type,
            "dedupe_key": event.dedupe_key,
            "canonical_dedupe_key": canonical_dedupe,
            "route_decision": planned.route,
            "route": str(service_route or planned.route),
            "matched_rules": list(planned.matched_rules),
            "bot_id": planned.bot_id,
            "thread_id": thread_id,
            "run_id": run_id,
            "active_run_id": active_run_id,
            "status": status,
            "error": error,
            "reason": reason,
            "queued": queued,
            "inbox_item_id": result.get("inbox_item_id"),
            "inbox_position": result.get("inbox_position"),
            "waited_status": waited_status,
            "evidence_seq": evidence_payload.get("seq"),
        }
        status_lower = status.lower()
        retry = status_lower in {
            "queue_full",
            "router_error",
            "budget_exceeded",
        } or (
            status_lower == "error"
            and error not in {"unknown_bot", "invalid_event"}
        )
        self._finish_source_event(event, retry=retry)
        return event_result

    async def dispatch_event(
        self,
        event: TriggerEvent,
        *,
        wait: bool = False,
        timeout_s: float | None = None,
    ) -> dict:
        planned, outcome, payload = self.bus.prepare_event(
            event, now=float(self._clock())
        )
        if outcome is not None:
            return payload or {"outcome": outcome}
        assert planned is not None
        return await self._dispatch_planned(
            planned, wait=wait, timeout_s=timeout_s
        )

    async def run_once(
        self,
        *,
        now: Any = None,
        source: str | None = None,
        wait: bool = False,
        timeout_s: float | None = None,
    ) -> dict:
        timestamp = coerce_timestamp(now, self._clock)
        known_ids = {s.source_id for s in self.sources}
        if source is not None and source not in known_ids:
            return {
                "status": "error",
                "error": "unknown_source",
                "source": source,
                "now": timestamp,
                "results": [],
                "suppressed": [],
                "rejected": [],
                "queue_full": [],
                "errors": [],
                "counts": {},
            }
        collect_result = self.bus.collect(
            now=timestamp, only_source_id=source
        )
        planned_items = self.bus.drain_pending(only_source_id=source)
        results: list[dict] = []
        for planned in planned_items:
            results.append(
                await self._dispatch_planned(
                    planned, wait=wait, timeout_s=timeout_s
                )
            )
        self_write_suppressed = sum(
            1
            for item in collect_result.suppressed
            if item.get("summary") == "self_write_suppressed"
        )
        actor_suppressed = sum(
            1 for item in results if item.get("status") == "suppressed"
        )
        worker_queue_full = sum(
            1 for item in results if item.get("status") == "queue_full"
        )
        error_statuses = {
            "error",
            "router_error",
            "unknown_thread",
            "budget_exceeded",
        }
        errors = len(collect_result.errors) + sum(
            1
            for item in results
            if item.get("status") in error_statuses or item.get("error")
        )
        counts = {
            "polled": collect_result.collected,
            "queued": collect_result.queued,
            "dispatched": len(results),
            "fast": sum(
                1 for item in results if item.get("route_decision") == "fast"
            ),
            "slow": sum(
                1 for item in results if item.get("route_decision") == "slow"
            ),
            "duplicate": sum(
                1 for item in results if item.get("status") == "duplicate"
            ),
            "suppressed": len(collect_result.suppressed) + actor_suppressed,
            "actor_suppressed": actor_suppressed,
            "self_write_suppressed": self_write_suppressed,
            "rejected": len(collect_result.rejected),
            "queue_full": len(collect_result.queue_full) + worker_queue_full,
            "bus_queue_full": len(collect_result.queue_full),
            "worker_queue_full": worker_queue_full,
            "errors": errors,
        }
        return {
            "status": "ok",
            "enabled": True,
            "now": timestamp,
            "source": source,
            "polled": collect_result.collected,
            "queued": collect_result.queued,
            "dispatched": len(results),
            "results": results,
            "suppressed": collect_result.suppressed,
            "rejected": collect_result.rejected,
            "queue_full": collect_result.queue_full,
            "errors": collect_result.errors,
            "counts": counts,
        }


__all__ = ["TriggerRuntime", "coerce_timestamp", "describe_triggers_config"]
