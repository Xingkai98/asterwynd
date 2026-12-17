"""Cron read-only trigger source (S3): schedule/every_seconds in UTC.

Schedule matches are evaluated in UTC buckets. Missed buckets since the last
poll are caught up (bounded), and due buckets stay pending until the caller
acknowledges a successful (or terminal non-retryable) handling via ``ack``;
dispatch failures ``release`` the bucket so the next poll retries instead of
losing the event.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agent.triggers.cron_expr import cron_matches, minute_bucket, parse_cron
from agent.triggers.models import TriggerEvent
from agent.triggers.sources.base import TriggerSource

#: Upper bound on one catch-up scan/poll burst to keep pathological clock gaps safe.
MAX_CRON_CATCHUP_BUCKETS = 512


class CronTriggerSource(TriggerSource):
    kind = "cron"
    read_only = True
    implemented = True

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if bool(self.config.schedule) == bool(self.config.every_seconds):
            raise ValueError(
                "cron source requires exactly one of schedule or every_seconds"
            )
        self._schedule = (
            parse_cron(self.config.schedule) if self.config.schedule else None
        )
        self._every_seconds = int(self.config.every_seconds or 0)
        if self._every_seconds < 0:
            raise ValueError("cron source every_seconds must be positive")
        self._offered: set[str] = set()

    # -- state helpers ---------------------------------------------------

    @staticmethod
    def _state_pending(state: dict) -> list[str]:
        pending = state.get("pending")
        if not isinstance(pending, list):
            return []
        return [str(item) for item in pending if isinstance(item, (str, int)) and str(item)]

    @staticmethod
    def _last_evaluated_raw(state: dict) -> str | None:
        last = state.get("last_evaluated")
        if isinstance(last, str) and last:
            return last
        legacy = state.get("last_bucket")
        if isinstance(legacy, str) and legacy:
            return legacy
        return None

    @staticmethod
    def _merge_pending(existing: list[str], new_due: list[str]) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()
        for bucket in [*existing, *new_due]:
            key = str(bucket)
            if key and key not in seen:
                seen.add(key)
                merged.append(key)
        return merged

    def _schedule_last_dt(self, state: dict) -> datetime | None:
        raw = self._last_evaluated_raw(state)
        if not raw:
            return None
        try:
            return datetime.strptime(raw, "%Y-%m-%dT%H:%MZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            return None

    def _schedule_due(self, state: dict, when: datetime) -> list[str]:
        assert self._schedule is not None
        current_bucket = minute_bucket(when)
        current_dt = when.replace(second=0, microsecond=0)
        last_dt = self._schedule_last_dt(state)
        if last_dt is None:
            # First poll: only emit the current minute when it matches.
            return [current_bucket] if cron_matches(self._schedule, when) else []
        if current_dt <= last_dt:
            return []
        cursor = last_dt + timedelta(minutes=1)
        earliest = current_dt - timedelta(days=30) + timedelta(minutes=1)
        if cursor < earliest:
            cursor = earliest
        due: list[str] = []
        while cursor <= current_dt:
            if cron_matches(self._schedule, cursor):
                due.append(minute_bucket(cursor))
            cursor += timedelta(minutes=1)
        if len(due) > MAX_CRON_CATCHUP_BUCKETS:
            due = due[-MAX_CRON_CATCHUP_BUCKETS:]
        return due

    def _every_due(self, state: dict, timestamp: float) -> tuple[str, list[str]]:
        current_int = int(timestamp // self._every_seconds)
        current_bucket = str(current_int)
        last_raw = self._last_evaluated_raw(state)
        if last_raw is None:
            # First poll: emit the current interval bucket.
            return current_bucket, [current_bucket]
        try:
            last_int = int(last_raw)
        except ValueError:
            return current_bucket, [current_bucket]
        if current_int <= last_int:
            return current_bucket, []
        start = max(last_int + 1, current_int - MAX_CRON_CATCHUP_BUCKETS + 1)
        return current_bucket, [str(i) for i in range(start, current_int + 1)]

    # -- event construction ---------------------------------------------

    def _build_event(
        self,
        bucket: str,
        *,
        timestamp: float,
        current_bucket: str,
        mode: str,
    ) -> TriggerEvent:
        context = {
            "source": "cron",
            "source_id": self.source_id,
            "event_type": "cron_due",
            "scheduled_for": bucket,
            "now": timestamp,
            "bucket": bucket,
        }
        evidence = {
            "read_only_source": True,
            "source_id": self.source_id,
            "scheduled_for": bucket,
            "now": timestamp,
            "caught_up": bucket != current_bucket,
        }
        if mode == "schedule":
            context["schedule"] = self.config.schedule
            evidence["schedule"] = self.config.schedule
        else:
            context["every_seconds"] = self._every_seconds
            evidence["every_seconds"] = self._every_seconds
        default_text = (
            f"[trigger:cron/{self.source_id}] scheduled event {bucket}"
        )
        text = self.render_text(context, default_text)
        return TriggerEvent(
            source="cron",
            source_id=self.source_id,
            event_type="cron_due",
            dedupe_key=bucket,
            text=text,
            bot_id=self.bot_id,
            thread_id=self.thread_id,
            evidence=evidence,
            created_at=timestamp,
        )

    # -- TriggerSource API ----------------------------------------------

    def poll(self, now: float) -> list[TriggerEvent]:
        timestamp = float(now)
        when = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        state = self.state_store.read_source_state(self.source_id)
        mode = "schedule" if self._schedule is not None else "every"
        if self._schedule is not None:
            current_bucket = minute_bucket(when)
            new_due = self._schedule_due(state, when)
        else:
            current_bucket, new_due = self._every_due(state, timestamp)
        pending = self._merge_pending(self._state_pending(state), new_due)
        new_state = {
            "version": 2,
            "mode": mode,
            "last_evaluated": current_bucket,
            "pending": pending,
        }
        if new_state != state:
            self.state_store.save_source_state(self.source_id, new_state)
        events: list[TriggerEvent] = []
        for bucket in pending:
            if bucket in self._offered:
                continue
            self._offered.add(bucket)
            events.append(
                self._build_event(
                    bucket,
                    timestamp=timestamp,
                    current_bucket=current_bucket,
                    mode=mode,
                )
            )
        return events

    def _event_bucket(self, event: TriggerEvent) -> str:
        if event.dedupe_key:
            return str(event.dedupe_key)
        return str((event.evidence or {}).get("scheduled_for") or "")

    def ack(self, event: TriggerEvent) -> None:
        bucket = self._event_bucket(event)
        if not bucket:
            return
        self._offered.discard(bucket)
        state = self.state_store.read_source_state(self.source_id)
        pending = [b for b in self._state_pending(state) if b != bucket]
        mode = state.get("mode") or (
            "schedule" if self._schedule is not None else "every"
        )
        last_evaluated = self._last_evaluated_raw(state) or bucket
        self.state_store.save_source_state(
            self.source_id,
            {
                "version": 2,
                "mode": mode,
                "last_evaluated": last_evaluated,
                "pending": pending,
            },
        )

    def release(self, event: TriggerEvent) -> None:
        bucket = self._event_bucket(event)
        if bucket:
            self._offered.discard(bucket)
