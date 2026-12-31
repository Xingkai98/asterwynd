"""Errors for the read-only Trigger subsystem (S3)."""
from __future__ import annotations


class TriggerError(RuntimeError):
    """Base error for the read-only Trigger subsystem."""


class TriggersDisabledError(TriggerError):
    """Raised when ``triggers.enabled`` is false (rollback switch)."""


class ReadOnlySourceError(TriggerError):
    """Raised when a non-read-only trigger source is registered or used."""


class TriggerSourceNotImplementedError(TriggerError):
    """Raised for reserved sources (benchmark/ci/im) that are not implemented."""
