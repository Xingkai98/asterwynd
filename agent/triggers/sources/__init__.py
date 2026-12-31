"""Trigger source registry / factory (S3).

Only ``cron`` and ``fs`` are implemented; ``benchmark``/``ci``/``im`` are
reserved interfaces and can never be enabled.
"""
from __future__ import annotations

from pathlib import Path

from agent.config import TriggerSourceConfig, TriggersConfig
from agent.triggers.errors import TriggerSourceNotImplementedError
from agent.triggers.models import (
    ALL_SOURCE_KINDS,
    IMPLEMENTED_SOURCE_KINDS,
    RESERVED_SOURCE_KINDS,
)
from agent.triggers.self_write import SelfWriteRegistry
from agent.triggers.sources.base import ReservedTriggerSource, TriggerSource
from agent.triggers.sources.benchmark import BenchmarkTriggerSource
from agent.triggers.sources.ci import CiTriggerSource
from agent.triggers.sources.cron import CronTriggerSource
from agent.triggers.sources.fs import FsTriggerSource
from agent.triggers.sources.im import ImTriggerSource
from agent.triggers.store import TriggerStateStore

SOURCE_CLASSES: dict[str, type[TriggerSource]] = {
    "cron": CronTriggerSource,
    "fs": FsTriggerSource,
    "benchmark": BenchmarkTriggerSource,
    "ci": CiTriggerSource,
    "im": ImTriggerSource,
}


def describe_source_config(config: TriggerSourceConfig) -> dict:
    cls = SOURCE_CLASSES.get(config.type)
    return {
        "id": config.id,
        "type": config.type,
        "enabled": bool(config.enabled),
        "implemented": bool(cls is not None and cls.implemented),
        "read_only": bool(cls.read_only) if cls is not None else True,
        "bot_id": config.bot_id,
        "thread_id": config.thread_id,
        "schedule": config.schedule,
        "every_seconds": config.every_seconds,
        "paths": list(config.paths),
        "ignore_patterns": list(config.ignore_patterns),
    }


def describe_triggers_config(config: TriggersConfig) -> dict:
    return {
        "enabled": bool(config.enabled),
        "default_bot_id": config.default_bot_id,
        "max_pending_events": config.max_pending_events,
        "sources": [describe_source_config(source) for source in config.sources],
        "rules": [
            {
                "id": rule.id,
                "source": rule.source,
                "source_id": rule.source_id,
                "event_type": rule.event_type,
                "path_prefix": rule.path_prefix,
                "bot_id": rule.bot_id,
                "thread_id": rule.thread_id,
            }
            for rule in config.rules
        ],
    }


def build_sources(
    config: TriggersConfig,
    *,
    workspace_root: Path | str,
    state_store: TriggerStateStore,
    self_writes: SelfWriteRegistry | None = None,
) -> list[TriggerSource]:
    sources: list[TriggerSource] = []
    for source_config in config.sources:
        if not source_config.enabled:
            continue
        if source_config.type in RESERVED_SOURCE_KINDS:
            raise TriggerSourceNotImplementedError(
                f"trigger source {source_config.type!r} is reserved and not implemented"
            )
        if source_config.type not in IMPLEMENTED_SOURCE_KINDS:
            raise ValueError(f"unknown trigger source type: {source_config.type!r}")
        cls = SOURCE_CLASSES[source_config.type]
        sources.append(
            cls(
                source_config,
                workspace_root=workspace_root,
                state_store=state_store,
                self_writes=self_writes,
            )
        )
    return sources


__all__ = [
    "ALL_SOURCE_KINDS",
    "IMPLEMENTED_SOURCE_KINDS",
    "RESERVED_SOURCE_KINDS",
    "SOURCE_CLASSES",
    "TriggerSource",
    "ReservedTriggerSource",
    "CronTriggerSource",
    "FsTriggerSource",
    "BenchmarkTriggerSource",
    "CiTriggerSource",
    "ImTriggerSource",
    "build_sources",
    "describe_source_config",
    "describe_triggers_config",
]
