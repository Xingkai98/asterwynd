"""In-process background owner: tasks, lease heartbeat, cancellation and idempotent finalize."""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

from agent.deliberation.runtime.errors import DeliberationError
from agent.state_store import PersistenceError, StateStoreFactory

DEFAULT_LEASE_TTL_S = 30.0
MIN_HEARTBEAT_INTERVAL_S = 0.2


def utc_now_iso(clock: Callable[[], float] | None = None) -> str:
    if clock is None:
        return datetime.now(timezone.utc).isoformat()
    return datetime.fromtimestamp(float(clock()), tz=timezone.utc).isoformat()


def iso_after(seconds: float, clock: Callable[[], float] | None = None) -> str:
    now = time.time() if clock is None else float(clock())
    return datetime.fromtimestamp(now + float(seconds), tz=timezone.utc).isoformat()


@dataclass
class ManagedTask:
    workflow_id: str
    task: asyncio.Task
    heartbeat_task: asyncio.Task | None = None
    lease: dict[str, Any] = field(default_factory=dict)
    error: BaseException | None = None
    result: Any = None
    done: asyncio.Event = field(default_factory=asyncio.Event)


class DeliberationSupervisor:
    """Owns background deliberation tasks, leases and idempotent finalization.

    A supervisor instance is scoped to one state store factory (typically one
    service/workspace).  Reads of another process's state are handled by
    ``views.read_deliberation_state`` using the persisted lease.
    """

    def __init__(
        self,
        store_factory: StateStoreFactory,
        *,
        lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
        heartbeat_interval_s: float | None = None,
        clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.store_factory = store_factory
        self.lease_ttl_s = max(float(lease_ttl_s), 1.0)
        if heartbeat_interval_s is None:
            heartbeat_interval_s = min(10.0, self.lease_ttl_s / 3.0)
        self.heartbeat_interval_s = max(
            float(heartbeat_interval_s), MIN_HEARTBEAT_INTERVAL_S
        )
        self.clock = clock or time.time
        self.monotonic = monotonic or time.monotonic
        self._managed: dict[str, ManagedTask] = {}
        self._leases: dict[str, dict[str, Any]] = {}
        self._heartbeats: dict[str, asyncio.Task] = {}
        self._finalized: dict[str, tuple[str, Any]] = {}
        self._controllers: dict[str, Any] = {}

    # -- lease ---------------------------------------------------------------

    def create_lease(
        self,
        workflow_id: str,
        *,
        owner_pid: int | None = None,
        started_at: str | None = None,
        batch_deadline_s: float,
        profile: Mapping[str, Any] | None = None,
        participant_count: int | None = None,
    ) -> dict[str, Any]:
        now_iso = started_at or utc_now_iso(self.clock)
        lease = {
            "schema_version": "deliberation.lease.v1",
            "workflow_id": workflow_id,
            "owner_pid": int(os.getpid() if owner_pid is None else owner_pid),
            "started_at": now_iso,
            "heartbeat_at": now_iso,
            "batch_deadline": iso_after(batch_deadline_s, self.clock),
            "lease_expires_at": iso_after(self.lease_ttl_s, self.clock),
            "status": "running",
            "profile": dict(profile or {}),
            "participant_count": participant_count,
        }
        self._leases[workflow_id] = lease
        self.write_lease(workflow_id)
        return dict(lease)

    def write_lease(self, workflow_id: str) -> None:
        lease = self._leases.get(workflow_id)
        if lease is None:
            return
        try:
            self.store_factory.write_required_json(workflow_id, "delib.lease", lease)
        except PersistenceError as exc:
            for managed in self._managed.values():
                if managed.workflow_id == workflow_id:
                    managed.lease["lease_write_error"] = str(exc)
            raise

    def heartbeat(self, workflow_id: str) -> None:
        lease = self._leases.get(workflow_id)
        if lease is None or lease.get("status") != "running":
            return
        now_iso = utc_now_iso(self.clock)
        lease["heartbeat_at"] = now_iso
        lease["lease_expires_at"] = iso_after(self.lease_ttl_s, self.clock)
        self.write_lease(workflow_id)

    def update_lease(self, workflow_id: str, **fields: Any) -> dict[str, Any] | None:
        lease = self._leases.get(workflow_id)
        if lease is None:
            return None
        lease.update(fields)
        if fields.get("status") in ("completed", "partial", "insufficient", "cancelled", "failed"):
            lease["finished_at"] = fields.get("finished_at") or utc_now_iso(self.clock)
            lease["lease_expires_at"] = fields.get("finished_at") or utc_now_iso(self.clock)
        try:
            self.write_lease(workflow_id)
        except PersistenceError:
            # Terminal lease update failure is surfaced by finalize/required writes;
            # keep the in-memory lease state for readers in this process.
            pass
        return dict(lease)

    # -- task management -----------------------------------------------------

    def register_controller(self, workflow_id: str, controller: Any) -> None:
        self._controllers[workflow_id] = controller

    def get_controller(self, workflow_id: str) -> Any:
        return self._controllers.get(workflow_id)

    def start_task(
        self,
        workflow_id: str,
        coro: Awaitable[Any],
        *,
        lease: Mapping[str, Any] | None = None,
    ) -> ManagedTask:
        if workflow_id in self._managed and not self._managed[workflow_id].task.done():
            raise DeliberationError(
                "already_running",
                f"deliberation {workflow_id!r} already has an active background task",
            )
        managed = ManagedTask(workflow_id=workflow_id, task=None)  # type: ignore[arg-type]
        if lease is not None:
            managed.lease = dict(lease)
        managed.lease = self._leases.setdefault(workflow_id, managed.lease)

        async def runner() -> Any:
            try:
                value = await coro
                managed.result = value
                return value
            except BaseException as exc:  # noqa: BLE001 - store for wait/get
                managed.error = exc
                raise
            finally:
                managed.done.set()
                hb = self._heartbeats.pop(workflow_id, None)
                if hb is not None and hb is not asyncio.current_task():
                    hb.cancel()

        task = asyncio.ensure_future(runner())
        # Consume exception so an un-awaited failed task does not warn; wait()
        # still re-raises the stored exception via awaiting the task/error.
        def _consume_done(done_task: asyncio.Task) -> None:
            if done_task.cancelled():
                return
            try:
                done_task.exception()
            except Exception:  # noqa: BLE001
                pass

        task.add_done_callback(_consume_done)
        managed.task = task
        self._managed[workflow_id] = managed
        self._heartbeats[workflow_id] = asyncio.ensure_future(
            self._heartbeat_loop(workflow_id)
        )
        return managed

    async def _heartbeat_loop(self, workflow_id: str) -> None:
        try:
            while True:
                lease = self._leases.get(workflow_id)
                if lease is None or lease.get("status") != "running":
                    return
                managed = self._managed.get(workflow_id)
                if managed is not None and managed.task.done():
                    return
                try:
                    self.heartbeat(workflow_id)
                except PersistenceError:
                    # Keep trying; finalize/required writes will surface errors.
                    pass
                except Exception:  # noqa: BLE001 - heartbeat must not crash loop
                    pass
                await asyncio.sleep(self.heartbeat_interval_s)
        except asyncio.CancelledError:
            return

    def get_managed(self, workflow_id: str) -> ManagedTask | None:
        return self._managed.get(workflow_id)

    def is_active(self, workflow_id: str) -> bool:
        managed = self._managed.get(workflow_id)
        return bool(managed is not None and not managed.task.done())

    def active_workflows(self) -> list[str]:
        return [
            wf
            for wf, managed in self._managed.items()
            if not managed.task.done()
        ]

    async def wait(self, workflow_id: str) -> Any:
        managed = self._managed.get(workflow_id)
        if managed is None:
            raise DeliberationError(
                "not_found", f"deliberation {workflow_id!r} is not managed here", exit_code=4
            )
        try:
            await managed.task
        except asyncio.CancelledError:
            raise
        if managed.error is not None:
            raise managed.error
        return managed.result

    async def finalize_once(
        self,
        workflow_id: str,
        key: str,
        func: Callable[[], Any],
    ) -> Any:
        """Run idempotent finalize keyed by (workflow_id, terminal digest)."""
        cached = self._finalized.get(workflow_id)
        if cached is not None and cached[0] == key:
            return cached[1]
        value = func()
        if hasattr(value, "__await__"):
            value = await value
        self._finalized[workflow_id] = (key, value)
        return value

    def record_finalized(self, workflow_id: str, key: str, result: Any) -> None:
        self._finalized[workflow_id] = (key, result)

    def get_finalized(self, workflow_id: str) -> tuple[str, Any] | None:
        return self._finalized.get(workflow_id)

    def release_workflow(self, workflow_id: str) -> None:
        """Drop in-memory supervisor bookkeeping for a settled workflow (I2).

        Persisted lease/final artifacts remain in the StateStoreFactory; this
        prevents long-lived services from retaining run controllers, leases and
        finalize caches for every completed deliberation.
        """
        hb = self._heartbeats.pop(workflow_id, None)
        if hb is not None and hb is not asyncio.current_task():
            hb.cancel()
        self._managed.pop(workflow_id, None)
        self._controllers.pop(workflow_id, None)
        self._leases.pop(workflow_id, None)
        self._finalized.pop(workflow_id, None)

    async def cancel_task(self, workflow_id: str) -> bool:
        managed = self._managed.get(workflow_id)
        if managed is None or managed.task.done():
            return False
        managed.task.cancel()
        try:
            await managed.task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        return True

    async def shutdown(self) -> None:
        for hb in list(self._heartbeats.values()):
            hb.cancel()
        self._heartbeats.clear()
        for managed in list(self._managed.values()):
            if not managed.task.done():
                managed.task.cancel()
        for managed in list(self._managed.values()):
            if not managed.task.done():
                try:
                    await managed.task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

    @property
    def local_pid(self) -> int:
        return os.getpid()


__all__ = [
    "DEFAULT_LEASE_TTL_S",
    "DeliberationSupervisor",
    "ManagedTask",
    "iso_after",
    "utc_now_iso",
]
