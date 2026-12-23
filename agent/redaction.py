"""Shared redaction helpers for protected deliberation artifacts and traces.

Mask credential-like fragments and record redaction locations.  This module is
generic (no framework/domain imports) so both runtime layers and profile packs
can share one policy.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
        ),
        "[REDACTED_JWT]",
    ),
    (
        re.compile(
            r"(?i)\b(authorization\s*[:=]\s*bearer|bearer)\s+[A-Za-z0-9._\-]{12,}"
        ),
        r"\1 [REDACTED_TOKEN]",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|secret|password|passwd|token)\s*([:=])\s*['\"]?([^\s'\"]{6,})['\"]?"
        ),
        r"\1\2[REDACTED_SECRET]",
    ),
)


def redact_text(text: str) -> tuple[str, bool]:
    """Mask credential-like fragments; returns (redacted_text, changed)."""
    if not isinstance(text, str) or not text:
        return text, False
    original = text
    for pattern, replacement in _REDACT_PATTERNS:
        text = pattern.sub(replacement, text)
    return text, text != original


def redact_value(value: Any, path: str = "$") -> tuple[Any, list[dict[str, Any]]]:
    """Recursively redact JSON-like values and record redaction locations."""
    redactions: list[dict[str, Any]] = []

    def walk(item: Any, current_path: str) -> Any:
        if isinstance(item, str):
            cleaned, changed = redact_text(item)
            if changed:
                redactions.append({"path": current_path, "reason": "credential_pattern"})
            return cleaned
        if isinstance(item, Mapping):
            return {
                str(key): walk(val, f"{current_path}.{key}")
                for key, val in item.items()
            }
        if isinstance(item, (list, tuple)):
            return [walk(val, f"{current_path}[{index}]") for index, val in enumerate(item)]
        return item

    cleaned = walk(value, path)
    return cleaned, redactions


__all__ = ["redact_text", "redact_value"]
