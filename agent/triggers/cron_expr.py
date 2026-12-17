"""Minimal standard-library 5-field cron expression parser (UTC, S3).

Supported syntax per field: ``*``, ``*/n``, ``a``, ``a-b``, ``a-b/n`` and
comma-separated lists. Day-of-week uses 0/7 = Sunday. No external dependency.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class CronSchedule:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_wild: bool
    dow_wild: bool
    expression: str


def _parse_int(value: str, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {name} value {value!r}") from exc


def _parse_field(
    raw: str,
    *,
    minimum: int,
    maximum: int,
    name: str,
) -> frozenset[int]:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"empty cron {name} field")
    values: set[int] = set()
    for chunk in raw.split(","):
        part = chunk.strip()
        if not part:
            raise ValueError(f"empty item in cron {name} field")
        step = 1
        base = part
        if "/" in part:
            base, step_raw = part.split("/", 1)
            step = _parse_int(step_raw, f"cron {name} step")
            if step <= 0:
                raise ValueError(f"cron {name} step must be positive")
        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            start_raw, end_raw = base.split("-", 1)
            start = _parse_int(start_raw, f"cron {name} range start")
            end = _parse_int(end_raw, f"cron {name} range end")
        else:
            start = _parse_int(base, f"cron {name} value")
            end = maximum if "/" in part else start
        if start < minimum or end > maximum or start > end:
            raise ValueError(
                f"cron {name} out of range [{minimum}, {maximum}]: {part!r}"
            )
        values.update(range(start, end + 1, step))
    if not values:
        raise ValueError(f"cron {name} produced no values")
    return frozenset(values)


def parse_cron(expression: str) -> CronSchedule:
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("cron expression must be a non-empty string")
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("cron expression requires exactly 5 fields")
    minute_raw, hour_raw, dom_raw, month_raw, dow_raw = fields
    minutes = _parse_field(minute_raw, minimum=0, maximum=59, name="minute")
    hours = _parse_field(hour_raw, minimum=0, maximum=23, name="hour")
    days = _parse_field(dom_raw, minimum=1, maximum=31, name="day-of-month")
    months = _parse_field(month_raw, minimum=1, maximum=12, name="month")
    weekdays_raw = _parse_field(dow_raw, minimum=0, maximum=7, name="day-of-week")
    weekdays = frozenset(0 if day == 7 else day for day in weekdays_raw)
    return CronSchedule(
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        dom_wild=(dom_raw.strip() == "*"),
        dow_wild=(dow_raw.strip() == "*"),
        expression=expression.strip(),
    )


def cron_matches(schedule: CronSchedule, when: datetime) -> bool:
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    else:
        when = when.astimezone(timezone.utc)
    if when.minute not in schedule.minutes:
        return False
    if when.hour not in schedule.hours:
        return False
    if when.month not in schedule.months:
        return False
    dom_match = when.day in schedule.days
    # Cron: Sunday=0, Monday=1, ..., Saturday=6; Python weekday: Mon=0..Sun=6.
    cron_dow = (when.weekday() + 1) % 7
    dow_match = cron_dow in schedule.weekdays
    if schedule.dom_wild and schedule.dow_wild:
        return True
    if schedule.dom_wild:
        return dow_match
    if schedule.dow_wild:
        return dom_match
    return dom_match or dow_match


def minute_bucket(when: datetime) -> str:
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    else:
        when = when.astimezone(timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%MZ")
