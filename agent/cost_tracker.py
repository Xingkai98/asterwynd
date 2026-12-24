from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import lru_cache
from itertools import count
from pathlib import Path
from typing import Callable

from agent.file_lock import exclusive_file_lock, last_jsonl_seq

_logger = logging.getLogger("asterwynd.cost_tracker")

# USD per 1M tokens as (fresh input, cache read, cache write, output).
# Cache read = 0.1x fresh input, cache write = 1.25x fresh input (5-minute TTL),
# matching Anthropic prompt-caching economics. deepseek-v4-flash is a
# self-hosted near-zero-cost tier (all zeros -> reported as $0.00, not billed).
PRICING_TABLE_VERSION = "2026-12-24"

MODEL_PRICES: dict[str, tuple[float, float, float, float]] = {
    "gpt-4o": (2.50, 0.25, 3.125, 10.00),
    "gpt-4o-mini": (0.15, 0.015, 0.1875, 0.60),
    "gpt-5": (3.75, 0.375, 4.6875, 15.00),
    "claude-sonnet-4": (3.00, 0.30, 3.75, 15.00),
    "claude-sonnet-4-6": (3.00, 0.30, 3.75, 15.00),
    "claude-sonnet-5": (3.00, 0.30, 3.75, 15.00),
    "claude-opus-4": (15.00, 1.50, 18.75, 75.00),
    "claude-opus-4-6": (5.00, 0.50, 6.25, 25.00),
    "claude-opus-4-7": (5.00, 0.50, 6.25, 25.00),
    "claude-opus-4-8": (5.00, 0.50, 6.25, 25.00),
    "claude-opus-5": (5.00, 0.50, 6.25, 25.00),
    "claude-fable-5": (10.00, 1.00, 12.50, 50.00),
    "claude-haiku-3.5": (0.80, 0.08, 1.00, 4.00),
    "claude-haiku-4-5": (1.00, 0.10, 1.25, 5.00),
    "deepseek-chat": (0.27, 0.027, 0.3375, 1.10),
    "deepseek-reasoner": (0.55, 0.055, 0.6875, 2.19),
    # Approximate public DeepSeek V4 API list prices aligned to the chat/reasoner
    # tiers; used for cost accounting until invoices confirm exact rates.
    "deepseek-flash": (0.27, 0.027, 0.3375, 1.10),
    "deepseek-v4-pro": (0.55, 0.055, 0.6875, 2.19),
    "deepseek-v4-flash": (0.0, 0.0, 0.0, 0.0),
}

# Fallback estimate for unknown models: average fresh-input / output price
# across the known table, so an unknown model is never silently priced at zero.
_AVG_INPUT_PRICE = sum(p[0] for p in MODEL_PRICES.values()) / len(MODEL_PRICES)
_AVG_OUTPUT_PRICE = sum(p[3] for p in MODEL_PRICES.values()) / len(MODEL_PRICES)


@dataclass
class CostEstimate:
    """A computed cost with a flag for whether the model was in the table."""

    cost: float
    known: bool


def _lookup_prices(model: str) -> tuple[float, float, float, float] | None:
    # Sort by prefix length descending to avoid short-prefix collisions
    # (e.g. "gpt-4o" matching "gpt-4o-mini" before the longer prefix).
    for prefix in sorted(MODEL_PRICES, key=len, reverse=True):
        if model.startswith(prefix):
            return MODEL_PRICES[prefix]
    return None


def compute_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    prices = _lookup_prices(model)
    if prices is None:
        return None
    in_price, _cache_read, _cache_write, out_price = prices
    return (input_tokens / 1_000_000) * in_price + (output_tokens / 1_000_000) * out_price


def compute_cost_cached(
    model: str,
    input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
) -> CostEstimate:
    """Cache-aware four-tier cost for ``model``.

    Returns a :class:`CostEstimate`; ``known`` is False when the model is not in
    the price table, in which case the cost is estimated from the table average
    (never silently zero). Self-hosted models priced at zero still count as
    known (reported as $0.00 with a self-hosted note upstream).
    """
    prices = _lookup_prices(model)
    if prices is None:
        _logger.warning(
            "Unknown model %r not in pricing table — estimating cost from table average",
            model,
        )
        cost = (
            (input_tokens / 1_000_000) * _AVG_INPUT_PRICE
            + (cache_read_tokens / 1_000_000) * _AVG_INPUT_PRICE * 0.1
            + (cache_write_tokens / 1_000_000) * _AVG_INPUT_PRICE * 1.25
            + (output_tokens / 1_000_000) * _AVG_OUTPUT_PRICE
        )
        return CostEstimate(cost=cost, known=False)
    in_price, cache_read_price, cache_write_price, out_price = prices
    cost = (
        (input_tokens / 1_000_000) * in_price
        + (cache_read_tokens / 1_000_000) * cache_read_price
        + (cache_write_tokens / 1_000_000) * cache_write_price
        + (output_tokens / 1_000_000) * out_price
    )
    return CostEstimate(cost=cost, known=True)


def cache_hit_rate(cache_read_tokens: int, fresh_input_tokens: int) -> float:
    """Share of prompt tokens served from cache.

    Cache-write tokens are a one-time write cost, not a hit, so they are
    excluded from the ratio. Returns 0.0 when there is no input to hit on.
    """
    denominator = cache_read_tokens + fresh_input_tokens
    if denominator <= 0:
        return 0.0
    return cache_read_tokens / denominator


def format_cost(cost: float | None) -> str:
    if cost is None:
        return "unknown"
    if cost < 0.01:
        return f"${cost:.6f}"
    return f"${cost:.4f}"


def default_ledger_path() -> str:
    """Default persistent ledger path shared by CLI and Web entrypoints."""
    return str(Path.home() / ".asterwynd" / "ledger.jsonl")


def estimate_call_reserve_usd(
    model: str,
    prompt_tokens: int,
    *,
    reserve_usd_per_call: float = 0.0,
    output_tokens: int = 0,
) -> float:
    """Estimated USD to reserve before a call (prompt cost + configured reserve)."""
    estimate = compute_cost_cached(
        model or "unknown",
        max(int(prompt_tokens), 0),
        0,
        0,
        max(int(output_tokens), 0),
    )
    return max(estimate.cost, 0.0) + max(float(reserve_usd_per_call or 0.0), 0.0)


#: 全局 USD 日预算拒绝的结构化 reason（web error / envelope 共用）。
DAILY_BUDGET_REASON = "daily_usd_budget_exceeded"


class DailyBudgetExceeded(RuntimeError):
    """全局 USD 日预算不足或已超限（change ``supervisor-s1-cost-gates``）。

    异常属性保留 day / used / reserved / requested / limit，调用方可给用户返回
    明确原因；``str(exc)`` 同时是人类可读句子（含日期、四项金额与可选 scope）。
    """

    code = DAILY_BUDGET_REASON

    def __init__(
        self,
        *,
        day: str,
        used_usd: float,
        reserved_usd: float,
        requested_usd: float,
        limit_usd: float,
        label: str | None = None,
    ) -> None:
        self.day = day
        self.used_usd = float(used_usd)
        self.reserved_usd = float(reserved_usd)
        self.requested_usd = float(requested_usd)
        self.limit_usd = float(limit_usd)
        self.label = label
        scope = f" ({label})" if label else ""
        if self.requested_usd <= 1e-12:
            detail = (
                f"used ${self.used_usd:.6f} + reserved ${self.reserved_usd:.6f} "
                f">= limit ${self.limit_usd:.6f}"
            )
        else:
            detail = (
                f"used ${self.used_usd:.6f} + reserved ${self.reserved_usd:.6f} "
                f"+ requested ${self.requested_usd:.6f} > limit ${self.limit_usd:.6f}"
            )
        super().__init__(
            f"daily USD budget exceeded for {day} UTC{scope}: {detail}"
        )

    def to_dict(self) -> dict:
        return {
            "reason": self.code,
            "dimension": "daily_usd",
            "day": self.day,
            "used_usd": round(self.used_usd, 9),
            "reserved_usd": round(self.reserved_usd, 9),
            "requested_usd": round(self.requested_usd, 9),
            "limit_usd": self.limit_usd,
            "label": self.label,
            "message": str(self),
        }


@dataclass(frozen=True)
class BudgetReservation:
    """一次分派前的日预算预扣凭证（``release_daily_reservation`` 释放）。"""

    reservation_id: str
    amount_usd: float
    day: str
    label: str | None = None
    enforced: bool = True


#: 四维分桶值的 round 位数（Q16：与 envelope ``total_cost`` 的 9 位对齐）。
BUCKET_ROUND = 9

#: 图距分桶的上界桶名（与 ``budget_for_distance`` 的 3+=root 同口径）。
_DEPTH_OVERFLOW_KEY = "3+"




@lru_cache(maxsize=8)
def _load_ledger_snapshot(
    path_str: str, mtime_ns: int, size: int
) -> tuple[tuple[dict, ...], float, frozenset[int], int]:
    """Parse a full ledger file once per (path, mtime, size) snapshot.

    Web/CLI tests and long-lived processes may construct many ``CostLedger``
    instances over the same large home ledger; caching the immutable snapshot
    keeps startup loading (even with ``daily_usd_limit == 0``) fast while each
    instance still gets its own entry list / pending cursor.  ``mtime_ns`` and
    ``size`` in the key invalidate the cache on any append/rewrite.
    """
    p = Path(path_str)
    lock = p.with_name(p.name + ".lock")
    with exclusive_file_lock(lock):
        try:
            data = p.read_bytes()
        except OSError:
            data = b""
    entries: list[dict] = []
    total = 0.0
    known: set[int] = set()
    for raw_line in data.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            entry = json.loads(raw_line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict):
            continue
        seq = entry.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            if seq in known:
                continue
            known.add(seq)
        entries.append(entry)
        cost = entry.get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            total += cost
    return tuple(entries), total, frozenset(known), len(data)


def _depth_key(depth: Any) -> str:
    """图距 -> ``by_depth`` 桶名（0/1/2/3+）。非整数一律折进 leaf 桶。"""
    if isinstance(depth, bool) or not isinstance(depth, int):
        return "0"
    if depth <= 0:
        return "0"
    if depth >= 3:
        return _DEPTH_OVERFLOW_KEY
    return str(depth)


class CostLedger:
    """Cost attribution ledger — records per-call cost across session/phase/tool.

    Each ``record`` computes the call cost via ``compute_cost`` and accumulates
    into a three-dimensional bill (by session, by phase, by tool). ``flush``
    appends records to a JSONL file for cross-session historical stats; ``load``
    restores a previously flushed ledger.

    The ledger is the *financial* record, decoupled from the trace (which is
    the *process* record). Persistence is explicit: callers choose when to
    flush (e.g. at run end).

    ``record`` 另接受四个**可选**归因键（``workflow_id`` / ``node_id`` /
    ``depth`` / ``edge``）与 cache 两档；带键的记录进 ``bill()`` 的四维分桶，
    不带的记录对三维账单**逐字节无影响**（change ``workflow-budget-attribution``，
    D3/Q12/Q16）。
    """

    def __init__(
        self,
        *,
        daily_usd_limit: float = 0.0,
        reserve_usd_per_call: float = 0.0,
        now_fn: Callable[[], float] | None = None,
        ledger_path: str | Path | None = None,
    ) -> None:
        limit = float(daily_usd_limit or 0.0)
        reserve = float(reserve_usd_per_call or 0.0)
        if not math.isfinite(limit) or limit < 0:
            raise ValueError("daily_usd_limit must be a finite non-negative number (0 = unlimited)")
        if not math.isfinite(reserve) or reserve < 0:
            raise ValueError("reserve_usd_per_call must be a finite non-negative number")
        self._entries: list[dict] = []
        self._pending_entries: list[dict] = []
        self._total_cost: float = 0.0
        self._flushed_count: int = 0
        #: 全局 USD 日预算上限；0 = 不限（默认，恢复既有行为）。
        self.daily_usd_limit = limit
        #: 每次 LLM 调用预扣时在 prompt 估算之外追加的固定 USD 预留额（0 = 不加）。
        self.reserve_usd_per_call = reserve
        self._now_fn = now_fn or time.time
        self._reservations: dict[str, BudgetReservation] = {}
        self._reservation_seq = count(1)
        #: 持久化 JSONL 路径（CLI/Web 入口传默认 ~/.asterwynd/ledger.jsonl）；
        #: 配置该路径时 record 自动落盘、日预算操作前增量读取跨进程追加的条目。
        self.ledger_path = (
            str(Path(ledger_path).expanduser()) if ledger_path is not None else None
        )
        self._disk_offset = 0
        self._known_seqs: set[int] = set()
        # 启动即加载持久化历史（无论日预算是否启用：limit=0 时 bill()/total()
        # 也必须看到既有 ledger 记录，便于跨进程历史统计/审计）。
        if self.ledger_path is not None:
            self._refresh_from_disk()

    def record(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        *,
        session_id: str,
        phase: str,
        tool_name: str | None = None,
        workflow_id: str | None = None,
        node_id: str | None = None,
        depth: int | None = None,
        edge: str | None = None,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        ts: str | None = None,
        run_id: str | None = None,
        participant_id: str | None = None,
        usage_missing: bool = False,
    ) -> None:
        cost = compute_cost(model, input_tokens, output_tokens)
        # 四维归因的 cost 走 cache-aware 四档定价（Q12：否则 by_node/by_edge 与
        # workflow 账本对不上）。legacy 三维账单仍用上面的二档 ``cost``——既有断言
        # 与已 flush 的历史记录都锁定「未知模型记 0 成本」的语义，不能一起改。
        estimate = compute_cost_cached(
            model, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens
        )
        entry = {
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost": cost,
            "cost_cached": estimate.cost,
            "cost_known": estimate.known,
            "cache_read_tokens": cache_read_tokens,
            "cache_write_tokens": cache_write_tokens,
            "session_id": session_id,
            "phase": phase,
            "tool_name": tool_name,
            "workflow_id": workflow_id,
            "node_id": node_id,
            "depth": depth,
            "edge": edge,
            "run_id": run_id,
            "participant_id": participant_id,
            "usage_missing": bool(usage_missing),
            "estimated": (not estimate.known) or bool(usage_missing),
            "ts": ts if ts is not None else self._now_datetime().isoformat(),
        }
        self._entries.append(entry)
        self._pending_entries.append(entry)
        if cost is not None:
            self._total_cost += cost
        if self.ledger_path is not None:
            try:
                self.flush(self.ledger_path)
            except Exception:  # noqa: BLE001 - 落盘失败不得拖垮 LLM 循环
                _logger.warning("Failed to persist ledger entry", exc_info=True)

    def total(self) -> float:
        self._refresh_from_disk()
        return self._total_cost

    # -- 时间戳 / 日 rollup / 预扣（change supervisor-s1-cost-gates） ----------

    def _now_datetime(self) -> datetime:
        return datetime.fromtimestamp(float(self._now_fn()), tz=timezone.utc)

    @staticmethod
    def _day_from_datetime(value: datetime) -> str:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).date().isoformat()

    def _normalize_day(self, day: date | datetime | str | None = None) -> str:
        if day is None:
            return self._day_from_datetime(self._now_datetime())
        if isinstance(day, datetime):
            return self._day_from_datetime(day)
        if isinstance(day, date):
            return day.isoformat()
        text = str(day).strip()
        if not text:
            return self._day_from_datetime(self._now_datetime())
        if len(text) == 10:
            return date.fromisoformat(text).isoformat()
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return self._day_from_datetime(parsed)

    @staticmethod
    def _entry_day(entry: dict) -> str | None:
        raw = entry.get("ts")
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).date().isoformat()

    @staticmethod
    def _entry_cached_cost(entry: dict) -> tuple[float, bool]:
        raw = entry.get("cost_cached")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw), bool(entry.get("cost_known", True))
        estimate = compute_cost_cached(
            str(entry.get("model") or "unknown"),
            int(entry.get("input_tokens") or 0),
            int(entry.get("cache_read_tokens") or 0),
            int(entry.get("cache_write_tokens") or 0),
            int(entry.get("output_tokens") or 0),
        )
        return estimate.cost, estimate.known

    def _refresh_from_disk(self) -> None:
        """Incrementally ingest entries appended by other processes since last read.

        Reads only the bytes after ``_disk_offset`` under the ledger's exclusive
        lock, so cross-process / cross-invocation daily rollup sees every flushed
        entry without re-reading the whole history.  Entries already known by
        ``seq`` (e.g. our own auto-flushed entries) are skipped to avoid double
        counting.
        """
        path = self.ledger_path
        if not path:
            return
        p = Path(path)
        if not p.exists():
            return
        # Fresh full load (constructor / empty ledger): reuse the shared
        # snapshot cache so repeated instances don't reparse a multi-MB file.
        if self._disk_offset == 0 and not self._entries and not self._pending_entries:
            try:
                st = p.stat()
                resolved = str(p.resolve())
            except OSError:
                return
            entries, total, known, offset = _load_ledger_snapshot(
                resolved, st.st_mtime_ns, st.st_size
            )
            self._entries.extend(entries)
            self._total_cost += total
            self._known_seqs.update(known)
            self._disk_offset = offset
            self._flushed_count = len(self._entries)
            return
        lock = p.with_name(p.name + ".lock")
        with exclusive_file_lock(lock):
            if not p.exists():
                return
            size = p.stat().st_size
            if size < self._disk_offset:
                self._disk_offset = 0
            if size <= self._disk_offset:
                return
            with p.open("rb") as handle:
                handle.seek(self._disk_offset)
                data = handle.read()
                self._disk_offset = handle.tell()
            for raw_line in data.splitlines():
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    entry = json.loads(raw_line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(entry, dict):
                    continue
                seq = entry.get("seq")
                if isinstance(seq, int) and not isinstance(seq, bool):
                    if seq in self._known_seqs:
                        continue
                    self._known_seqs.add(seq)
                self._entries.append(entry)
                cost = entry.get("cost")
                if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                    self._total_cost += cost
                self._flushed_count = len(self._entries) - len(self._pending_entries)

    def entries_for_day(self, day: date | datetime | str | None = None) -> list[dict]:
        self._refresh_from_disk()
        day_key = self._normalize_day(day)
        return [e for e in self._entries if self._entry_day(e) == day_key]

    def daily_cost_usd(self, day: date | datetime | str | None = None) -> float:
        """某 UTC 日的累计 LLM 美元成本（cache-aware；旧条目缺 ts 不计入）。

        ``cost_cached`` 是含 cache 四档、未知模型按均值估算的口径——与
        ``$/resolved-task`` 的 cache-aware 计价一致，且未知模型不会静默记 0。
        """
        total = 0.0
        for entry in self.entries_for_day(day):
            cost, _known = self._entry_cached_cost(entry)
            total += cost
        return total

    #: 语义别名（与 daily_cost_usd 同口径）。
    def daily_spend_usd(self, day: date | datetime | str | None = None) -> float:
        return self.daily_cost_usd(day)

    def daily_unattributed(self, day: date | datetime | str | None = None) -> dict:
        bucket = {"tokens": 0, "cost": 0.0, "estimated": False}
        for entry in self.entries_for_day(day):
            if entry.get("workflow_id") is not None or entry.get("node_id") is not None:
                continue
            bucket["tokens"] += int(entry.get("input_tokens") or 0) + int(
                entry.get("output_tokens") or 0
            )
            cost, known = self._entry_cached_cost(entry)
            bucket["cost"] += cost
            if not known:
                bucket["estimated"] = True
        bucket["cost"] = round(bucket["cost"], BUCKET_ROUND)
        return bucket

    def reserved_usd(self, day: date | datetime | str | None = None) -> float:
        day_key = self._normalize_day(day)
        return sum(
            r.amount_usd for r in self._reservations.values() if r.day == day_key
        )

    def available_usd(self, day: date | datetime | str | None = None) -> float | None:
        if self.daily_usd_limit <= 0:
            return None
        day_key = self._normalize_day(day)
        remaining = (
            self.daily_usd_limit
            - self.daily_cost_usd(day_key)
            - self.reserved_usd(day_key)
        )
        return max(remaining, 0.0)

    def daily_budget_snapshot(self, day: date | datetime | str | None = None) -> dict:
        day_key = self._normalize_day(day)
        used = self.daily_cost_usd(day_key)
        reserved = self.reserved_usd(day_key)
        limit = self.daily_usd_limit
        remaining = (
            max(limit - used - reserved, 0.0) if limit > 0 else None
        )
        return {
            "date": day_key,
            "enforced": limit > 0,
            "limit_usd": limit,
            "used_usd": round(used, BUCKET_ROUND),
            "reserved_usd": round(reserved, BUCKET_ROUND),
            "remaining_usd": (
                round(remaining, BUCKET_ROUND) if remaining is not None else None
            ),
            "unattributed": self.daily_unattributed(day_key),
        }

    def check_daily_budget(
        self,
        *,
        day: date | datetime | str | None = None,
        label: str | None = None,
        requested_usd: float = 0.0,
    ) -> None:
        """检查日预算是否足以覆盖 ``requested_usd``（不预扣）；``0`` 上限 = 不限。"""
        if self.daily_usd_limit <= 0:
            return
        day_key = self._normalize_day(day)
        used = self.daily_cost_usd(day_key)
        reserved = self.reserved_usd(day_key)
        requested = max(float(requested_usd or 0.0), 0.0)
        remaining = self.daily_usd_limit - used - reserved
        if remaining <= 1e-12 or requested > remaining + 1e-12:
            raise DailyBudgetExceeded(
                day=day_key,
                used_usd=used,
                reserved_usd=reserved,
                requested_usd=requested,
                limit_usd=self.daily_usd_limit,
                label=label,
            )

    def reserve_daily_usd(
        self,
        amount_usd: float = 0.0,
        *,
        label: str | None = None,
        day: date | datetime | str | None = None,
    ) -> BudgetReservation:
        """分派前预扣 ``amount_usd`` 美元；余额不足时抛 ``DailyBudgetExceeded``。

        判定用 ``used + reserved + requested > limit``（恰好到上限允许；已无余额
        则任何新预扣/调用都拒绝）。``limit == 0``（不限）时返回 non-enforced 凭证，
        保持旧行为。所有状态变更同步完成（asyncio 协作调度下原子）。
        """
        day_key = self._normalize_day(day)
        requested = max(float(amount_usd or 0.0), 0.0)
        if self.daily_usd_limit <= 0:
            return BudgetReservation(
                reservation_id=f"daily-res-{next(self._reservation_seq)}",
                amount_usd=0.0,
                day=day_key,
                label=label,
                enforced=False,
            )
        used = self.daily_cost_usd(day_key)
        reserved = self.reserved_usd(day_key)
        remaining = self.daily_usd_limit - used - reserved
        if remaining <= 1e-12 or requested > remaining + 1e-12:
            raise DailyBudgetExceeded(
                day=day_key,
                used_usd=used,
                reserved_usd=reserved,
                requested_usd=requested,
                limit_usd=self.daily_usd_limit,
                label=label,
            )
        reservation = BudgetReservation(
            reservation_id=f"daily-res-{next(self._reservation_seq)}",
            amount_usd=requested,
            day=day_key,
            label=label,
            enforced=True,
        )
        self._reservations[reservation.reservation_id] = reservation
        return reservation

    def release_daily_reservation(
        self, reservation: BudgetReservation | str | list | tuple | None
    ) -> None:
        if reservation is None:
            return
        if isinstance(reservation, (list, tuple)):
            for item in reservation:
                self.release_daily_reservation(item)
            return
        rid = (
            reservation.reservation_id
            if isinstance(reservation, BudgetReservation)
            else str(reservation)
        )
        self._reservations.pop(rid, None)

    def current_day(self) -> str:
        """Current UTC day key (``YYYY-MM-DD``) according to this ledger's clock."""
        return self._normalize_day(None)

    def reservation_active(
        self,
        reservation: BudgetReservation | str | list | tuple | None,
        *,
        day: date | datetime | str | None = None,
    ) -> bool:
        """Whether ``reservation`` is a live enforced hold for the target UTC day.

        A caller may keep a stale ``BudgetReservation`` object after timeout /
        cleanup released it; callers such as AgentLoop preflight must not treat
        such an object as covered budget.  Holds are day-scoped: after UTC
        midnight a previous day's reservation must not cover today's call even
        if it was never explicitly released (its hold only applied to the old
        day and today's budget resets).
        """
        if reservation is None:
            return False
        if isinstance(reservation, (list, tuple)):
            return all(self.reservation_active(item, day=day) for item in reservation)
        day_key = self._normalize_day(day)
        if isinstance(reservation, BudgetReservation):
            if not reservation.enforced:
                return False
            if reservation.day != day_key:
                return False
            rid = reservation.reservation_id
        else:
            rid = str(reservation)
        active = self._reservations.get(rid)
        if active is None or not bool(getattr(active, "enforced", True)):
            return False
        active_day = getattr(active, "day", None)
        if active_day != day_key:
            return False
        return True

    def entries(
        self,
        *,
        workflow_id: str | None = None,
        session_prefix: str | None = None,
        phase: str | None = None,
        workflow_id_is_none: bool | None = None,
    ) -> list[dict]:
        """Read-only detailed entries query (cache/usage/estimation fields intact)."""
        self._refresh_from_disk()
        result: list[dict] = []
        for entry in self._entries:
            if workflow_id is not None and entry.get("workflow_id") != workflow_id:
                continue
            if session_prefix is not None and not str(entry.get("session_id") or "").startswith(session_prefix):
                continue
            if phase is not None and entry.get("phase") != phase:
                continue
            if workflow_id_is_none is True and entry.get("workflow_id") is not None:
                continue
            if workflow_id_is_none is False and entry.get("workflow_id") is None:
                continue
            result.append(
                {
                    "model": entry.get("model"),
                    "input_tokens": entry.get("input_tokens"),
                    "output_tokens": entry.get("output_tokens"),
                    "cache_read_tokens": entry.get("cache_read_tokens", 0),
                    "cache_write_tokens": entry.get("cache_write_tokens", 0),
                    "cost_known": bool(entry.get("cost_known", True)),
                    "estimated": bool(entry.get("estimated", not entry.get("cost_known", True))),
                    "usage_missing": bool(entry.get("usage_missing", False)),
                    "cost": entry.get("cost"),
                    "cost_cached": entry.get("cost_cached"),
                    "session_id": entry.get("session_id"),
                    "phase": entry.get("phase"),
                    "tool_name": entry.get("tool_name"),
                    "workflow_id": entry.get("workflow_id"),
                    "node_id": entry.get("node_id"),
                    "depth": entry.get("depth"),
                    "edge": entry.get("edge"),
                    "run_id": entry.get("run_id"),
                    "participant_id": entry.get("participant_id"),
                    "ts": entry.get("ts"),
                    "seq": entry.get("seq"),
                }
            )
        return result

    def bill(self, *, workflow_id: str | None = None) -> dict:
        """Return per-dimension aggregation.

        legacy 三维：``by_session`` / ``by_phase`` / ``by_tool``（与改造前逐字节一致，
        且始终是跨 workflow 的全局财务记录——Q12 的权威口径在 workflow 账本，ledger
        只是历史）。

        四维归因：``by_workflow`` / ``by_node`` / ``by_depth`` / ``by_edge``——只收
        带对应归因键的记录；桶值为 ``{tokens, cost, estimated}``，tokens 口径是
        input+output（不含 cache），cost 单位 USD 且 round 到 :data:`BUCKET_ROUND` 位。

        ``workflow_id`` 给定时，**四维归因**只统计该 workflow 的记录（``None`` = 不过
        滤）。这是必需的：ledger 被同一个 manager 跨 workflow 共享，而 by_node/by_edge
        的桶键（node id / edge 串）在不同 workflow 间会重名——不过滤就会把别的
        workflow 的成本串进本 workflow 的 attribution 快照（D7/Q15）。
        """
        self._refresh_from_disk()
        by_session: dict[str, dict] = {}
        by_phase: dict[str, dict] = {}
        by_tool: dict[str, dict] = {}
        by_workflow: dict[str, dict] = {}
        by_node: dict[str, dict] = {}
        by_depth: dict[str, dict] = {}
        by_edge: dict[str, dict] = {}
        unattributed: dict = {"tokens": 0, "cost": 0.0, "estimated": False}
        for e in self._entries:
            for dim, key in (
                (by_session, e["session_id"]),
                (by_phase, e["phase"]),
                (by_tool, e["tool_name"] or "no_tool"),
            ):
                bucket = dim.setdefault(key, {"tokens": 0, "cost": 0.0})
                bucket["tokens"] += e["input_tokens"] + e["output_tokens"]
                if e["cost"] is not None:
                    bucket["cost"] += e["cost"]
            # 无 node/run（workflow/node）归因键的调用（根 loop / Web / CLI 等）
            # 进全局 ``unattributed`` 桶，不再只散落在 legacy 三维里；既有四维
            # 归因维度仍保持「无键不进桶」的兼容语义（by_node 等不变）。
            if e.get("workflow_id") is None and e.get("node_id") is None:
                unattributed["tokens"] += int(e.get("input_tokens") or 0) + int(
                    e.get("output_tokens") or 0
                )
                cached_cost, known = self._entry_cached_cost(e)
                unattributed["cost"] += cached_cost
                if not known:
                    unattributed["estimated"] = True
            # 四维归因：键缺失（None）的记录不进桶——不带归因键 = 不进任何归因维度。
            # 指定 workflow_id 时先按它过滤，避免跨 workflow 的桶键重名串账。
            if workflow_id is not None and e.get("workflow_id") != workflow_id:
                continue
            attribution_keys = (
                (by_workflow, e.get("workflow_id")),
                (by_node, e.get("node_id")),
                (by_depth, _depth_key(e["depth"]) if e.get("depth") is not None else None),
                (by_edge, e.get("edge")),
            )
            for dim, key in attribution_keys:
                if key is None:
                    continue
                bucket = dim.setdefault(
                    key, {"tokens": 0, "cost": 0.0, "estimated": False}
                )
                bucket["tokens"] += e["input_tokens"] + e["output_tokens"]
                bucket["cost"] += e.get("cost_cached") or 0.0
                if not e.get("cost_known", True):
                    bucket["estimated"] = True
        for dim in (by_workflow, by_node, by_depth, by_edge):
            for bucket in dim.values():
                bucket["cost"] = round(bucket["cost"], BUCKET_ROUND)
        unattributed["cost"] = round(unattributed["cost"], BUCKET_ROUND)
        return {
            "by_session": by_session,
            "by_phase": by_phase,
            "by_tool": by_tool,
            "by_workflow": by_workflow,
            "by_node": by_node,
            "by_depth": by_depth,
            "by_edge": by_edge,
            "unattributed": unattributed,
        }

    def flush(self, path: str | Path | None = None) -> None:
        """Append entries recorded since the last flush to ``path`` as JSONL.

        The append runs under the ledger's exclusive file lock and allocates a
        monotonic ``seq`` via tail-reading the file (single allocator, issue
        #339 不可逆点 #2), so concurrent CLI/Web processes never duplicate or
        reorder sequence numbers.  The per-instance pending cursor ensures the
        same entry is never appended twice by loops sharing a ledger.
        """
        target = Path(path) if path is not None else (
            Path(self.ledger_path) if self.ledger_path is not None else None
        )
        if target is None:
            raise ValueError("flush requires a path")
        pending = list(self._pending_entries)
        if not pending:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        lock = target.with_name(target.name + ".lock")
        allocated: list[tuple[dict, int]] = []
        payloads: list[dict] = []
        with exclusive_file_lock(lock):
            next_seq = last_jsonl_seq(target)
            for entry in pending:
                next_seq += 1
                # 在副本上分配 seq：写失败时 pending entry 不保留旧 seq，
                # 重试会在锁内按文件最新尾号重新分配，避免其他进程在两次
                # 尝试之间追加后发生 seq 重复（重试冲突回归）。
                payload = dict(entry)
                payload["seq"] = next_seq
                payloads.append(payload)
                allocated.append((entry, next_seq))
            with target.open("a", encoding="utf-8") as handle:
                for payload in payloads:
                    handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
                handle.flush()
        # Write succeeded: publish seqs on the in-memory entries and drop the
        # flushed snapshot. New records that raced in during the sync block are
        # impossible under asyncio, but slicing keeps the invariant explicit.
        for entry, seq in allocated:
            entry["seq"] = seq
            self._known_seqs.add(seq)
        flushed_ids = {id(entry) for entry in pending}
        self._pending_entries = [
            entry for entry in self._pending_entries if id(entry) not in flushed_ids
        ]
        self._flushed_count = len(self._entries) - len(self._pending_entries)

    def load(self, path: str | Path) -> None:
        """Restore entries previously flushed to ``path``.

        Loaded entries are already persisted, so they are not queued for a
        later append (``_flushed_count`` advances past them).
        """
        p = Path(path)
        if not p.exists():
            return
        # If this ledger already tracks the same persistent file (constructor
        # loaded it at startup), reuse the incremental refresh path rather than
        # re-reading and potentially duplicating legacy seq-less entries.
        if self.ledger_path is not None:
            try:
                if p.resolve() == Path(self.ledger_path).resolve():
                    self._refresh_from_disk()
                    return
            except OSError:
                pass
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            seq = entry.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                if seq in self._known_seqs:
                    continue
                self._known_seqs.add(seq)
            self._entries.append(entry)
            if entry.get("cost") is not None:
                self._total_cost += entry["cost"]
        self._flushed_count = len(self._entries)
        if self.ledger_path is not None:
            try:
                if p.resolve() == Path(self.ledger_path).resolve():
                    self._disk_offset = p.stat().st_size
            except OSError:
                pass
