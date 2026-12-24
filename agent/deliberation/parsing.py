"""Strict schema helpers shared by core model parsing and profile validation."""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from agent.deliberation.canonical import canonical_copy, ensure_finite


class SchemaError(ValueError):
    """Strict schema validation error with a JSON-Pointer-like path."""

    def __init__(self, path: str, message: str) -> None:
        self.path = path
        self.message = message
        super().__init__(f"{path}: {message}")


def fail(path: str, message: str) -> None:
    raise SchemaError(path, message)


def expect_mapping(
    value: Any,
    path: str,
    *,
    allowed: Iterable[str] | None = None,
    required: Iterable[str] = (),
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        fail(path, "must be an object")
    data = dict(value)
    for key in data:
        if not isinstance(key, str):
            fail(path, "object keys must be strings")
    if allowed is not None:
        allowed_set = set(allowed)
        unknown = sorted(set(data) - allowed_set)
        if unknown:
            fail(path, f"unknown field(s): {', '.join(unknown)}")
    missing = sorted(set(required) - set(data))
    if missing:
        fail(path, f"missing required field(s): {', '.join(missing)}")
    return data


def expect_str(value: Any, path: str, *, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        fail(path, "must be a string")
    if non_empty and not value.strip():
        fail(path, "must be a non-empty string")
    return value


def expect_optional_str(value: Any, path: str) -> str | None:
    if value is None:
        return None
    return expect_str(value, path)


def expect_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        fail(path, "must be a boolean")
    return value


def expect_int(value: Any, path: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        fail(path, "must be an integer")
    if minimum is not None and value < minimum:
        fail(path, f"must be >= {minimum}")
    if maximum is not None and value > maximum:
        fail(path, f"must be <= {maximum}")
    return value


def expect_optional_int(value: Any, path: str, **kwargs) -> int | None:
    if value is None:
        return None
    return expect_int(value, path, **kwargs)


def expect_float(
    value: Any,
    path: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    exclusive_minimum: float | None = None,
    exclusive_maximum: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        fail(path, "must be a number")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        fail(path, "must be a finite number")
    if minimum is not None and number < minimum:
        fail(path, f"must be >= {minimum}")
    if maximum is not None and number > maximum:
        fail(path, f"must be <= {maximum}")
    if exclusive_minimum is not None and number <= exclusive_minimum:
        fail(path, f"must be > {exclusive_minimum}")
    if exclusive_maximum is not None and number >= exclusive_maximum:
        fail(path, f"must be < {exclusive_maximum}")
    return number


def expect_optional_float(value: Any, path: str, **kwargs) -> float | None:
    if value is None:
        return None
    return expect_float(value, path, **kwargs)


def expect_list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, (list, tuple)):
        fail(path, "must be a list")
    return list(value)


def expect_str_list(value: Any, path: str) -> tuple[str, ...]:
    if value is None:
        return ()
    items = expect_list(value, path)
    return tuple(expect_str(item, f"{path}[{i}]") for i, item in enumerate(items))


def expect_optional_str_list(value: Any, path: str) -> tuple[str, ...]:
    if value is None:
        return ()
    return expect_str_list(value, path)


def expect_json(value: Any, path: str) -> Any:
    """Validate an opaque JSON value (no non-finite numbers) and copy it."""
    try:
        ensure_finite(value, path)
        return canonical_copy(value)
    except ValueError as exc:
        if isinstance(exc, SchemaError):
            raise
        fail(path, str(exc))


def expect_optional_json(value: Any, path: str) -> Any:
    if value is None:
        return None
    return expect_json(value, path)


def expect_enum(value: Any, path: str, allowed: Iterable[str]) -> str:
    text = expect_str(value, path)
    allowed_set = set(allowed)
    if text not in allowed_set:
        fail(path, f"must be one of {sorted(allowed_set)}; got {text!r}")
    return text


def expect_bool_mapping(value: Any, path: str) -> dict[str, bool]:
    mapping = expect_mapping(value, path)
    return {str(k): expect_bool(v, f"{path}.{k}") for k, v in mapping.items()}


_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def validate_segment(value: Any, path: str, *, label: str = "identifier") -> str:
    text = expect_str(value, path, non_empty=True)
    if text in (".", "..") or not _SEGMENT_RE.fullmatch(text):
        fail(path, f"invalid {label} {text!r}: expected [A-Za-z0-9_.-]+")
    return text


# ---------------------------------------------------------------------------
# Closed JSON-Schema subset used by predicate params_schema / scope_schema.
# ---------------------------------------------------------------------------


def _resolve_schema_type(schema: Mapping[str, Any]) -> str | None:
    raw = schema.get("type")
    if raw is None:
        return None
    if isinstance(raw, list):
        for item in raw:
            if item == "null":
                continue
            if isinstance(item, str):
                return item
        return "null"
    return str(raw)


def validate_closed_schema(value: Any, schema: Any, path: str) -> None:
    """Validate a small closed JSON-Schema subset.

    Supported keywords: ``type`` (single or list), ``properties``, ``required``,
    ``additionalProperties: false``, ``enum``, ``const``, ``items``,
    ``minItems``/``maxItems``, ``minimum``/``maximum``, ``minLength``/
    ``maxLength``, ``pattern``, ``anyOf``.  Unknown schema keywords are rejected
    so a permissive checker declaration cannot accidentally become an open gate.
    """
    if schema is None:
        return
    if not isinstance(schema, Mapping):
        fail(path, "schema must be an object")
    allowed_keywords = {
        "type", "properties", "required", "additionalProperties", "enum", "const",
        "items", "minItems", "maxItems", "minimum", "maximum", "minLength",
        "maxLength", "pattern", "anyOf", "description", "title",
    }
    unknown_schema = sorted(set(schema) - allowed_keywords)
    if unknown_schema:
        fail(path, f"unsupported schema keyword(s): {', '.join(unknown_schema)}")

    if "const" in schema and value != schema["const"]:
        fail(path, f"must equal {schema['const']!r}")
    if "enum" in schema:
        options = schema["enum"]
        if not isinstance(options, list):
            fail(path, "schema enum must be a list")
        if value not in options:
            fail(path, f"must be one of {options!r}")
    if "anyOf" in schema:
        branches = schema["anyOf"]
        if not isinstance(branches, list) or not branches:
            fail(path, "schema anyOf must be a non-empty list")
        ok = False
        for branch in branches:
            try:
                validate_closed_schema(value, branch, path)
                ok = True
                break
            except SchemaError:
                continue
        if not ok:
            fail(path, "does not match any allowed schema alternative")
        return

    declared_type = schema.get("type")
    types = declared_type if isinstance(declared_type, list) else ([declared_type] if declared_type else [])
    if types and not any(_matches_type(value, t) for t in types):
        fail(path, f"expected type {declared_type!r}")

    if isinstance(value, Mapping):
        properties = schema.get("properties", {})
        if not isinstance(properties, Mapping):
            fail(path, "schema properties must be an object")
        required = schema.get("required", [])
        if not isinstance(required, list):
            fail(path, "schema required must be a list")
        for key in required:
            if key not in value:
                fail(path, f"missing required field {key!r}")
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in properties:
                validate_closed_schema(item, properties[key], f"{path}.{key}")
            elif additional is False:
                fail(path, f"unknown field {key!r}")
            elif isinstance(additional, Mapping):
                validate_closed_schema(item, additional, f"{path}.{key}")
    if isinstance(value, (list, tuple)):
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if min_items is not None and len(value) < min_items:
            fail(path, f"must contain at least {min_items} item(s)")
        if max_items is not None and len(value) > max_items:
            fail(path, f"must contain at most {max_items} item(s)")
        items_schema = schema.get("items")
        if isinstance(items_schema, Mapping):
            for index, item in enumerate(value):
                validate_closed_schema(item, items_schema, f"{path}[{index}]")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            fail(path, f"string too short (minLength={schema['minLength']})")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            fail(path, f"string too long (maxLength={schema['maxLength']})")
        if "pattern" in schema:
            pattern = schema["pattern"]
            if not isinstance(pattern, str):
                fail(path, "schema pattern must be a string")
            try:
                matched = re.search(pattern, value) is not None
            except re.error as exc:
                fail(path, f"invalid schema pattern: {exc}")
            if not matched:
                fail(path, "does not match required pattern")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            fail(path, f"must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            fail(path, f"must be <= {schema['maximum']}")


def _matches_type(value: Any, schema_type: str) -> bool:
    if schema_type == "object":
        return isinstance(value, Mapping)
    if schema_type == "array":
        return isinstance(value, (list, tuple))
    if schema_type == "string":
        return isinstance(value, str)
    if schema_type == "boolean":
        return isinstance(value, bool)
    if schema_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if schema_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if schema_type == "null":
        return value is None
    return False
