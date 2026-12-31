"""Programmatic Trigger filter/router planning (S3 Fast/Slow boundary)."""
from __future__ import annotations

from dataclasses import dataclass

from agent.config import TriggerRuleConfig, TriggersConfig
from agent.triggers.models import (
    IMPLEMENTED_SOURCE_KINDS,
    READONLY_ALLOWED_ACTIONS,
    TriggerEvent,
)


@dataclass(frozen=True)
class FilterDecision:
    """Resolved route for one TriggerEvent.

    ``route`` is ``fast`` (thread_id/rule mapped, no Router LLM), ``slow``
    (free text / missing thread / rule conflict -> per-request Router) or
    ``reject`` (invalid / forbidden read-only source input).
    """
    route: str
    bot_id: str | None
    thread_id: str | None
    reason: str = ""
    matched_rules: tuple[str, ...] = ()


def _path_prefix_matches(path: str, prefix: str) -> bool:
    norm_prefix = prefix.strip().strip("/")
    if not norm_prefix:
        return True
    norm_path = path.strip().strip("/")
    return norm_path == norm_prefix or norm_path.startswith(norm_prefix + "/")


class TriggerFilter:
    def __init__(self, config: TriggersConfig) -> None:
        self.config = config

    def _rule_matches(self, rule: TriggerRuleConfig, event: TriggerEvent) -> bool:
        if rule.source and rule.source != event.source:
            return False
        if rule.source_id and rule.source_id != event.source_id:
            return False
        if rule.event_type and rule.event_type != event.event_type:
            return False
        if rule.path_prefix:
            path = str((event.evidence or {}).get("path") or "")
            if not _path_prefix_matches(path, rule.path_prefix):
                return False
        return True

    def resolve(self, event: TriggerEvent) -> FilterDecision:
        if not event.read_only:
            return FilterDecision("reject", None, None, "readonly_source_violation")
        if event.source not in IMPLEMENTED_SOURCE_KINDS:
            return FilterDecision("reject", None, None, "source_not_implemented")
        if event.explicit_action not in READONLY_ALLOWED_ACTIONS:
            return FilterDecision(
                "reject", None, None, "readonly_source_action_forbidden"
            )
        if not (event.text or "").strip():
            return FilterDecision("reject", None, None, "empty_event_text")

        base_bot = (event.bot_id or self.config.default_bot_id or "").strip()
        event_thread = (event.thread_id or "").strip() or None
        matched = [
            rule for rule in self.config.rules if self._rule_matches(rule, event)
        ]
        if not matched:
            if not base_bot:
                return FilterDecision("reject", None, None, "missing_bot_id")
            if event_thread:
                return FilterDecision("fast", base_bot, event_thread, "event_thread")
            return FilterDecision("slow", base_bot, None, "no_thread_mapping")

        matched_ids = tuple(rule.id for rule in matched)
        targets: set[tuple[str, str]] = set()
        for rule in matched:
            bot = (rule.bot_id or base_bot).strip()
            if not bot:
                return FilterDecision(
                    "reject", None, None, "missing_bot_id", matched_ids
                )
            targets.add((bot, rule.thread_id))
        if event_thread:
            bot = base_bot or next(iter(bot for bot, _ in targets), "")
            if not bot:
                return FilterDecision(
                    "reject", None, None, "missing_bot_id", matched_ids
                )
            targets.add((bot, event_thread))
        bots = {bot for bot, _ in targets}
        threads = {thread for _, thread in targets if thread}
        if len(bots) > 1:
            return FilterDecision(
                "reject", None, None, "bot_conflict", matched_ids
            )
        bot = next(iter(bots))
        if len(threads) > 1:
            return FilterDecision(
                "slow", bot, None, "rule_conflict", matched_ids
            )
        if threads:
            return FilterDecision(
                "fast", bot, next(iter(threads)), "rule_mapping", matched_ids
            )
        return FilterDecision(
            "slow", bot, None, "no_thread_mapping", matched_ids
        )
