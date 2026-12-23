"""Canonical JSON, stable identifiers and strict JSON parsing for deliberation core.

The core is deliberately side-effect free: this module only uses the standard
library and never touches the clock, filesystem, network or model clients.
"""
from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from typing import Any

#: Version of the identifier derivation rules.  Bumping this invalidates every
#: stable identifier (record type is part of each id tuple as well).
ID_RULE_VERSION = "delib.ids.v1"


class StrictJSONError(ValueError):
    """Raised when strict JSON parsing fails (duplicate keys, NaN, ...)."""


def canonical_json(value: Any) -> str:
    """Deterministic UTF-8 JSON used for hashing and stable ids.

    Rejects NaN/Infinity so a non-finite number can never sneak into a digest.
    """
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest_value(value: Any) -> str:
    """``sha256:<hex>`` digest of a canonical JSON value."""
    return f"sha256:{sha256_hex(canonical_json(value))}"


def canonical_digest(value: Any) -> str:
    """Short canonical digest used inside stable identifiers."""
    return sha256_hex(canonical_json(value))


def stable_id(record_type: str, parts: Any, input_hash: str) -> str:
    """Derive a deterministic identifier from ``(record_type, parts, input_hash)``.

    The id rule version and ``input_hash`` are always mixed in; callers pass
    already-sorted, canonical collections in ``parts``.
    """
    payload = [record_type, ID_RULE_VERSION, input_hash, parts]
    digest = canonical_digest(payload)[:12]
    prefix = {
        "claim": "C",
        "claim_isolated": "Ci",
        "option": "O",
        "matter": "M",
        "conflict": "K",
        "conclusion": "D",
        "question": "Q",
        "pending": "P",
        "group": "G",
        "dissent": "Ds",
        "observation": "E",
        "source": "S",
        "conclusion_view": "V",
    }.get(record_type, "X")
    return f"{prefix}_{digest}"


def stable_claim_id(input_hash: str, participant_id: str, local_id: str) -> str:
    """Source identity for a claim: input hash + participant + local claim id."""
    return stable_id(
        "claim",
        {"participant_id": participant_id, "local_id": local_id},
        input_hash,
    )


def stable_option_id(input_hash: str, participant_id: str, local_id: str) -> str:
    """Source identity for an option: input hash + participant + local option id."""
    return stable_id(
        "option",
        {"participant_id": participant_id, "local_id": local_id},
        input_hash,
    )


def normalize_text(value: str) -> str:
    """NFC-normalise a string without collapsing meaningful characters."""
    return unicodedata.normalize("NFC", value)


def normalize_condition(value: Any) -> str:
    """Canonical condition representation.

    Conditions are compared structurally; an omitted/empty condition is the
    explicit ``always`` sentinel.  Free text is otherwise preserved (NFC +
    outer whitespace stripped) — the core never guesses semantic equivalence.
    """
    if value is None:
        return "always"
    text = normalize_text(str(value)).strip()
    return text or "always"


def json_ready(value: Any) -> Any:
    """Convert core dataclasses/containers into ordinary JSON values."""
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, dict):
        return {str(k): json_ready(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_ready(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite number is not allowed")
    return value


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise StrictJSONError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise StrictJSONError(f"non-finite JSON number is not allowed: {value}")


def strict_json_loads(text: str) -> Any:
    """Parse JSON rejecting duplicate object keys and NaN/Infinity."""
    if not isinstance(text, str):
        raise StrictJSONError("JSON input must be a string")
    try:
        value = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_constant,
        )
    except StrictJSONError:
        raise
    except json.JSONDecodeError as exc:
        raise StrictJSONError(str(exc)) from exc
    _check_finite(value)
    return value


def _check_finite(value: Any) -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise StrictJSONError("non-finite number is not allowed")
        return
    if isinstance(value, dict):
        for item in value.values():
            _check_finite(item)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _check_finite(item)


def ensure_finite(value: Any, path: str = "$") -> None:
    """Validate that a Python value contains only finite numbers."""
    if isinstance(value, bool):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path}: non-finite number is not allowed")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path}: object keys must be strings")
            ensure_finite(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            ensure_finite(item, f"{path}[{index}]")
        return


def canonical_copy(value: Any) -> Any:
    """Return a JSON-canonical deep copy (also rejects non-finite numbers)."""
    ensure_finite(value)
    return json.loads(canonical_json(value))
