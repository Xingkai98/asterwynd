"""Error taxonomy for the bounded RSI playbook-evolution subsystem."""

from __future__ import annotations


class RsiError(Exception):
    """Base error for the RSI subsystem."""


class PlaybookValidationError(RsiError, ValueError):
    """Malformed or structurally invalid playbook data."""


class MutationError(RsiError, ValueError):
    """Curator / MutationGuard rejected a proposal.

    ``code`` is a stable machine-readable reason used by reports and CLI JSON.
    """

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        self.message = message or code
        super().__init__(f"{code}: {self.message}")


class ReflectionError(RsiError):
    """Reflector could not produce a valid, parseable proposal."""


class StoreError(RsiError):
    """Persistent RSI store failure (corruption, invalid state, illegal transition)."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        self.message = message or code
        super().__init__(f"{code}: {self.message}")


class StoreVersionError(StoreError):
    """Unsupported or missing store/record schema version."""

    def __init__(self, message: str) -> None:
        super().__init__("store_version", message)


class SuiteError(RsiError, ValueError):
    """Invalid RSI evaluation suite manifest or task tree."""


class EvaluatorTamperError(RsiError):
    """Task-tree snapshot hash changed before/after evaluation."""

    def __init__(
        self,
        message: str,
        *,
        expected: str | None = None,
        before: str | None = None,
        after: str | None = None,
    ) -> None:
        self.expected = expected
        self.before = before
        self.after = after
        super().__init__(message)


class EvalIntegrityError(RsiError):
    """Evaluator returned missing, duplicate, or unexpected task outcomes."""


class EvaluatorConfigError(RsiError, ValueError):
    """Evaluator/arena configuration is invalid (e.g. unsupported workflow mode)."""


class EvaluatorExecutionError(RsiError):
    """Evaluation backend raised an unexpected runtime error."""
