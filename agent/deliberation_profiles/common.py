"""Shared helpers for trusted built-in deliberation profile packs."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from agent.deliberation.canonical import (
    canonical_copy,
    canonical_json,
    digest_value,
    sha256_hex,
    strict_json_loads,
)
from agent.deliberation.models import Criterion, ObjectRef, Snapshot
from agent.deliberation.parsing import SchemaError, validate_closed_schema


class InputAdapterError(ValueError):
    """Structured input-freeze failure (mapped to a stable error code)."""

    def __init__(self, code: str, message: str, *, path: str | None = None) -> None:
        self.code = code
        self.message = message
        self.path = path
        super().__init__(f"{code}: {message}")


from agent.redaction import redact_text, redact_value


def load_json_file(path: Path, *, max_bytes: int = 2 * 1024 * 1024) -> Any:
    """Read and strictly parse a JSON file with size limits."""
    try:
        stat = path.stat()
    except OSError as exc:
        raise InputAdapterError("input_unreadable", str(exc), path=str(path)) from exc
    if stat.st_size > max_bytes:
        raise InputAdapterError(
            "input_too_large",
            f"input exceeds {max_bytes} bytes",
            path=str(path),
        )
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InputAdapterError("input_unreadable", str(exc), path=str(path)) from exc
    try:
        value = strict_json_loads(text)
    except ValueError as exc:
        raise InputAdapterError("invalid_json", str(exc), path=str(path)) from exc
    _check_depth(value, max_depth=64)
    return value


def _check_depth(value: Any, *, max_depth: int, depth: int = 0) -> None:
    if depth > max_depth:
        raise InputAdapterError("input_too_deep", f"nesting exceeds {max_depth}")
    if isinstance(value, Mapping):
        for item in value.values():
            _check_depth(item, max_depth=max_depth, depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_depth(item, max_depth=max_depth, depth=depth + 1)


def compute_input_hash(
    *,
    subject_id: str,
    revision: str | None,
    scope: tuple[Any, ...],
    objects: tuple[ObjectRef, ...],
    criteria: tuple[Criterion, ...],
    constraints: tuple[Any, ...],
    assumptions: tuple[Any, ...],
    redactions: tuple[Any, ...],
    omitted: tuple[Any, ...],
    evidence_scope: str,
    questions: tuple[Any, ...] = (),
    extension: Any = None,
) -> str:
    """Content hash over normalized semantic material (no time/random ids)."""
    objects_sorted = sorted(
        (canonical_copy(item.to_dict()) for item in objects),
        key=lambda item: canonical_json(item),
    )
    criteria_sorted = sorted(
        (canonical_copy(item.to_dict()) for item in criteria),
        key=lambda item: item["id"],
    )
    def _hashable_extension(value: Any) -> Any:
        """Imported reports' binding hash is metadata, not snapshot identity.

        Excluding it makes ``report.input_hash == snapshot.input_hash`` a
        consistent fixed point without circular hashing.
        """
        if not isinstance(value, Mapping):
            return canonical_copy(value)
        copied = {key: canonical_copy(item) for key, item in value.items()}
        for key in ("test_reports", "ci_records"):
            records = copied.get(key)
            if isinstance(records, list):
                cleaned: list[Any] = []
                for record in records:
                    if isinstance(record, Mapping):
                        item = dict(record)
                        item.pop("input_hash", None)
                        cleaned.append(item)
                    else:
                        cleaned.append(record)
                copied[key] = cleaned
        return copied

    payload = {
        "subject_id": subject_id,
        "revision": revision,
        "scope": [canonical_copy(item) for item in scope],
        "objects": objects_sorted,
        "criteria": criteria_sorted,
        "constraints": [canonical_copy(item) for item in constraints],
        "assumptions": [canonical_copy(item) for item in assumptions],
        "redactions": [canonical_copy(item) for item in redactions],
        "omitted": [canonical_copy(item) for item in omitted],
        "evidence_scope": evidence_scope,
        "questions": [canonical_copy(item) for item in questions],
        "extension": _hashable_extension(extension) if extension is not None else None,
    }
    return digest_value(payload)


def build_snapshot(
    *,
    subject_id: str,
    revision: str | None,
    scope: tuple[Any, ...] | list[Any],
    objects: list[ObjectRef],
    criteria: list[Criterion] | tuple[Criterion, ...],
    constraints: tuple[Any, ...] | list[Any] = (),
    assumptions: tuple[Any, ...] | list[Any] = (),
    redactions: tuple[Any, ...] | list[Any] = (),
    omitted: tuple[Any, ...] | list[Any] = (),
    evidence_scope: str,
    questions: tuple[Any, ...] | list[Any] = (),
    extension: Any = None,
    created_at: str | None = None,
) -> Snapshot:
    scope_tuple = tuple(canonical_copy(item) for item in scope)
    constraints_tuple = tuple(canonical_copy(item) for item in constraints)
    assumptions_tuple = tuple(canonical_copy(item) for item in assumptions)
    redactions_tuple = tuple(canonical_copy(item) for item in redactions)
    omitted_tuple = tuple(canonical_copy(item) for item in omitted)
    questions_tuple = tuple(canonical_copy(item) for item in questions)
    extension_clean = canonical_copy(extension) if extension is not None else None
    objects_sorted = tuple(sorted(objects, key=lambda item: (item.object_id, item.kind, item.revision or "")))
    criteria_sorted = tuple(sorted(criteria, key=lambda item: item.id))
    input_hash = compute_input_hash(
        subject_id=subject_id,
        revision=revision,
        scope=scope_tuple,
        objects=objects_sorted,
        criteria=criteria_sorted,
        constraints=constraints_tuple,
        assumptions=assumptions_tuple,
        redactions=redactions_tuple,
        omitted=omitted_tuple,
        evidence_scope=evidence_scope,
        questions=questions_tuple,
        extension=extension_clean,
    )
    snapshot_id = "snap_" + input_hash.split(":", 1)[-1][:12]
    created = created_at or datetime.now(timezone.utc).isoformat()
    return Snapshot(
        snapshot_id=snapshot_id,
        input_hash=input_hash,
        subject_id=subject_id,
        revision=revision,
        scope=scope_tuple,
        objects=objects_sorted,
        criteria=criteria_sorted,
        constraints=constraints_tuple,
        assumptions=assumptions_tuple,
        redactions=redactions_tuple,
        omitted=omitted_tuple,
        evidence_scope=evidence_scope,
        created_at=created,
        questions=questions_tuple,
        extension=extension_clean,
    )


def parse_criteria(raw: Any, path: str = "criteria") -> list[Criterion]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InputAdapterError("invalid_criteria", "criteria must be a list", path=path)
    criteria: list[Criterion] = []
    for index, item in enumerate(raw):
        if isinstance(item, str):
            criteria.append(Criterion(id=f"C{index + 1}", text=item, priority="soft"))
            continue
        if not isinstance(item, Mapping):
            raise InputAdapterError("invalid_criteria", "criterion must be string or object", path=f"{path}[{index}]")
        ident = item.get("id", f"C{index + 1}")
        text = item.get("text")
        if not isinstance(ident, str) or not ident or not isinstance(text, str):
            raise InputAdapterError("invalid_criteria", "criterion needs id and text", path=f"{path}[{index}]")
        priority = item.get("priority", "soft")
        if priority not in ("hard", "soft"):
            raise InputAdapterError("invalid_criteria", "priority must be hard|soft", path=f"{path}[{index}].priority")
        revision = item.get("revision")
        if revision is not None and not isinstance(revision, str):
            raise InputAdapterError("invalid_criteria", "revision must be string", path=f"{path}[{index}].revision")
        criteria.append(
            Criterion(
                id=ident,
                text=text,
                priority=priority,
                check_id=item.get("check_id") if isinstance(item.get("check_id"), str) else None,
                revision=revision,
                extension=canonical_copy(item.get("extension")) if item.get("extension") is not None else None,
            )
        )
    return criteria


def validate_extension_schema(extension: Any, schema: Mapping[str, Any] | None, path: str) -> None:
    if schema is None:
        return
    try:
        validate_closed_schema(extension, schema, path)
    except SchemaError as exc:
        raise InputAdapterError("invalid_extension", exc.message, path=exc.path) from exc


def sha256_short(text: str, length: int = 16) -> str:
    return sha256_hex(text)[:length]
