"""Roster resolution and effective limit/deadline derivation (§5.3, §10.4)."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping

from agent.deliberation.models import Limits, Participant
from agent.deliberation.parsing import SchemaError, validate_segment
from agent.deliberation.policy import ProfileSpec, ResolvedProfile
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.models import resolve_model_entry
from agent.deliberation.runtime.scope import DeliberationScope
from agent.subagent.binding import BindingLimits

# Provisional generous defaults for real-model end-to-end runs (2026-12-24).
# max_calls/per_call_output_tokens are intentionally large; calibrate back down
# after real DeepSeek runs establish typical call/output usage.
DEFAULT_MAX_TOKENS = 1_000_000
DEFAULT_MAX_TIME_S = 600.0
DEFAULT_MAX_CALLS = 50
DEFAULT_FINALIZE_SLACK_S = 45.0
DEFAULT_INDEX_SLACK_S = 15.0

_PARTICIPANT_FIELDS = {
    "id", "role", "model_key", "focus", "prompt_id", "prompt_version",
    "limits", "weight", "capabilities",
}
_ANALYST_FIELDS = _PARTICIPANT_FIELDS | {"enabled"}
_REQUEST_LIMIT_FIELDS = {
    "max_active", "max_queued_runs", "max_spawns", "max_total_tokens",
    "max_total_cost_usd", "max_total_runs", "max_wall_time_s",
    "allow_oversubscription", "max_nodes", "max_runs", "recursion_limit",
    "max_fan_in",
}
_LIMIT_FIELDS = {"max_tokens", "max_time_s", "max_calls", "per_call_output_tokens"}


@dataclass(frozen=True)
class ResolvedLane:
    participant_id: str
    node_id: str
    role: str
    stage: str
    participant: Participant
    model_key: str
    provider: str
    model: str
    family: str
    binding_limits: BindingLimits
    limits: Limits
    prompt_id: str
    focus: tuple[str, ...]
    weight: float | None

    @property
    def max_output_tokens(self) -> int | None:
        return self.binding_limits.per_call_output_tokens


@dataclass(frozen=True)
class EffectiveLimits:
    max_total_tokens: int
    max_total_cost_usd: float
    max_total_runs: int
    max_wall_time_s: float
    max_active: int
    max_queued_runs: int
    max_spawns: int
    max_depth: int
    allow_oversubscription: bool
    max_nodes: int
    max_runs: int
    recursion_limit: int
    effective_spawn_bucket: int
    max_fan_in: int = 10
    per_lane: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    analyst_limits: dict[str, Any] | None = None
    derived: Mapping[str, Any] = field(default_factory=dict)
    deployment_applied: Mapping[str, Any] = field(default_factory=dict)
    system_budget_applied: Mapping[str, Any] = field(default_factory=dict)
    oversubscription: tuple[dict[str, Any], ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "deliberation.limits.v1",
            "max_total_tokens": self.max_total_tokens,
            "max_total_cost_usd": self.max_total_cost_usd,
            "max_total_runs": self.max_total_runs,
            "max_wall_time_s": self.max_wall_time_s,
            "max_active": self.max_active,
            "max_queued_runs": self.max_queued_runs,
            "max_spawns": self.max_spawns,
            "max_depth": self.max_depth,
            "allow_oversubscription": self.allow_oversubscription,
            "max_nodes": self.max_nodes,
            "max_runs": self.max_runs,
            "recursion_limit": self.recursion_limit,
            "effective_spawn_bucket": self.effective_spawn_bucket,
            "max_fan_in": self.max_fan_in,
            "per_lane": dict(self.per_lane),
            "analyst_limits": self.analyst_limits,
            "derived": dict(self.derived),
            "deployment_applied": dict(self.deployment_applied),
            "system_budget_applied": dict(self.system_budget_applied),
            "oversubscription": list(self.oversubscription),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class TimeBudget:
    max_wall_time_s: float
    batch_deadline_s: float
    index_deadline_s: float
    gather_deadline_s: float
    analyst_timeout_s: float
    finalize_slack_s: float = DEFAULT_FINALIZE_SLACK_S
    max_active: int = 2
    arm_max_time_s: float = DEFAULT_MAX_TIME_S
    formula: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_wall_time_s": self.max_wall_time_s,
            "batch_deadline_s": self.batch_deadline_s,
            "index_deadline_s": self.index_deadline_s,
            "gather_deadline_s": self.gather_deadline_s,
            "analyst_timeout_s": self.analyst_timeout_s,
            "finalize_slack_s": self.finalize_slack_s,
            "max_active": self.max_active,
            "arm_max_time_s": self.arm_max_time_s,
            "formula": self.formula,
        }


def _parse_lane_limits(
    raw: Any,
    defaults: Mapping[str, Any],
    *,
    lane: str,
) -> Limits:
    base = {
        "max_tokens": int(defaults.get("max_tokens", DEFAULT_MAX_TOKENS)),
        "max_time_s": float(defaults.get("max_time_s", DEFAULT_MAX_TIME_S)),
        "max_calls": int(defaults.get("max_calls", DEFAULT_MAX_CALLS)),
        "per_call_output_tokens": defaults.get("per_call_output_tokens"),
    }
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise DeliberationError("invalid_limits", f"{lane}.limits must be an object")
    unknown = sorted(set(raw) - _LIMIT_FIELDS)
    if unknown:
        raise DeliberationError(
            "unknown_limit_field", f"{lane}.limits unknown field(s): {', '.join(unknown)}"
        )
    merged = dict(base)
    for key in _LIMIT_FIELDS:
        if key in raw and raw[key] is not None:
            merged[key] = raw[key]
    for key in ("max_tokens", "max_calls"):
        value = merged.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise DeliberationError("invalid_limits", f"{lane}.limits.{key} must be a positive integer")
    value = merged.get("max_time_s")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
        raise DeliberationError("invalid_limits", f"{lane}.limits.max_time_s must be > 0")
    per_call = merged.get("per_call_output_tokens")
    if per_call is not None and (
        isinstance(per_call, bool) or not isinstance(per_call, int) or per_call < 1
    ):
        raise DeliberationError(
            "invalid_limits", f"{lane}.limits.per_call_output_tokens must be positive"
        )
    return Limits(
        max_tokens=int(merged["max_tokens"]),
        max_time_s=float(merged["max_time_s"]),
        max_calls=int(merged["max_calls"]),
        per_call_output_tokens=int(per_call) if per_call is not None else None,
    )


def _lane_from_config(
    raw: Mapping[str, Any],
    *,
    index: int,
    node_id: str,
    participant_id: str,
    default_role: str,
    profile: ProfileSpec,
    scope: DeliberationScope,
    stage: str,
    role_choices: tuple[str, ...],
    analyst: bool = False,
) -> ResolvedLane:
    lane_name = participant_id
    if not isinstance(raw, Mapping):
        raise DeliberationError("invalid_participant", f"{lane_name} config must be an object")
    allowed = _ANALYST_FIELDS if analyst else _PARTICIPANT_FIELDS
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise DeliberationError(
            "unknown_config_field",
            f"{lane_name}: unknown field(s): {', '.join(unknown)}",
        )
    role = raw.get("role", default_role)
    if not isinstance(role, str) or not role.strip():
        raise DeliberationError("invalid_role", f"{lane_name}.role must be a non-empty string")
    if role not in role_choices:
        raise DeliberationError(
            "unknown_role",
            f"{lane_name}.role {role!r} is not declared by profile {profile.id!r}",
        )
    focus_raw = raw.get("focus", [])
    if focus_raw is None:
        focus_raw = []
    if not isinstance(focus_raw, list) or not all(isinstance(item, str) for item in focus_raw):
        raise DeliberationError("invalid_participant", f"{lane_name}.focus must be a list of strings")
    weight = raw.get("weight")
    if weight is not None:
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise DeliberationError("invalid_participant", f"{lane_name}.weight must be a number")
        if not (0.5 <= float(weight) <= 2.0):
            raise DeliberationError("invalid_participant", f"{lane_name}.weight must be in [0.5, 2.0]")
    model_key = raw.get("model_key")
    if model_key is not None and (not isinstance(model_key, str) or not model_key.strip()):
        raise DeliberationError("invalid_participant", f"{lane_name}.model_key must be a string")
    if not model_key:
        keys = sorted(scope.models)
        if keys:
            model_key = keys[index % len(keys)] if not analyst else keys[-1]
        else:
            model_key = None
    entry = resolve_model_entry(scope, model_key, lane=lane_name)
    defaults_key = "analyst_limits" if analyst else "participant_limits"
    defaults = profile.defaults.get(defaults_key, {})
    if not isinstance(defaults, Mapping):
        defaults = {}
    limits = _parse_lane_limits(raw.get("limits"), defaults, lane=lane_name)
    prompt_id = raw.get("prompt_id") or profile.role_prompts.get(
        role,
        profile.analyst_prompt if analyst and profile.analyst_prompt else "generic.participant.v1",
    )
    if not isinstance(prompt_id, str) or not prompt_id:
        prompt_id = "generic.participant.v1"
    prompt_version = raw.get("prompt_version") or "1.0.0"
    if not isinstance(prompt_version, str):
        prompt_version = "1.0.0"
    capabilities = raw.get("capabilities")
    if capabilities is None:
        capabilities = list(profile.evidence_capabilities)
    if not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities):
        raise DeliberationError("invalid_participant", f"{lane_name}.capabilities must be list of strings")
    binding_limits = BindingLimits(
        max_tokens=limits.max_tokens or DEFAULT_MAX_TOKENS,
        max_time_s=limits.max_time_s or DEFAULT_MAX_TIME_S,
        max_calls=limits.max_calls or DEFAULT_MAX_CALLS,
        per_call_output_tokens=limits.per_call_output_tokens,
    )
    participant = Participant(
        id=participant_id,
        role=role,
        stage=stage,
        model_key=entry.key,
        provider=entry.provider,
        model=entry.model,
        family=entry.family,
        focus=tuple(focus_raw),
        prompt_id=prompt_id,
        prompt_version=prompt_version,
        schema_id=profile.output_schema,
        capabilities=tuple(capabilities),
        weight=float(weight) if weight is not None else None,
        limits=limits,
    )
    return ResolvedLane(
        participant_id=participant_id,
        node_id=node_id,
        role=role,
        stage=stage,
        participant=participant,
        model_key=entry.key,
        provider=entry.provider,
        model=entry.model,
        family=entry.family,
        binding_limits=binding_limits,
        limits=limits,
        prompt_id=prompt_id,
        focus=tuple(focus_raw),
        weight=float(weight) if weight is not None else None,
    )


def resolve_lanes(
    raw_participants: Any,
    raw_analyst: Any,
    resolved_profile: ResolvedProfile,
    scope: DeliberationScope,
) -> tuple[tuple[ResolvedLane, ...], ResolvedLane | None, tuple[str, ...]]:
    profile = resolved_profile.spec
    warnings: list[str] = []
    if raw_participants is None:
        default_count = profile.defaults.get("participants", 2)
        if isinstance(default_count, bool) or not isinstance(default_count, int) or default_count < 1:
            default_count = 2
        raw_participants = [{} for _ in range(default_count)]
    if not isinstance(raw_participants, list):
        raise DeliberationError("invalid_participants", "participants must be a list")
    if len(raw_participants) == 0:
        raise DeliberationError("participants_required", "at least one participant is required")
    n = len(raw_participants)
    if n > scope.deployment_limits.max_participants:
        raise DeliberationError(
            "max_participants_exceeded",
            f"participants count {n} exceeds deployment max_participants "
            f"{scope.deployment_limits.max_participants}",
            detail={"participants": n, "max_participants": scope.deployment_limits.max_participants},
        )
    soft_max = profile.limits.get("max_participants")
    if isinstance(soft_max, int) and n > soft_max:
        warnings.append(
            f"participants count {n} exceeds profile soft max_participants {soft_max}"
        )
    lanes: list[ResolvedLane] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_participants):
        if not isinstance(raw, Mapping):
            raise DeliberationError(
                "invalid_participant", f"participants[{index}] must be an object"
            )
        pid = raw.get("id", f"p{index + 1}")
        try:
            pid = validate_segment(pid, f"participants[{index}].id", label="participant id")
        except SchemaError as exc:
            raise DeliberationError("invalid_participant", str(exc)) from exc
        if pid in seen_ids:
            raise DeliberationError("duplicate_participant_id", f"duplicate participant id {pid!r}")
        seen_ids.add(pid)
        roles = profile.roles
        role = raw.get("role", roles[index % len(roles)])
        lane = _lane_from_config(
            raw,
            index=index,
            node_id=f"p{index + 1}",
            participant_id=pid,
            default_role=role,
            profile=profile,
            scope=scope,
            stage="independent",
            role_choices=tuple(roles),
        )
        lanes.append(lane)

    analyst_lane: ResolvedLane | None = None
    if raw_analyst is None:
        raw_analyst = {}
    if not isinstance(raw_analyst, Mapping):
        raise DeliberationError("invalid_analyst", "analyst config must be an object")
    enabled = raw_analyst.get("enabled", True)
    if not isinstance(enabled, bool):
        raise DeliberationError("invalid_analyst", "analyst.enabled must be a boolean")
    if enabled:
        analyst_id = raw_analyst.get("id", "a1")
        try:
            analyst_id = validate_segment(analyst_id, "analyst.id", label="analyst id")
        except SchemaError as exc:
            raise DeliberationError("invalid_analyst", str(exc)) from exc
        if analyst_id in seen_ids:
            raise DeliberationError("duplicate_participant_id", f"duplicate analyst id {analyst_id!r}")
        role_choices = tuple(profile.roles) + (profile.analyst_role,)
        analyst_lane = _lane_from_config(
            raw_analyst,
            index=len(lanes),
            node_id="analyst",
            participant_id=analyst_id,
            default_role=profile.analyst_role,
            profile=profile,
            scope=scope,
            stage="analyst",
            role_choices=role_choices,
            analyst=True,
        )
    return tuple(lanes), analyst_lane, tuple(warnings)


def _parse_request_limits(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise DeliberationError("invalid_limits", "limits must be an object")
    unknown = sorted(set(raw) - _REQUEST_LIMIT_FIELDS)
    if unknown:
        raise DeliberationError(
            "unknown_limit_field", f"unknown limits field(s): {', '.join(unknown)}"
        )
    parsed: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "allow_oversubscription":
            if not isinstance(value, bool):
                raise DeliberationError("invalid_limits", "limits.allow_oversubscription must be bool")
            parsed[key] = value
            continue
        if key in ("max_total_cost_usd", "max_wall_time_s"):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
                raise DeliberationError("invalid_limits", f"limits.{key} must be > 0")
            parsed[key] = float(value)
            continue
        if key == "max_queued_runs":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise DeliberationError("invalid_limits", "limits.max_queued_runs must be >= 0")
            parsed[key] = int(value)
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise DeliberationError("invalid_limits", f"limits.{key} must be a positive integer")
        parsed[key] = int(value)
    return parsed


def resolve_effective_limits(
    scope: DeliberationScope,
    profile: ProfileSpec,
    lanes: tuple[ResolvedLane, ...],
    analyst: ResolvedLane | None,
    raw_limits: Any,
    *,
    structure_estimates: Mapping[str, int],
    entry_depth: int | None = None,
    warnings: tuple[str, ...] = (),
) -> tuple[EffectiveLimits, TimeBudget]:
    request = _parse_request_limits(raw_limits)
    allow_oversub = bool(request.get("allow_oversubscription", False))
    n = len(lanes)
    analyst_enabled = analyst is not None
    minimum_runs = n + (1 if analyst_enabled else 0)
    lane_tokens = sum(lane.limits.max_tokens or DEFAULT_MAX_TOKENS for lane in lanes)
    analyst_tokens = (
        analyst.limits.max_tokens or DEFAULT_MAX_TOKENS if analyst is not None else 0
    )
    lane_sum_tokens = lane_tokens + analyst_tokens
    arm_max_time = max(lane.limits.max_time_s or DEFAULT_MAX_TIME_S for lane in lanes)
    analyst_time = analyst.limits.max_time_s or DEFAULT_MAX_TIME_S if analyst else 0.0

    max_active = request.get("max_active", min(n, 2))
    if max_active < 1 or max_active > n:
        raise DeliberationError(
            "invalid_max_active",
            f"max_active must be between 1 and N={n}, got {max_active}",
        )
    min_queued = max(0, n - max_active)
    max_queued = request.get("max_queued_runs", min_queued)
    if max_queued < min_queued:
        raise DeliberationError(
            "invalid_max_queued_runs",
            f"max_queued_runs must be >= {min_queued} for N={n}, max_active={max_active}",
        )
    max_spawns = request.get("max_spawns", 2 * n + 2)
    profile_max_fan_in = profile.limits.get("max_fan_in", 10)
    if isinstance(profile_max_fan_in, bool) or not isinstance(profile_max_fan_in, int) or profile_max_fan_in < 2:
        profile_max_fan_in = 10
    max_fan_in = request.get("max_fan_in", profile_max_fan_in)
    if isinstance(max_fan_in, bool) or not isinstance(max_fan_in, int) or max_fan_in < 2:
        raise DeliberationError("invalid_max_fan_in", "limits.max_fan_in must be an integer >= 2")
    waves = math.ceil(n / max_active)
    index_deadline = float(waves * arm_max_time + DEFAULT_INDEX_SLACK_S)
    wall_default = float(index_deadline + analyst_time + DEFAULT_FINALIZE_SLACK_S)
    derived = {
        "max_total_tokens": lane_sum_tokens,
        "max_total_runs": minimum_runs,
        "index_deadline_s": index_deadline,
        "max_wall_time_s": wall_default,
        "formula_wall": (
            f"ceil(N/max_active)*max(arm max_time_s)+15"
            f"{'+analyst.max_time_s' if analyst_enabled else ''}+45 = "
            f"ceil({n}/{max_active})*{arm_max_time:g}+15"
            f"{'+' + format(analyst_time, 'g') if analyst_enabled else ''}+45 = {wall_default:g}s"
        ),
        "max_active": max_active,
        "max_queued_runs": max_queued,
        "max_spawns": max_spawns,
        "max_fan_in": max_fan_in,
        "max_depth": (entry_depth if entry_depth is not None else scope.entry_depth) + 1,
    }
    deployment = scope.deployment_limits
    system_budget = scope.system_budget or {}
    oversub: list[dict[str, Any]] = []
    warning_list = list(getattr(scope, "_warnings", ())) if hasattr(scope, "_warnings") else []
    warning_list.extend(warnings)
    applied: dict[str, Any] = {}
    sys_applied: dict[str, Any] = {}

    def _resolve_dimension(
        name: str,
        *,
        explicit: Any,
        derived_value: Any,
        min_required: Any,
        deployment_value: Any,
        system_value: Any,
        is_int: bool,
    ) -> Any:
        candidate = explicit if explicit is not None else derived_value
        if explicit is not None and deployment_value is not None and explicit > deployment_value:
            raise DeliberationError(
                "limit_exceeds_deployment",
                f"{name} request {explicit} exceeds deployment ceiling {deployment_value}",
                detail={"field": name, "requested": explicit, "deployment": deployment_value},
            )
        if deployment_value is not None and candidate > deployment_value:
            applied[name] = {"deployment_ceiling": deployment_value, "derived": candidate}
            candidate = deployment_value
        if system_value not in (None, 0, 0.0) and candidate > system_value:
            sys_applied[name] = {"system_budget_ceiling": system_value, "candidate": candidate}
            candidate = system_value
        if min_required is not None and candidate < min_required:
            if not allow_oversub:
                raise DeliberationError(
                    "limit_oversubscription_rejected",
                    f"{name} {candidate} is below required {min_required}; "
                    "raise the limit or set allow_oversubscription: true",
                    detail={
                        "field": name,
                        "effective": candidate,
                        "required": min_required,
                        "allow_oversubscription": False,
                    },
                )
            oversub.append(
                {
                    "field": name,
                    "effective": candidate,
                    "required": min_required,
                    "reason": "allow_oversubscription",
                    "affected_arms": [
                        *[lane.node_id for lane in lanes],
                        *(["analyst"] if analyst_enabled else []),
                    ],
                }
            )
        return int(candidate) if is_int else float(candidate)

    max_total_tokens = _resolve_dimension(
        "max_total_tokens",
        explicit=request.get("max_total_tokens"),
        derived_value=lane_sum_tokens,
        min_required=lane_sum_tokens,
        deployment_value=deployment.max_total_tokens,
        system_value=system_budget.get("max_total_tokens", 0),
        is_int=True,
    )
    max_total_runs = _resolve_dimension(
        "max_total_runs",
        explicit=request.get("max_total_runs"),
        derived_value=minimum_runs,
        min_required=minimum_runs,
        deployment_value=deployment.max_total_runs,
        system_value=system_budget.get("max_total_runs", 0),
        is_int=True,
    )
    max_wall_time_s = _resolve_dimension(
        "max_wall_time_s",
        explicit=request.get("max_wall_time_s"),
        derived_value=wall_default,
        min_required=wall_default,
        deployment_value=deployment.max_wall_time_s,
        system_value=system_budget.get("max_wall_time_s", 0),
        is_int=False,
    )
    explicit_cost = request.get("max_total_cost_usd")
    if explicit_cost is None and deployment.max_total_cost_usd is None:
        raise DeliberationError(
            "missing_cost_limit",
            "max_total_cost_usd is not configured in request or deployment default",
        )
    if (
        explicit_cost is not None
        and deployment.max_total_cost_usd is not None
        and explicit_cost > deployment.max_total_cost_usd
    ):
        raise DeliberationError(
            "limit_exceeds_deployment",
            f"max_total_cost_usd request {explicit_cost} exceeds deployment ceiling "
            f"{deployment.max_total_cost_usd}",
            detail={
                "field": "max_total_cost_usd",
                "requested": explicit_cost,
                "deployment": deployment.max_total_cost_usd,
            },
        )
    cost_candidate = (
        float(explicit_cost) if explicit_cost is not None else float(deployment.max_total_cost_usd)
    )
    system_cost = float(system_budget.get("max_total_cost_usd", 0.0) or 0.0)
    if system_cost > 0 and cost_candidate > system_cost:
        sys_applied["max_total_cost_usd"] = {
            "system_budget_ceiling": system_cost,
            "candidate": cost_candidate,
        }
        cost_candidate = system_cost
    if not math.isfinite(cost_candidate) or cost_candidate <= 0:
        raise DeliberationError("invalid_limits", "max_total_cost_usd must be a positive finite value")
    max_total_cost_usd = cost_candidate

    estimates = structure_estimates or {}
    node_count = int(estimates.get("node_count", n + 4))
    structure = scope.structure_limits or {}
    max_nodes = request.get("max_nodes", int(structure.get("max_nodes", 200)))
    if node_count > max_nodes:
        raise DeliberationError(
            "graph_limit_rejected",
            f"graph requires {node_count} nodes, exceeding max_nodes {max_nodes}",
            detail={"field": "max_nodes", "required": node_count, "configured": max_nodes},
        )
    configured_max_runs = int(
        request.get("max_runs", int(structure.get("max_runs", 300)))
    )
    if configured_max_runs < max_total_runs:
        raise DeliberationError(
            "graph_limit_rejected",
            f"max_runs {configured_max_runs} is below max_total_runs {max_total_runs}",
            detail={
                "field": "max_runs",
                "required": max_total_runs,
                "configured": configured_max_runs,
            },
        )
    recursion_limit = int(request.get("recursion_limit", int(structure.get("recursion_limit", 100))))
    required_steps = node_count + 2
    if recursion_limit < required_steps:
        raise DeliberationError(
            "graph_limit_rejected",
            f"recursion_limit {recursion_limit} is too small for {node_count} nodes "
            f"(requires >= {required_steps})",
            detail={
                "field": "recursion_limit",
                "required": required_steps,
                "configured": recursion_limit,
            },
        )
    max_depth = int(entry_depth if entry_depth is not None else scope.entry_depth) + 1
    if max_depth < 1:
        raise DeliberationError("invalid_max_depth", "derived max_depth must be >= 1")
    soft_max = profile.limits.get("max_participants")
    if isinstance(soft_max, int) and n > soft_max:
        warning_list.append(
            f"participants count {n} exceeds profile soft max_participants {soft_max}"
        )

    effective = EffectiveLimits(
        max_total_tokens=max_total_tokens,
        max_total_cost_usd=max_total_cost_usd,
        max_total_runs=max_total_runs,
        max_wall_time_s=max_wall_time_s,
        max_active=max_active,
        max_queued_runs=max_queued,
        max_spawns=max_spawns,
        max_depth=max_depth,
        allow_oversubscription=allow_oversub,
        max_nodes=max_nodes,
        max_runs=max_total_runs,
        recursion_limit=recursion_limit,
        effective_spawn_bucket=2 * max_total_runs,
        max_fan_in=max_fan_in,
        per_lane={
            lane.participant_id: {
                "node_id": lane.node_id,
                "role": lane.role,
                "model_key": lane.model_key,
                "provider": lane.provider,
                "model": lane.model,
                "family": lane.family,
                "limits": lane.binding_limits.to_dict(),
            }
            for lane in lanes
        },
        analyst_limits=(
            {
                "node_id": "analyst",
                "participant_id": analyst.participant_id,
                "role": analyst.role,
                "model_key": analyst.model_key,
                "provider": analyst.provider,
                "model": analyst.model,
                "family": analyst.family,
                "limits": analyst.binding_limits.to_dict(),
            }
            if analyst is not None
            else None
        ),
        derived=derived,
        deployment_applied=applied,
        system_budget_applied=sys_applied,
        oversubscription=tuple(oversub),
        warnings=tuple(dict.fromkeys(warning_list)),
    )
    time_budget = TimeBudget(
        max_wall_time_s=max_wall_time_s,
        batch_deadline_s=max_wall_time_s,
        index_deadline_s=index_deadline,
        gather_deadline_s=index_deadline,
        analyst_timeout_s=analyst_time,
        finalize_slack_s=DEFAULT_FINALIZE_SLACK_S,
        max_active=max_active,
        arm_max_time_s=arm_max_time,
        formula=derived["formula_wall"],
    )
    return effective, time_budget


__all__ = [
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_MAX_TIME_S",
    "DEFAULT_MAX_CALLS",
    "EffectiveLimits",
    "ResolvedLane",
    "TimeBudget",
    "resolve_effective_limits",
    "resolve_lanes",
]
