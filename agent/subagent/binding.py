"""Run binding and trusted collect contracts for bound workflow graphs.

Defined under ``agent/subagent/`` so the scheduler and manager only depend on
generic binding protocols and never import the deliberation package.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class BindingValidationError(ValueError):
    pass


def _canonical_digest(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_segment(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or value in (".", "..") or not _SEGMENT_RE.fullmatch(value):
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def _expect_str(value: Any, path: str, *, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise BindingValidationError(f"{path}: must be a string")
    if non_empty and not value.strip():
        raise BindingValidationError(f"{path}: must be non-empty")
    return value


def _expect_optional_str(value: Any, path: str) -> str | None:
    if value is None:
        return None
    return _expect_str(value, path)


def _expect_int(value: Any, path: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BindingValidationError(f"{path}: must be an integer")
    if minimum is not None and value < minimum:
        raise BindingValidationError(f"{path}: must be >= {minimum}")
    return value


def _expect_float(value: Any, path: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BindingValidationError(f"{path}: must be a number")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise BindingValidationError(f"{path}: must be finite")
    if minimum is not None and number < minimum:
        raise BindingValidationError(f"{path}: must be >= {minimum}")
    if maximum is not None and number > maximum:
        raise BindingValidationError(f"{path}: must be <= {maximum}")
    return number


def _expect_mapping(value: Any, path: str, *, allowed: set[str] | None = None, required: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise BindingValidationError(f"{path}: must be an object")
    data = dict(value)
    if allowed is not None:
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise BindingValidationError(f"{path}: unknown field(s): {', '.join(unknown)}")
    if required is not None:
        missing = sorted(required - set(data))
        if missing:
            raise BindingValidationError(f"{path}: missing required field(s): {', '.join(missing)}")
    return data


SchemaError = BindingValidationError
expect_str = _expect_str
expect_optional_str = _expect_optional_str
expect_int = _expect_int
expect_float = _expect_float
expect_mapping = _expect_mapping
canonical_digest = _canonical_digest

BINDING_SCHEMA_VERSION = "deliberation.binding.v1"
PLAN_SCHEMA_VERSION = "deliberation.plan.v1"
ROUTE_ANALYZE_LABEL = "__DELIB_ANALYZE__"
ROUTE_STOP_LABEL = "__DELIB_STOP__"
CLOSED_ROUTE_LABELS = (ROUTE_ANALYZE_LABEL, ROUTE_STOP_LABEL)
BINDING_KINDS = ("subagent", "collect", "route")
TOOL_PROFILES = ("restricted_v1",)
CONTEXT_PROFILES = ("snapshot_only_v1",)


@dataclass(frozen=True)
class BindingLLM:
    model_key: str
    provider: str
    model: str
    family: str | None = None
    max_output_tokens: int | None = None
    temperature: float | None = None
    seed: int | None = None

    def __post_init__(self) -> None:
        if self.provider not in ("openai", "anthropic"):
            raise ValueError(f"unsupported binding provider {self.provider!r}")
        if not isinstance(self.model_key, str) or not self.model_key.strip():
            raise ValueError("binding model_key must be non-empty")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("binding model must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_key": self.model_key,
            "provider": self.provider,
            "model": self.model,
            "family": self.family,
            "max_output_tokens": self.max_output_tokens,
            "temperature": self.temperature,
            "seed": self.seed,
        }


@dataclass(frozen=True)
class BindingLimits:
    max_tokens: int
    max_time_s: float
    max_calls: int = 0
    per_call_output_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_tokens": self.max_tokens,
            "max_time_s": self.max_time_s,
            "max_calls": self.max_calls,
            "per_call_output_tokens": self.per_call_output_tokens,
        }


@dataclass(frozen=True)
class RunBinding:
    binding_id: str
    node_id: str
    kind: str
    llm: BindingLLM | None = None
    tool_profile: str = "restricted_v1"
    context_profile: str = "snapshot_only_v1"
    limits: BindingLimits = field(default_factory=lambda: BindingLimits(1, 1.0, 0))
    snapshot_handle: str | None = None
    collect_handler_id: str | None = None
    collect_handler_version: str | None = None
    participant_id: str | None = None
    role: str | None = None
    schema_version: str = BINDING_SCHEMA_VERSION

    def __post_init__(self) -> None:
        validate_segment(self.binding_id, "binding_id")
        validate_segment(self.node_id, "node_id")
        if self.kind not in BINDING_KINDS:
            raise ValueError(f"invalid binding kind {self.kind!r}")
        if self.tool_profile not in TOOL_PROFILES:
            raise ValueError(f"invalid tool_profile {self.tool_profile!r}")
        if self.context_profile not in CONTEXT_PROFILES:
            raise ValueError(f"invalid context_profile {self.context_profile!r}")
        if self.kind == "subagent":
            if self.llm is None:
                raise ValueError("subagent binding requires llm")
            if self.limits.max_tokens < 1:
                raise ValueError("subagent binding max_tokens must be positive")
            if self.limits.max_time_s <= 0:
                raise ValueError("subagent binding max_time_s must be positive")
            if self.limits.max_calls < 1:
                raise ValueError("subagent binding max_calls must be positive")
        if self.kind == "collect":
            if not self.collect_handler_id or not self.collect_handler_version:
                raise ValueError("collect binding requires collect_handler_id/version")
        if self.kind == "collect" and self.collect_handler_id == "":
            raise ValueError("collect_handler_id must be non-empty")
        if self.schema_version != BINDING_SCHEMA_VERSION:
            raise ValueError(f"unsupported binding schema_version {self.schema_version!r}")
        if self.llm is not None and not isinstance(self.llm, BindingLLM):
            raise ValueError("llm must be BindingLLM")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "binding_id": self.binding_id,
            "node_id": self.node_id,
            "kind": self.kind,
            "llm": self.llm.to_dict() if self.llm is not None else None,
            "tool_profile": self.tool_profile,
            "context_profile": self.context_profile,
            "limits": self.limits.to_dict(),
            "snapshot_handle": self.snapshot_handle,
            "collect_handler_id": self.collect_handler_id,
            "collect_handler_version": self.collect_handler_version,
            "participant_id": self.participant_id,
            "role": self.role,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict())


_FORBIDDEN_BINDING_KEYS = {
    "api_key", "apikey", "secret", "token", "password", "base_url", "baseurl",
    "headers", "callback", "callbacks", "client", "llm_client", "python_path",
    "network", "proxy", "env", "credentials",
}


def parse_binding_llm(raw: Any, path: str = "llm") -> BindingLLM:
    data = expect_mapping(
        raw,
        path,
        allowed={
            "model_key", "provider", "model", "family", "max_output_tokens",
            "temperature", "seed",
        },
        required={"model_key", "provider", "model"},
    )
    forbidden = sorted(set(data) & _FORBIDDEN_BINDING_KEYS)
    if forbidden:
        raise SchemaError(path, f"forbidden credential/callback field(s): {', '.join(forbidden)}")
    max_output = data.get("max_output_tokens")
    if max_output is not None:
        max_output = expect_int(max_output, f"{path}.max_output_tokens", minimum=1)
    temperature = data.get("temperature")
    if temperature is not None:
        temperature = expect_float(temperature, f"{path}.temperature", minimum=0.0, maximum=2.0)
    seed = data.get("seed")
    if seed is not None:
        seed = expect_int(seed, f"{path}.seed")
    return BindingLLM(
        model_key=expect_str(data["model_key"], f"{path}.model_key", non_empty=True),
        provider=expect_str(data["provider"], f"{path}.provider", non_empty=True),
        model=expect_str(data["model"], f"{path}.model", non_empty=True),
        family=expect_optional_str(data.get("family"), f"{path}.family"),
        max_output_tokens=max_output,
        temperature=temperature,
        seed=seed,
    )


def parse_run_binding(raw: Any, path: str = "binding") -> RunBinding:
    if isinstance(raw, RunBinding):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "schema_version", "binding_id", "node_id", "kind", "llm",
            "tool_profile", "context_profile", "limits", "snapshot_handle",
            "collect_handler_id", "collect_handler_version", "participant_id",
            "role",
        },
        required={"binding_id", "node_id", "kind"},
    )
    forbidden = sorted(set(data) & _FORBIDDEN_BINDING_KEYS)
    if forbidden:
        raise SchemaError(path, f"forbidden credential/callback field(s): {', '.join(forbidden)}")
    limits_raw = expect_mapping(
        data.get("limits", {}),
        f"{path}.limits",
        allowed={"max_tokens", "max_time_s", "max_calls", "per_call_output_tokens"},
    )
    limits = BindingLimits(
        max_tokens=expect_int(limits_raw.get("max_tokens", 1), f"{path}.limits.max_tokens", minimum=0),
        max_time_s=expect_float(limits_raw.get("max_time_s", 1.0), f"{path}.limits.max_time_s", minimum=0.0),
        max_calls=expect_int(limits_raw.get("max_calls", 0), f"{path}.limits.max_calls", minimum=0),
        per_call_output_tokens=(
            expect_int(
                limits_raw.get("per_call_output_tokens"),
                f"{path}.limits.per_call_output_tokens",
                minimum=1,
            )
            if limits_raw.get("per_call_output_tokens") is not None
            else None
        ),
    )
    llm = data.get("llm")
    llm_parsed = parse_binding_llm(llm, f"{path}.llm") if llm is not None else None
    return RunBinding(
        binding_id=expect_str(data["binding_id"], f"{path}.binding_id", non_empty=True),
        node_id=expect_str(data["node_id"], f"{path}.node_id", non_empty=True),
        kind=expect_str(data["kind"], f"{path}.kind", non_empty=True),
        llm=llm_parsed,
        tool_profile=expect_str(data.get("tool_profile", "restricted_v1"), f"{path}.tool_profile"),
        context_profile=expect_str(
            data.get("context_profile", "snapshot_only_v1"), f"{path}.context_profile"
        ),
        limits=limits,
        snapshot_handle=expect_optional_str(data.get("snapshot_handle"), f"{path}.snapshot_handle"),
        collect_handler_id=expect_optional_str(
            data.get("collect_handler_id"), f"{path}.collect_handler_id"
        ),
        collect_handler_version=expect_optional_str(
            data.get("collect_handler_version"), f"{path}.collect_handler_version"
        ),
        participant_id=expect_optional_str(data.get("participant_id"), f"{path}.participant_id"),
        role=expect_optional_str(data.get("role"), f"{path}.role"),
        schema_version=expect_str(
            data.get("schema_version", BINDING_SCHEMA_VERSION), f"{path}.schema_version"
        ),
    )


@dataclass(frozen=True)
class RunInput:
    """Run metadata passed to collect handlers (never raw summary text)."""

    node_id: str
    run_id: str | None
    participant_id: str | None
    status: str
    result_ref: str | None = None
    summary_meta: Mapping[str, Any] = field(default_factory=dict)
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "run_id": self.run_id,
            "participant_id": self.participant_id,
            "status": self.status,
            "result_ref": self.result_ref,
            "summary_meta": dict(self.summary_meta),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ExpectedNode:
    node_id: str
    participant_id: str | None
    role: str | None
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "participant_id": self.participant_id,
            "role": self.role,
            "required": self.required,
        }


@dataclass(frozen=True)
class CollectInputs:
    completed: tuple[RunInput, ...]
    expected: tuple[ExpectedNode, ...]
    statuses: Mapping[str, str]
    snapshot_handle: str | None = None
    node_id: str | None = None


@dataclass(frozen=True)
class CollectResult:
    first_line: str
    result_text: str
    slots: Mapping[str, Any] = field(default_factory=dict)
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.first_line not in CLOSED_ROUTE_LABELS:
            raise ValueError(
                f"collect first_line must be one of {CLOSED_ROUTE_LABELS}, got {self.first_line!r}"
            )


@runtime_checkable
class BoundCollectHandler(Protocol):
    def __call__(self, inputs: CollectInputs) -> CollectResult: ...


__all__ = [
    "BINDING_SCHEMA_VERSION",
    "PLAN_SCHEMA_VERSION",
    "ROUTE_ANALYZE_LABEL",
    "ROUTE_STOP_LABEL",
    "CLOSED_ROUTE_LABELS",
    "BindingLLM",
    "BindingLimits",
    "CollectInputs",
    "CollectResult",
    "ExpectedNode",
    "RunBinding",
    "RunInput",
    "BoundCollectHandler",
    "parse_binding_llm",
    "parse_run_binding",
]
