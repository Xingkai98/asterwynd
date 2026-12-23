"""Structured runtime errors for the deliberation service and entry points."""
from __future__ import annotations

from typing import Any


class DeliberationError(RuntimeError):
    """Stable structured error (code + optional detail/exit code)."""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        detail: Any = None,
        exit_code: int | None = None,
    ) -> None:
        self.code = code
        self.message = message or code
        self.detail = detail
        self.exit_code = exit_code
        super().__init__(f"{code}: {self.message}")

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"error_code": self.code, "message": self.message}
        if self.detail is not None:
            data["detail"] = self.detail
        if self.exit_code is not None:
            data["exit_code"] = self.exit_code
        return data


def error_exit_code(code: str) -> int:
    if code in ("cancelled", "user_cancelled"):
        return 130
    if code in ("completeness_partial", "partial"):
        return 3
    if code in (
        "insufficient",
        "persistence_error",
        "accounting_incomplete",
        "orphaned",
        "no_valid_originals",
    ):
        return 4
    return 2


__all__ = ["DeliberationError", "error_exit_code"]
