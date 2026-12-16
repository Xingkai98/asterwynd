"""Cron read-only trigger source (S3): schedule/every_seconds in UTC."""
from __future__ import annotations

from datetime import datetime, timezone

from agent.triggers.cron_expr import cron_matches, minute_bucket, parse_cron
from agent.triggers.models import TriggerEvent
from agent.triggers.sources.base import TriggerSource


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

    def poll(self, now: float) -> list[TriggerEvent]:
        timestamp = float(now)
        when = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        state = self.state_store.read_source_state(self.source_id)
        if self._schedule is not None:
            if not cron_matches(self._schedule, when):
                return []
            bucket = minute_bucket(when)
            context = {
                "source": "cron",
                "source_id": self.source_id,
                "event_type": "cron_due",
                "schedule": self.config.schedule,
                "scheduled_for": bucket,
                "now": timestamp,
                "bucket": bucket,
            }
            evidence = {
                "read_only_source": True,
                "source_id": self.source_id,
                "schedule": self.config.schedule,
                "scheduled_for": bucket,
                "now": timestamp,
            }
        else:
            interval = self._every_seconds
            bucket = str(int(timestamp // interval))
            context = {
                "source": "cron",
                "source_id": self.source_id,
                "event_type": "cron_due",
                "every_seconds": interval,
                "scheduled_for": bucket,
                "now": timestamp,
                "bucket": bucket,
            }
            evidence = {
                "read_only_source": True,
                "source_id": self.source_id,
                "every_seconds": interval,
                "scheduled_for": bucket,
                "now": timestamp,
            }
        if state.get("last_bucket") == bucket:
            return []
        self.state_store.save_source_state(self.source_id, {"last_bucket": bucket})
        default_text = (
            f"[trigger:cron/{self.source_id}] scheduled event "
            f"{context['scheduled_for']}"
        )
        text = self.render_text(context, default_text)
        return [
            TriggerEvent(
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
        ]
