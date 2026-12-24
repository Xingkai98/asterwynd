"""Shared redaction helpers for protected deliberation artifacts and traces.

Mask credential-like fragments and record redaction locations.  This module is
generic (no framework/domain imports) so both runtime layers and profile packs
can share one policy.
"""
from __future__ import annotations

import json
import math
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
    # Quoted and unquoted credential forms are matched separately so paired
    # quotes stay balanced while a JSON string's closing structural quote is
    # never consumed as part of the secret value.
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|secret|password|passwd|token)"
            r"\s*([:=])\s*(['\"])([^\s'\"]{6,})\3"
        ),
        r"\1\2\3[REDACTED_SECRET]\3",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|secret|password|passwd|token)"
            r"\s*([:=])\s*([^\s'\"]{6,})"
        ),
        r"\1\2[REDACTED_SECRET]",
    ),
)

_TOKEN_PREFIXES = frozenset(
    {
        "access",
        "auth",
        "refresh",
        "id",
        "jwt",
        "bearer",
        "session",
        "oauth",
        "csrf",
        "reset",
        "verify",
        "secret",
        "user",
        "github",
        "gitlab",
        "slack",
        "discord",
        "stripe",
        "openai",
        "anthropic",
        "aws",
        "gcp",
        "azure",
        "hf",
        "huggingface",
        "api",
        "private",
    }
)

_REDACTED_MARKERS = frozenset(
    {
        "[REDACTED_SECRET]",
        '"[REDACTED_SECRET]"',
        "'[REDACTED_SECRET]'",
    }
)

_BARE_TYPE_WORDS = frozenset(
    {
        "any",
        "array",
        "bool",
        "boolean",
        "bytes",
        "callback",
        "callable",
        "char",
        "date",
        "datetime",
        "decimal",
        "dict",
        "double",
        "float",
        "function",
        "int",
        "list",
        "long",
        "map",
        "never",
        "none",
        "null",
        "number",
        "object",
        "optional",
        "promise",
        "readonly",
        "record",
        "secretstr",
        "set",
        "signed",
        "str",
        "string",
        "tuple",
        "undefined",
        "union",
        "unknown",
        "unsigned",
        "void",
    }
)


def _looks_like_type_token(token: str) -> bool:
    lowered = token.lower()
    if lowered in _BARE_TYPE_WORDS:
        return True
    if token and token[0].isupper() and not any(ch.isdigit() for ch in token):
        return True
    return False


def _is_sensitive_key(key: str) -> bool:
    """Match common credential key names incl. prefixed/suffixed variants."""
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")
    if not normalized:
        return False
    parts = [part for part in normalized.split("_") if part]
    if not parts:
        return False
    if (
        "secret" in parts
        or "password" in parts
        or "passwd" in parts
        or "passphrase" in parts
        or "credential" in parts
        or "credentials" in parts
        or "authorization" in parts
    ):
        return True
    if (
        ("api" in parts and "key" in parts)
        or ("access" in parts and "key" in parts)
        or ("private" in parts and "key" in parts)
        or ("secret" in parts and "key" in parts)
    ):
        return True
    compact = "".join(parts)
    if compact.endswith(
        ("apikey", "accesskey", "privatekey", "secretkey", "password", "passwd", "passphrase")
    ):
        return True
    if compact.endswith("secret") and compact not in {"secretary"}:
        return True
    if "token" in parts:
        if len(parts) == 1:
            return True
        if any(part in _TOKEN_PREFIXES for part in parts if part != "token"):
            return True
    if compact.endswith("token") and compact not in {"mechanismtoken", "effecttoken"}:
        return True
    return False


def _decode_key_token(token: str) -> str:
    if len(token) < 2:
        return token
    if token[0] == '"':
        try:
            decoded = json.loads(token)
        except (ValueError, TypeError):
            decoded = token[1:-1]
        return decoded if isinstance(decoded, str) else token[1:-1]
    if token[0] == "'":
        return re.sub(r"\\(.)", r"\1", token[1:-1])
    return token


def _scan_quoted_end(text: str, start: int) -> int | None:
    quote = text[start]
    index = start + 1
    while index < len(text):
        char = text[index]
        if char in "\r\n":
            return None
        if char == "\\":
            index += 2
            continue
        if char == quote:
            return index + 1
        index += 1
    return None


_SCALAR_LITERAL_RE = re.compile(
    r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?(?![A-Za-z0-9_])"
    r"|(?:true|false|null|True|False|None)(?![A-Za-z0-9_])"
)

_QUOTED_KEY_RE = re.compile(
    r'(?P<key>"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')\s*:'
)
_UNQUOTED_NESTED_KEY_RE = re.compile(
    r"(?:^|(?<=[{,\[\n-]))\s*(?P<key>[A-Za-z_$][A-Za-z0-9_.$-]*)\s*:"
)
_ESCAPED_PAIR_RE = re.compile(
    r'(?P<key>\\"(?:[^"\\]|\\.)*\\")(?P<sep>\s*:\s*\\")'
    r'(?P<value>(?:[^"\\]|\\.)*)\\"'
)


def _scan_balanced_end(text: str, start: int) -> int | None:
    stack = ["]" if text[start] == "[" else "}"]
    index = start + 1
    while index < len(text):
        char = text[index]
        if char in "\"'":
            quoted_end = _scan_quoted_end(text, index)
            if quoted_end is None:
                return None
            index = quoted_end
            continue
        if char in "[{":
            stack.append("]" if char == "[" else "}")
            index += 1
            continue
        if char in "]}":
            if not stack or char != stack[-1]:
                return None
            stack.pop()
            index += 1
            if not stack:
                return index
            continue
        index += 1
    return None


def _scan_literal_value_end(text: str, start: int) -> int | None:
    """Return end of a self-delimiting literal value; ``None`` otherwise."""
    if start >= len(text):
        return None
    first = text[start]
    if first in "\"'":
        return _scan_quoted_end(text, start)
    if first in "[{":
        return _scan_balanced_end(text, start)
    match = _SCALAR_LITERAL_RE.match(text, start)
    if match is not None:
        return match.end()
    return None


def _redact_key_value_pass(
    text: str, pattern: re.Pattern[str], *, unquoted_key: bool
) -> tuple[str, bool]:
    out: list[str] = []
    pos = 0
    changed = False
    length = len(text)
    for match in pattern.finditer(text):
        if match.start() < pos:
            continue
        key = _decode_key_token(match.group("key"))
        if not _is_sensitive_key(key):
            continue
        value_start = match.end()
        while value_start < length and text[value_start] in " \t\r\n":
            value_start += 1
        if value_start >= length:
            continue
        value = text[value_start:]
        end = _scan_literal_value_end(text, value_start)
        if unquoted_key:
            if end is not None:
                candidate = text[value_start:end]
                if candidate and candidate[0] in "[{" and not any(
                    ch in candidate for ch in "\"'0123456789"
                ):
                    # Skip TS/type-style object/array type literals with no
                    # literal content (e.g. `password: { value: string }`).
                    continue
            else:
                line_end = text.find("\n", value_start)
                if line_end < 0:
                    line_end = length
                raw_line = text[value_start:line_end]
                comment = re.search(r"(?:\s|^)#", raw_line)
                value_part = (
                    raw_line[: comment.start()] if comment is not None else raw_line
                )
                stripped = value_part.strip()
                if (
                    stripped
                    and not any(
                        ch in stripped for ch in "\"'()[]{}<>=;,`|\\#"
                    )
                    and not stripped.lower().startswith("bearer ")
                    and (
                        any(ch.isspace() for ch in stripped)
                        or (
                            len(stripped) >= 6
                            and not _looks_like_type_token(stripped)
                        )
                    )
                ):
                    end = value_start + len(value_part.rstrip())
        if end is None or end <= value_start:
            continue
        value = text[value_start:end]
        if value in _REDACTED_MARKERS:
            continue
        out.append(text[pos:value_start])
        if value[0] in "\"'":
            quote = value[0]
            out.append(f"{quote}[REDACTED_SECRET]{quote}")
        else:
            out.append('"[REDACTED_SECRET]"')
        pos = end
        changed = True
    if not changed:
        return text, False
    out.append(text[pos:])
    return "".join(out), True


def _redact_escaped_json_pairs(text: str) -> tuple[str, bool]:
    changed = False

    def repl(match: re.Match[str]) -> str:
        nonlocal changed
        key_token = match.group("key")
        inner = key_token[2:-2]
        try:
            key = json.loads(f'"{inner}"')
        except (ValueError, TypeError):
            key = inner
        if not isinstance(key, str) or not _is_sensitive_key(key):
            return match.group(0)
        value = match.group("value")
        if value == "[REDACTED_SECRET]":
            return match.group(0)
        changed = True
        return (
            match.group("key")
            + match.group("sep")
            + "[REDACTED_SECRET]"
            + '\\"'
        )

    return _ESCAPED_PAIR_RE.sub(repl, text), changed


def _redact_sensitive_key_values(text: str) -> tuple[str, bool]:
    """Redact literal values under sensitive keys; skip expressions."""
    changed = False
    text, pass_changed = _redact_key_value_pass(
        text, _QUOTED_KEY_RE, unquoted_key=False
    )
    changed = changed or pass_changed
    text, pass_changed = _redact_key_value_pass(
        text, _UNQUOTED_NESTED_KEY_RE, unquoted_key=True
    )
    changed = changed or pass_changed
    text, pass_changed = _redact_escaped_json_pairs(text)
    changed = changed or pass_changed
    return text, changed


class _DuplicateJSONKeyError(ValueError):
    pass


def _parse_finite_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON number: {raw!r}")
    return value


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateJSONKeyError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token!r}")


def redact_text(text: str) -> tuple[str, bool]:
    """Mask credential-like fragments; returns (redacted_text, changed)."""
    if not isinstance(text, str) or not text:
        return text, False
    original = text
    text, _ = _redact_sensitive_key_values(text)
    for pattern, replacement in _REDACT_PATTERNS:
        text = pattern.sub(replacement, text)
    return text, text != original


def redact_value(value: Any, path: str = "$") -> tuple[Any, list[dict[str, Any]]]:
    """Recursively redact JSON-like values (including keys) and record paths."""
    redactions: list[dict[str, Any]] = []

    def walk(item: Any, current_path: str) -> Any:
        if isinstance(item, str):
            cleaned, changed = redact_text(item)
            if changed:
                redactions.append({"path": current_path, "reason": "credential_pattern"})
            return cleaned
        if isinstance(item, Mapping):
            out: dict[str, Any] = {}
            for key, val in item.items():
                raw_key = str(key)
                cleaned_key, key_changed = redact_text(raw_key)
                if key_changed:
                    redactions.append(
                        {
                            "path": f"{current_path}.<redacted-key>",
                            "reason": "credential_pattern",
                        }
                    )
                    path_key = "<redacted-key>"
                else:
                    path_key = raw_key
                stored_key = cleaned_key if key_changed else raw_key
                if stored_key in out:
                    suffix = 2
                    while f"{stored_key}#{suffix}" in out:
                        suffix += 1
                    stored_key = f"{stored_key}#{suffix}"
                if _is_sensitive_key(raw_key):
                    redactions.append(
                        {
                            "path": f"{current_path}.{path_key}",
                            "reason": "credential_key",
                        }
                    )
                    out[stored_key] = "[REDACTED_SECRET]"
                    continue
                out[stored_key] = walk(val, f"{current_path}.{path_key}")
            return out
        if isinstance(item, (list, tuple)):
            return [walk(val, f"{current_path}[{index}]") for index, val in enumerate(item)]
        return item

    cleaned = walk(value, path)
    return cleaned, redactions


def redact_text_or_json(
    text: str,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Redact a JSON document structurally, falling back to text patterns.

    Returns ``(redacted_text, redaction_mode, redactions)``:

    * ``"json"`` — the input parsed as a strict JSON document and was redacted
      value by value via :func:`redact_value`; JSON structure and quotes are
      preserved and each redaction records its path + reason.
    * ``"text"`` — the input is not valid strict JSON (including duplicate
      object keys, which must not be silently collapsed), so :func:`redact_text`
      was applied and redaction is recorded at the document root.

    When the input is valid JSON with no sensitive values, the original text is
    returned unchanged so existing hashes/formatting remain stable.
    """
    if not isinstance(text, str) or not text:
        return text, "text", []
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
        )
    except (ValueError, TypeError, RecursionError):
        parsed = None
        is_json = False
    else:
        is_json = True
    if is_json:
        cleaned, redactions = redact_value(parsed)
        if not redactions:
            return text, "json", []
        for ensure_ascii in (False, True):
            try:
                redacted_text = json.dumps(
                    cleaned, ensure_ascii=ensure_ascii, allow_nan=False
                )
                redacted_text.encode("utf-8")
            except (TypeError, ValueError, RecursionError, UnicodeEncodeError):
                continue
            return redacted_text, "json", redactions
        # If structured serialization ever fails, fall through to text mode
        # rather than returning a corrupt/partial document.
    redacted_text, changed = redact_text(text)
    redactions = (
        [{"path": "$", "reason": "credential_pattern"}] if changed else []
    )
    return redacted_text, "text", redactions


__all__ = ["redact_text", "redact_text_or_json", "redact_value"]
