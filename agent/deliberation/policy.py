"""Profile, checker and decision-policy declarations (pure core).

Profiles are declarative data + trusted component references.  The core only
validates declared structures; it never imports an application profile pack.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from agent.deliberation.canonical import canonical_digest, canonical_json, normalize_text
from agent.deliberation.parsing import (
    SchemaError,
    expect_bool,
    expect_enum,
    expect_json,
    expect_list,
    expect_mapping,
    expect_optional_json,
    expect_optional_str,
    expect_str,
    expect_str_list,
    validate_closed_schema,
    validate_segment,
)

PROFILE_SCHEMA_VERSION = "deliberation.profile.v1"
MAX_SCHEMA_DEPTH = 12
MAX_SCHEMA_NODES = 2000
MAX_PROFILE_BYTES = 256 * 1024

VERIFICATION_VALUES = (
    "verified_true",
    "verified_false",
    "likely_true",
    "likely_false",
    "disputed",
    "unsubstantiated",
)
ASSERTION_EXPECTATIONS = ("holds", "not_holds")
ASSERTION_ROLES = ("finding", "consequence", "condition", "assumption")

_CONDITION_TYPES = {
    "all",
    "any_of",
    "not",
    "impact_in",
    "claim_type_in",
    "criterion_priority_in",
    "extension_equals",
    "no_unresolved_roles",
    "verified_assertion_in_claim",
    "has_assertion_in_claim",
    "completeness_in",
    "min_options",
}
_RECOMMENDATION_CONDITION_TYPES = _CONDITION_TYPES | {
    "any_option_hard_violated",
    "all_options_hard_violated",
    "no_independent_alternative",
    "any_hard_unknown",
    "unresolved_tradeoff",
    "all_hard_met",
}


@dataclass(frozen=True)
class PredicateSpec:
    predicate: str
    params_schema: Mapping[str, Any] = field(default_factory=dict)
    scope_schema: Mapping[str, Any] | None = None
    applicable_scope: Any = None
    allowed_roles: tuple[str, ...] = ()
    allowed_uses: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "predicate": self.predicate,
            "params_schema": dict(self.params_schema),
            "scope_schema": dict(self.scope_schema) if self.scope_schema is not None else None,
            "applicable_scope": self.applicable_scope,
            "allowed_roles": list(self.allowed_roles),
            "allowed_uses": list(self.allowed_uses),
        }


@dataclass(frozen=True)
class CheckerSpec:
    check_id: str
    checker_version: str
    predicates: tuple[PredicateSpec, ...]
    capability_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "check_id": self.check_id,
            "checker_version": self.checker_version,
            "predicates": [item.to_dict() for item in self.predicates],
        }
        if self.capability_id is not None:
            data["capability_id"] = self.capability_id
        return data

    def predicate(self, name: str) -> PredicateSpec | None:
        for item in self.predicates:
            if item.predicate == name:
                return item
        return None

    @property
    def predicates_by_name(self) -> dict[str, PredicateSpec]:
        return {item.predicate: item for item in self.predicates}


@dataclass(frozen=True)
class Grant:
    disposition: str
    check_id: str
    predicate: str
    role: str
    expected: str
    allowed_verifications: tuple[str, ...]
    required_conditions: tuple[Any, ...] = ()
    grant_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "disposition": self.disposition,
            "check_id": self.check_id,
            "predicate": self.predicate,
            "role": self.role,
            "expected": self.expected,
            "allowed_verifications": list(self.allowed_verifications),
            "required_conditions": list(self.required_conditions),
        }
        if self.grant_id is not None:
            data["id"] = self.grant_id
        return data

    @property
    def rule_id(self) -> str:
        if self.grant_id:
            return self.grant_id
        return f"grant:{self.disposition}:{self.check_id}:{self.predicate}:{self.role}:{self.expected}"


@dataclass(frozen=True)
class RecommendationRule:
    rule_id: str
    when: Mapping[str, Any]
    verdict: str
    text: str
    candidate_options: tuple[str, ...] = ()
    requires_complete: bool = True
    rationale: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.rule_id,
            "when": dict(self.when),
            "verdict": self.verdict,
            "text": self.text,
            "candidate_options": list(self.candidate_options),
            "requires_complete": self.requires_complete,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class EvidenceRule:
    """One declarative rule for which verified facts may fill a criterion cell."""
    check_id: str
    predicate: str
    role: str
    expected: str
    allowed_verifications: tuple[str, ...] = ("verified_true",)
    criterion_ids: tuple[str, ...] = ()
    criterion_check_ids: tuple[str, ...] = ()
    rule_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "check_id": self.check_id,
            "predicate": self.predicate,
            "role": self.role,
            "expected": self.expected,
            "allowed_verifications": list(self.allowed_verifications),
            "criterion_ids": list(self.criterion_ids),
            "criterion_check_ids": list(self.criterion_check_ids),
        }
        if self.rule_id is not None:
            data["id"] = self.rule_id
        return data

    @property
    def identity(self) -> str:
        return self.rule_id or f"evidence:{self.check_id}:{self.predicate}:{self.role}:{self.expected}"


@dataclass(frozen=True)
class DecisionPolicy:
    id: str
    version: str
    grants: tuple[Grant, ...] = ()
    fallback: str | None = None
    human_disposition: str | None = None
    actions: Mapping[str, str] = field(default_factory=dict)
    recommendation_rules: tuple[RecommendationRule, ...] = ()
    evidence_rules: tuple[EvidenceRule, ...] = ()
    likely_false_dispositions: tuple[str, ...] = ()
    ignorable_dispositions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "grants": [item.to_dict() for item in self.grants],
            "fallback": self.fallback,
            "human_disposition": self.human_disposition,
            "actions": dict(self.actions),
            "recommendation_rules": [item.to_dict() for item in self.recommendation_rules],
            "evidence_rules": [item.to_dict() for item in self.evidence_rules],
            "likely_false_dispositions": list(self.likely_false_dispositions),
            "ignorable_dispositions": list(self.ignorable_dispositions),
        }


@dataclass(frozen=True)
class ProfileSpec:
    id: str
    version: str
    description: str
    input_adapter: str
    input_schema: str
    roles: tuple[str, ...]
    analyst_role: str
    output_schema: str
    object_ref_schema: str
    object_kinds: tuple[str, ...]
    categories: tuple[str, ...]
    criteria: tuple[Any, ...]
    evidence_capabilities: tuple[str, ...]
    verification_rules: tuple[str, ...]
    conflict_rules: tuple[str, ...]
    decision_policy: Any  # str component id or inline mapping
    report_template: str
    object_text_reader: str | None = None
    search_scope: str | None = None
    impact_scale: tuple[str, ...] = ()
    dispositions: tuple[str, ...] = ()
    debate_trigger_impacts: tuple[str, ...] = ()
    grouping_policy: str | None = None
    defaults: Mapping[str, Any] = field(default_factory=dict)
    limits: Mapping[str, Any] = field(default_factory=dict)
    role_prompts: Mapping[str, str] = field(default_factory=dict)
    analyst_prompt: str | None = None
    verified_material_sources: tuple[str, ...] = ()
    object_aliases: Mapping[str, str] = field(default_factory=dict)
    claim_extension_schema: Mapping[str, Any] | None = None
    option_extension_schema: Mapping[str, Any] | None = None
    schema_version: str = PROFILE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "id": self.id,
            "version": self.version,
            "description": self.description,
            "input_adapter": self.input_adapter,
            "input_schema": self.input_schema,
            "roles": list(self.roles),
            "analyst_role": self.analyst_role,
            "output_schema": self.output_schema,
            "object_ref_schema": self.object_ref_schema,
            "object_text_reader": self.object_text_reader,
            "search_scope": self.search_scope,
            "object_kinds": list(self.object_kinds),
            "categories": list(self.categories),
            "criteria": list(self.criteria),
            "impact_scale": list(self.impact_scale),
            "dispositions": list(self.dispositions),
            "debate_trigger_impacts": list(self.debate_trigger_impacts),
            "evidence_capabilities": list(self.evidence_capabilities),
            "verification_rules": list(self.verification_rules),
            "conflict_rules": list(self.conflict_rules),
            "grouping_policy": self.grouping_policy,
            "decision_policy": self.decision_policy,
            "report_template": self.report_template,
            "defaults": dict(self.defaults),
            "limits": dict(self.limits),
            "role_prompts": dict(self.role_prompts),
            "analyst_prompt": self.analyst_prompt,
            "verified_material_sources": list(self.verified_material_sources),
            "object_aliases": dict(self.object_aliases),
            "claim_extension_schema": (
                dict(self.claim_extension_schema)
                if self.claim_extension_schema is not None
                else None
            ),
            "option_extension_schema": (
                dict(self.option_extension_schema)
                if self.option_extension_schema is not None
                else None
            ),
        }
        return data

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict())


@dataclass(frozen=True)
class ResolvedPolicy:
    profile_id: str
    profile_version: str
    profile_digest: str
    object_ref_schema: str
    object_text_reader: str | None
    search_scope: str | None
    object_kinds: tuple[str, ...]
    categories: tuple[str, ...]
    impact_scale: tuple[str, ...]
    dispositions: tuple[str, ...]
    checkers: tuple[CheckerSpec, ...]
    decision_policy: DecisionPolicy
    verified_material_sources: tuple[str, ...] = ()
    object_aliases: Mapping[str, str] = field(default_factory=dict)
    exact_key_experiment: bool = False
    max_links: int = 24
    max_group_members: int = 64
    report_template: str = "generic_decision_v1"
    grouping_policy: str | None = None
    profile_limits: Mapping[str, Any] = field(default_factory=dict)

    def checker(self, check_id: str, version: str | None = None) -> CheckerSpec | None:
        for item in self.checkers:
            if item.check_id != check_id:
                continue
            if version is not None and item.checker_version != version:
                continue
            return item
        return None

    def checkers_declaring(self, predicate: str) -> tuple[CheckerSpec, ...]:
        return tuple(
            checker
            for checker in self.checkers
            if checker.predicate(predicate) is not None
        )

    def predicate_spec(self, predicate: str) -> PredicateSpec | None:
        for checker in self.checkers:
            spec = checker.predicate(predicate)
            if spec is not None:
                return spec
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": {
                "id": self.profile_id,
                "version": self.profile_version,
                "digest": self.profile_digest,
            },
            "profile_id": self.profile_id,
            "profile_version": self.profile_version,
            "profile_digest": self.profile_digest,
            "object_ref_schema": self.object_ref_schema,
            "object_text_reader": self.object_text_reader,
            "search_scope": self.search_scope,
            "object_kinds": list(self.object_kinds),
            "categories": list(self.categories),
            "impact_scale": list(self.impact_scale),
            "dispositions": list(self.dispositions),
            "checkers": [item.to_dict() for item in self.checkers],
            "decision_policy": self.decision_policy.to_dict(),
            "verified_material_sources": list(self.verified_material_sources),
            "object_aliases": dict(self.object_aliases),
            "exact_key_experiment": self.exact_key_experiment,
            "max_links": self.max_links,
            "max_group_members": self.max_group_members,
            "report_template": self.report_template,
            "grouping_policy": self.grouping_policy,
            "profile_limits": dict(self.profile_limits),
        }


@dataclass
class TrustedComponents:
    """Trusted built-in component registry used during profile resolution.

    The core only stores opaque component handles and the declarative checker
    specs used for validation; runtime composition invokes the handles.
    """

    input_adapters: dict[str, Any] = field(default_factory=dict)
    input_schemas: dict[str, Any] = field(default_factory=dict)
    output_schemas: dict[str, Any] = field(default_factory=dict)
    object_ref_schemas: dict[str, Any] = field(default_factory=dict)
    object_text_readers: dict[str, Any] = field(default_factory=dict)
    search_scopes: dict[str, Any] = field(default_factory=dict)
    evidence_checkers: dict[str, Any] = field(default_factory=dict)
    checker_specs: dict[str, CheckerSpec] = field(default_factory=dict)
    capability_checkers: dict[str, str] = field(default_factory=dict)
    decision_policies: dict[str, DecisionPolicy] = field(default_factory=dict)
    report_templates: dict[str, Any] = field(default_factory=dict)
    grouping_policies: dict[str, Any] = field(default_factory=dict)
    roles: dict[str, Any] = field(default_factory=dict)

    def register_checker(self, capability_id: str, spec: CheckerSpec, adapter: Any = None) -> None:
        if capability_id in self.capability_checkers:
            existing = self.capability_checkers[capability_id]
            if existing != spec.check_id:
                raise ValueError(
                    f"capability {capability_id!r} already registered to checker {existing!r}"
                )
        for key in self.checker_specs:
            existing = self.checker_specs[key]
            if existing.check_id == spec.check_id and existing.checker_version == spec.checker_version:
                if key != capability_id:
                    raise ValueError(
                        f"checker {spec.check_id}@{spec.checker_version} already registered as {key!r}"
                    )
        self.checker_specs[capability_id] = spec
        self.capability_checkers[capability_id] = spec.check_id
        if adapter is not None:
            self.evidence_checkers[capability_id] = adapter


@dataclass(frozen=True)
class ResolvedProfile:
    spec: ProfileSpec
    policy: ResolvedPolicy


class ProfileRegistry:
    """Explicitly registered profiles (no directory scanning here)."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], ResolvedProfile] = {}
        self._builtin_ids: set[str] = set()
        self._registered_ids: set[str] = set()

    def register(
        self,
        spec: ProfileSpec,
        components: TrustedComponents,
        *,
        builtin: bool = False,
    ) -> ResolvedProfile:
        key = (spec.id, spec.version)
        if key in self._entries:
            raise ValueError(f"duplicate profile registration: {spec.id}@{spec.version}")
        if not builtin and spec.id in self._builtin_ids:
            raise ValueError(f"profile {spec.id!r} attempts to override a built-in profile")
        resolved = _resolve_profile(spec, components)
        self._entries[key] = resolved
        self._registered_ids.add(spec.id)
        if builtin:
            self._builtin_ids.add(spec.id)
        return resolved

    def resolve(self, profile_id: str, version: str) -> ResolvedProfile:
        entry = self._entries.get((profile_id, version))
        if entry is None:
            raise KeyError(f"unknown profile {profile_id!r}@{version!r}")
        return entry

    def list_profiles(self) -> list[dict[str, Any]]:
        return [
            {
                "id": resolved.spec.id,
                "version": resolved.spec.version,
                "description": resolved.spec.description,
                "digest": resolved.spec.digest,
            }
            for _, resolved in sorted(self._entries.items())
        ]

    def has(self, profile_id: str, version: str) -> bool:
        return (profile_id, version) in self._entries


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_profile_spec(raw: Any, *, path: str = "profile") -> ProfileSpec:
    data = expect_mapping(
        raw,
        path,
        allowed={
            "schema_version", "id", "version", "description", "input_adapter",
            "input_schema", "roles", "analyst_role", "output_schema",
            "object_ref_schema", "object_text_reader", "search_scope",
            "object_kinds", "categories", "criteria", "impact_scale",
            "dispositions", "debate_trigger_impacts", "evidence_capabilities",
            "verification_rules", "conflict_rules", "grouping_policy",
            "decision_policy", "report_template", "defaults", "limits",
            "role_prompts", "analyst_prompt", "verified_material_sources",
            "object_aliases", "claim_extension_schema", "option_extension_schema",
        },
        required={
            "schema_version", "id", "version", "description", "input_adapter",
            "input_schema", "roles", "analyst_role", "output_schema",
            "object_ref_schema", "object_kinds", "categories", "criteria",
            "evidence_capabilities", "verification_rules", "conflict_rules",
            "decision_policy", "report_template",
        },
    )
    schema_version = expect_str(data["schema_version"], f"{path}.schema_version")
    if schema_version != PROFILE_SCHEMA_VERSION:
        raise SchemaError(
            f"{path}.schema_version",
            f"unsupported profile schema {schema_version!r}; expected {PROFILE_SCHEMA_VERSION!r}",
        )
    profile_id = validate_segment(data["id"], f"{path}.id", label="profile id")
    version = expect_str(data["version"], f"{path}.version", non_empty=True)
    roles = expect_str_list(data["roles"], f"{path}.roles")
    if not roles:
        raise SchemaError(f"{path}.roles", "must declare at least one role")
    if len(set(roles)) != len(roles):
        raise SchemaError(f"{path}.roles", "duplicate role")
    object_kinds = expect_str_list(data["object_kinds"], f"{path}.object_kinds")
    categories = expect_str_list(data["categories"], f"{path}.categories")
    criteria_raw = data["criteria"]
    criteria_list = expect_list(criteria_raw, f"{path}.criteria")
    criteria = tuple(expect_json(item, f"{path}.criteria[{i}]") for i, item in enumerate(criteria_list))
    impact_scale = expect_str_list(data.get("impact_scale"), f"{path}.impact_scale")
    dispositions = expect_str_list(data.get("dispositions"), f"{path}.dispositions")
    debate_impacts = expect_str_list(
        data.get("debate_trigger_impacts"), f"{path}.debate_trigger_impacts"
    )
    if debate_impacts and not set(debate_impacts).issubset(set(impact_scale)):
        raise SchemaError(
            f"{path}.debate_trigger_impacts",
            "must be a subset of impact_scale",
        )
    defaults = expect_mapping(data.get("defaults", {}), f"{path}.defaults")
    _validate_defaults(defaults, f"{path}.defaults")
    limits = expect_mapping(data.get("limits", {}), f"{path}.limits")
    _validate_profile_limits(limits, f"{path}.limits")
    role_prompts = expect_mapping(data.get("role_prompts", {}), f"{path}.role_prompts")
    role_prompts_clean = {
        expect_str(k, f"{path}.role_prompts key", non_empty=True): expect_str(
            v, f"{path}.role_prompts.{k}", non_empty=True
        )
        for k, v in role_prompts.items()
    }
    unknown_prompt_roles = sorted(set(role_prompts_clean) - set(roles) - {data["analyst_role"]})
    if unknown_prompt_roles:
        raise SchemaError(
            f"{path}.role_prompts",
            f"unknown role prompt(s): {', '.join(unknown_prompt_roles)}",
        )
    aliases_raw = expect_mapping(data.get("object_aliases", {}), f"{path}.object_aliases")
    aliases = {
        expect_str(k, f"{path}.object_aliases key", non_empty=True): expect_str(
            v, f"{path}.object_aliases.{k}", non_empty=True
        )
        for k, v in aliases_raw.items()
    }
    claim_ext_schema = data.get("claim_extension_schema")
    if claim_ext_schema is not None:
        claim_ext_schema = expect_mapping(claim_ext_schema, f"{path}.claim_extension_schema")
        _validate_schema_tree(claim_ext_schema, f"{path}.claim_extension_schema")
    option_ext_schema = data.get("option_extension_schema")
    if option_ext_schema is not None:
        option_ext_schema = expect_mapping(option_ext_schema, f"{path}.option_extension_schema")
        _validate_schema_tree(option_ext_schema, f"{path}.option_extension_schema")

    decision_policy_raw = data["decision_policy"]
    if not isinstance(decision_policy_raw, (str, Mapping)):
        raise SchemaError(f"{path}.decision_policy", "must be a policy id or declaration object")

    return ProfileSpec(
        schema_version=schema_version,
        id=profile_id,
        version=version,
        description=expect_str(data["description"], f"{path}.description"),
        input_adapter=expect_str(data["input_adapter"], f"{path}.input_adapter", non_empty=True),
        input_schema=expect_str(data["input_schema"], f"{path}.input_schema", non_empty=True),
        roles=roles,
        analyst_role=expect_str(data["analyst_role"], f"{path}.analyst_role", non_empty=True),
        output_schema=expect_str(data["output_schema"], f"{path}.output_schema", non_empty=True),
        object_ref_schema=expect_str(
            data["object_ref_schema"], f"{path}.object_ref_schema", non_empty=True
        ),
        object_text_reader=expect_optional_str(
            data.get("object_text_reader"), f"{path}.object_text_reader"
        ),
        search_scope=expect_optional_str(data.get("search_scope"), f"{path}.search_scope"),
        object_kinds=object_kinds,
        categories=categories,
        criteria=criteria,
        impact_scale=impact_scale,
        dispositions=dispositions,
        debate_trigger_impacts=debate_impacts,
        evidence_capabilities=expect_str_list(
            data["evidence_capabilities"], f"{path}.evidence_capabilities"
        ),
        verification_rules=expect_str_list(
            data["verification_rules"], f"{path}.verification_rules"
        ),
        conflict_rules=expect_str_list(data["conflict_rules"], f"{path}.conflict_rules"),
        grouping_policy=expect_optional_str(data.get("grouping_policy"), f"{path}.grouping_policy"),
        decision_policy=(
            decision_policy_raw.strip()
            if isinstance(decision_policy_raw, str)
            else dict(decision_policy_raw)
        ),
        report_template=expect_str(
            data["report_template"], f"{path}.report_template", non_empty=True
        ),
        defaults=dict(defaults),
        limits=dict(limits),
        role_prompts=role_prompts_clean,
        analyst_prompt=expect_optional_str(data.get("analyst_prompt"), f"{path}.analyst_prompt"),
        verified_material_sources=expect_str_list(
            data.get("verified_material_sources"), f"{path}.verified_material_sources"
        ),
        object_aliases=aliases,
        claim_extension_schema=claim_ext_schema,
        option_extension_schema=option_ext_schema,
    )


def _validate_defaults(defaults: Mapping[str, Any], path: str) -> None:
    allowed = {"participants", "debate", "participant_limits", "analyst_limits"}
    unknown = sorted(set(defaults) - allowed)
    if unknown:
        raise SchemaError(path, f"unknown field(s): {', '.join(unknown)}")
    if "participants" in defaults:
        value = defaults["participants"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise SchemaError(f"{path}.participants", "must be a positive integer")
    if "debate" in defaults:
        expect_bool(defaults["debate"], f"{path}.debate")


def _validate_profile_limits(limits: Mapping[str, Any], path: str) -> None:
    allowed = {
        "max_participants", "max_claims", "max_options", "max_evidence_requests",
        "max_output_bytes", "max_links", "max_group_members", "max_packet_claims",
        "max_fan_in",
    }
    unknown = sorted(set(limits) - allowed)
    if unknown:
        raise SchemaError(path, f"unknown field(s): {', '.join(unknown)}")
    for key, value in limits.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise SchemaError(f"{path}.{key}", "must be a positive integer")


def _validate_schema_tree(schema: Any, path: str, *, depth: int = 0, budget: list[int] | None = None) -> None:
    if budget is None:
        budget = [MAX_SCHEMA_NODES]
    budget[0] -= 1
    if budget[0] < 0:
        raise SchemaError(path, "schema is too large")
    if depth > MAX_SCHEMA_DEPTH:
        raise SchemaError(path, "schema nesting is too deep")
    if not isinstance(schema, Mapping):
        raise SchemaError(path, "schema declaration must be an object")
    allowed = {
        "type", "properties", "required", "additionalProperties", "enum", "const",
        "items", "minItems", "maxItems", "minimum", "maximum", "minLength",
        "maxLength", "pattern", "anyOf", "description", "title",
    }
    unknown = sorted(set(schema) - allowed)
    if unknown:
        raise SchemaError(path, f"unsupported schema keyword(s): {', '.join(unknown)}")
    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, Mapping):
            raise SchemaError(f"{path}.properties", "must be an object")
        for key, item in props.items():
            _validate_schema_tree(item, f"{path}.properties.{key}", depth=depth + 1, budget=budget)
    if "items" in schema and isinstance(schema["items"], Mapping):
        _validate_schema_tree(schema["items"], f"{path}.items", depth=depth + 1, budget=budget)
    if "anyOf" in schema:
        branches = schema["anyOf"]
        if not isinstance(branches, list) or not branches:
            raise SchemaError(f"{path}.anyOf", "must be a non-empty list")
        for index, branch in enumerate(branches):
            _validate_schema_tree(branch, f"{path}.anyOf[{index}]", depth=depth + 1, budget=budget)
    if "additionalProperties" in schema:
        ap = schema["additionalProperties"]
        if not isinstance(ap, (bool, Mapping)):
            raise SchemaError(f"{path}.additionalProperties", "must be boolean or schema object")
        if isinstance(ap, Mapping):
            _validate_schema_tree(ap, f"{path}.additionalProperties", depth=depth + 1, budget=budget)


def parse_checker_spec(raw: Any, *, path: str = "checker") -> CheckerSpec:
    data = expect_mapping(
        raw,
        path,
        allowed={"check_id", "checker_version", "predicates", "capability_id"},
        required={"check_id", "checker_version", "predicates"},
    )
    predicates_raw = expect_list(data["predicates"], f"{path}.predicates")
    predicates: list[PredicateSpec] = []
    seen: set[str] = set()
    for index, item in enumerate(predicates_raw):
        predicate = _parse_predicate_spec(item, f"{path}.predicates[{index}]")
        if predicate.predicate in seen:
            raise SchemaError(f"{path}.predicates", f"duplicate predicate {predicate.predicate!r}")
        seen.add(predicate.predicate)
        predicates.append(predicate)
    if not predicates:
        raise SchemaError(f"{path}.predicates", "must declare at least one predicate")
    return CheckerSpec(
        check_id=expect_str(data["check_id"], f"{path}.check_id", non_empty=True),
        checker_version=expect_str(
            data["checker_version"], f"{path}.checker_version", non_empty=True
        ),
        predicates=tuple(predicates),
        capability_id=expect_optional_str(data.get("capability_id"), f"{path}.capability_id"),
    )


def _parse_predicate_spec(raw: Any, path: str) -> PredicateSpec:
    data = expect_mapping(
        raw,
        path,
        allowed={
            "predicate", "params_schema", "scope_schema", "applicable_scope",
            "allowed_roles", "allowed_uses",
        },
        required={"predicate", "params_schema"},
    )
    params_schema = expect_mapping(data["params_schema"], f"{path}.params_schema")
    _validate_schema_tree(params_schema, f"{path}.params_schema")
    scope_schema = data.get("scope_schema")
    if scope_schema is not None:
        scope_schema = expect_mapping(scope_schema, f"{path}.scope_schema")
        _validate_schema_tree(scope_schema, f"{path}.scope_schema")
    applicable_scope = expect_optional_json(data.get("applicable_scope"), f"{path}.applicable_scope")
    allowed_roles = expect_str_list(data.get("allowed_roles"), f"{path}.allowed_roles")
    allowed_uses = expect_str_list(data.get("allowed_uses"), f"{path}.allowed_uses")
    return PredicateSpec(
        predicate=expect_str(data["predicate"], f"{path}.predicate", non_empty=True),
        params_schema=params_schema,
        scope_schema=scope_schema,
        applicable_scope=applicable_scope,
        allowed_roles=allowed_roles,
        allowed_uses=allowed_uses,
    )


def parse_decision_policy(raw: Any, *, path: str = "decision_policy") -> DecisionPolicy:
    data = expect_mapping(
        raw,
        path,
        allowed={
            "id", "version", "grants", "fallback", "human_disposition", "actions",
            "recommendation_rules", "evidence_rules",
            "likely_false_dispositions", "ignorable_dispositions",
        },
        required={"id", "version"},
    )
    grants_raw = data.get("grants", [])
    grants = tuple(
        _parse_grant(item, f"{path}.grants[{index}]")
        for index, item in enumerate(expect_list(grants_raw, f"{path}.grants"))
    )
    rules_raw = data.get("recommendation_rules", [])
    rules = tuple(
        _parse_recommendation_rule(item, f"{path}.recommendation_rules[{index}]")
        for index, item in enumerate(expect_list(rules_raw, f"{path}.recommendation_rules"))
    )
    evidence_rules = tuple(
        _parse_evidence_rule(item, f"{path}.evidence_rules[{index}]")
        for index, item in enumerate(
            expect_list(data.get("evidence_rules", []), f"{path}.evidence_rules")
        )
    )
    actions_raw = expect_mapping(data.get("actions", {}), f"{path}.actions")
    actions = {
        expect_str(k, f"{path}.actions key", non_empty=True): expect_str(
            v, f"{path}.actions.{k}"
        )
        for k, v in actions_raw.items()
    }
    fallback = expect_optional_str(data.get("fallback"), f"{path}.fallback")
    human = expect_optional_str(data.get("human_disposition"), f"{path}.human_disposition")
    for field_name, value in (("fallback", fallback), ("human_disposition", human)):
        if value is not None and value not in actions and value == "":
            raise SchemaError(f"{path}.{field_name}", "must not be empty")
    return DecisionPolicy(
        id=expect_str(data["id"], f"{path}.id", non_empty=True),
        version=expect_str(data["version"], f"{path}.version", non_empty=True),
        grants=grants,
        fallback=fallback,
        human_disposition=human,
        actions=actions,
        recommendation_rules=rules,
        evidence_rules=evidence_rules,
        likely_false_dispositions=tuple(
            expect_str_list(
                data.get("likely_false_dispositions"),
                f"{path}.likely_false_dispositions",
            )
        ),
        ignorable_dispositions=tuple(
            expect_str_list(
                data.get("ignorable_dispositions"),
                f"{path}.ignorable_dispositions",
            )
        ),
    )


def _parse_grant(raw: Any, path: str) -> Grant:
    data = expect_mapping(
        raw,
        path,
        allowed={
            "id", "disposition", "check_id", "predicate", "role", "expected",
            "allowed_verifications", "required_conditions",
        },
        required={
            "disposition", "check_id", "predicate", "role", "expected",
            "allowed_verifications",
        },
    )
    expected = expect_enum(data["expected"], f"{path}.expected", ASSERTION_EXPECTATIONS)
    allowed_verifications = expect_str_list(
        data["allowed_verifications"], f"{path}.allowed_verifications"
    )
    if not allowed_verifications:
        raise SchemaError(f"{path}.allowed_verifications", "must not be empty")
    for item in allowed_verifications:
        if item not in VERIFICATION_VALUES:
            raise SchemaError(
                f"{path}.allowed_verifications",
                f"unknown verification {item!r}",
            )
    conditions_raw = data.get("required_conditions", [])
    conditions = tuple(
        _validate_condition(item, f"{path}.required_conditions[{index}]", allowed=_CONDITION_TYPES)
        for index, item in enumerate(expect_list(conditions_raw, f"{path}.required_conditions"))
    )
    return Grant(
        disposition=expect_str(data["disposition"], f"{path}.disposition", non_empty=True),
        check_id=expect_str(data["check_id"], f"{path}.check_id", non_empty=True),
        predicate=expect_str(data["predicate"], f"{path}.predicate", non_empty=True),
        role=expect_str(data["role"], f"{path}.role", non_empty=True),
        expected=expected,
        allowed_verifications=allowed_verifications,
        required_conditions=conditions,
        grant_id=expect_optional_str(data.get("id"), f"{path}.id"),
    )


def _parse_recommendation_rule(raw: Any, path: str) -> RecommendationRule:
    data = expect_mapping(
        raw,
        path,
        allowed={
            "id", "when", "verdict", "text", "candidate_options",
            "requires_complete", "rationale",
        },
        required={"id", "when", "verdict", "text"},
    )
    when = expect_mapping(data["when"], f"{path}.when", required={"type"})
    _validate_condition(when, f"{path}.when", allowed=_RECOMMENDATION_CONDITION_TYPES)
    return RecommendationRule(
        rule_id=expect_str(data["id"], f"{path}.id", non_empty=True),
        when=dict(when),
        verdict=expect_str(data["verdict"], f"{path}.verdict", non_empty=True),
        text=expect_str(data["text"], f"{path}.text"),
        candidate_options=expect_str_list(
            data.get("candidate_options"), f"{path}.candidate_options"
        ),
        requires_complete=expect_bool(data.get("requires_complete", True), f"{path}.requires_complete"),
        rationale=expect_optional_str(data.get("rationale"), f"{path}.rationale"),
    )


def _parse_evidence_rule(raw: Any, path: str) -> EvidenceRule:
    data = expect_mapping(
        raw,
        path,
        allowed={
            "id", "check_id", "predicate", "role", "expected",
            "allowed_verifications", "criterion_ids", "criterion_check_ids",
        },
        required={"check_id", "predicate", "role", "expected"},
    )
    allowed = expect_str_list(
        data.get("allowed_verifications", ["verified_true"]),
        f"{path}.allowed_verifications",
    )
    if not allowed:
        raise SchemaError(f"{path}.allowed_verifications", "must not be empty")
    for item in allowed:
        if item not in VERIFICATION_VALUES:
            raise SchemaError(f"{path}.allowed_verifications", f"unknown verification {item!r}")
    return EvidenceRule(
        rule_id=expect_optional_str(data.get("id"), f"{path}.id"),
        check_id=expect_str(data["check_id"], f"{path}.check_id", non_empty=True),
        predicate=expect_str(data["predicate"], f"{path}.predicate", non_empty=True),
        role=expect_str(data["role"], f"{path}.role", non_empty=True),
        expected=expect_enum(data["expected"], f"{path}.expected", ASSERTION_EXPECTATIONS),
        allowed_verifications=allowed,
        criterion_ids=expect_str_list(data.get("criterion_ids"), f"{path}.criterion_ids"),
        criterion_check_ids=expect_str_list(
            data.get("criterion_check_ids"), f"{path}.criterion_check_ids"
        ),
    )


def _validate_condition(raw: Any, path: str, *, allowed: set[str]) -> Any:
    if not isinstance(raw, Mapping):
        raise SchemaError(path, "condition must be an object")
    data = dict(raw)
    cond_type = data.get("type")
    if not isinstance(cond_type, str) or cond_type not in allowed:
        raise SchemaError(
            path,
            f"unknown condition type {cond_type!r}; allowed: {sorted(allowed)}",
        )
    if cond_type in ("all", "any_of"):
        conditions = data.get("conditions")
        if not isinstance(conditions, list) or not conditions:
            raise SchemaError(f"{path}.conditions", "must be a non-empty list")
        for index, item in enumerate(conditions):
            _validate_condition(item, f"{path}.conditions[{index}]", allowed=allowed)
        return expect_json(data, path)
    if cond_type == "not":
        if "condition" not in data:
            raise SchemaError(f"{path}.condition", "required")
        _validate_condition(data["condition"], f"{path}.condition", allowed=allowed)
        return expect_json(data, path)
    if cond_type in ("impact_in", "claim_type_in", "criterion_priority_in", "completeness_in"):
        values = data.get("values")
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise SchemaError(f"{path}.values", "must be a list of strings")
        return expect_json(data, path)
    if cond_type == "extension_equals":
        if not isinstance(data.get("key"), str) or not data.get("key"):
            raise SchemaError(f"{path}.key", "must be a non-empty string")
        if "value" not in data:
            raise SchemaError(f"{path}.value", "required")
        return expect_json(data, path)
    if cond_type == "no_unresolved_roles":
        roles = data.get("roles")
        if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            raise SchemaError(f"{path}.roles", "must be a list of strings")
        return expect_json(data, path)
    if cond_type in ("verified_assertion_in_claim", "has_assertion_in_claim"):
        if "predicate" in data and not isinstance(data["predicate"], str):
            raise SchemaError(f"{path}.predicate", "must be a string")
        if "role" in data and not isinstance(data["role"], str):
            raise SchemaError(f"{path}.role", "must be a string")
        if "expected" in data and data["expected"] not in (*ASSERTION_EXPECTATIONS, "any"):
            raise SchemaError(f"{path}.expected", "must be holds, not_holds or any")
        return expect_json(data, path)
    if cond_type == "min_options":
        value = data.get("value")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SchemaError(f"{path}.value", "must be a non-negative integer")
        return expect_json(data, path)
    # Predicate-level structural conditions (no extra fields allowed beyond type).
    if set(data) != {"type"}:
        raise SchemaError(path, f"unexpected field(s) for condition {cond_type!r}")
    return expect_json(data, path)


def _resolve_profile(spec: ProfileSpec, components: TrustedComponents) -> ResolvedProfile:
    def require_component(kind: str, name: str, mapping: Mapping[str, Any]) -> None:
        if name not in mapping:
            raise ValueError(
                f"profile {spec.id}@{spec.version} references unknown {kind}: {name!r}"
            )

    require_component("input_adapter", spec.input_adapter, components.input_adapters)
    require_component("input_schema", spec.input_schema, components.input_schemas)
    require_component("output_schema", spec.output_schema, components.output_schemas)
    require_component("object_ref_schema", spec.object_ref_schema, components.object_ref_schemas)
    require_component("report_template", spec.report_template, components.report_templates)
    if spec.object_text_reader is not None:
        require_component(
            "object_text_reader", spec.object_text_reader, components.object_text_readers
        )
    if spec.search_scope is not None:
        require_component("search_scope", spec.search_scope, components.search_scopes)
    if spec.grouping_policy is not None:
        require_component(
            "grouping_policy", spec.grouping_policy, components.grouping_policies
        )

    checkers: list[CheckerSpec] = []
    seen_check_ids: set[tuple[str, str]] = set()
    for capability_id in spec.evidence_capabilities:
        if capability_id not in components.checker_specs:
            raise ValueError(
                f"profile {spec.id}@{spec.version} references unregistered evidence "
                f"capability {capability_id!r}"
            )
        checker = components.checker_specs[capability_id]
        key = (checker.check_id, checker.checker_version)
        if key not in seen_check_ids:
            seen_check_ids.add(key)
            checkers.append(checker)

    # Also include checkers implicitly required by an inline/grant decision policy.
    if isinstance(spec.decision_policy, str):
        if spec.decision_policy not in components.decision_policies:
            raise ValueError(
                f"profile {spec.id}@{spec.version} references unknown decision_policy "
                f"{spec.decision_policy!r}"
            )
        decision_policy = components.decision_policies[spec.decision_policy]
    else:
        decision_policy = parse_decision_policy(
            spec.decision_policy, path=f"profile[{spec.id}].decision_policy"
        )

    # Validate grant declarations against registered checkers and profile contract.
    checker_by_id = {
        (checker.check_id, checker.checker_version): checker for checker in checkers
    }
    checker_by_id_any: dict[str, list[CheckerSpec]] = {}
    for checker in checkers:
        checker_by_id_any.setdefault(checker.check_id, []).append(checker)
    for grant in decision_policy.grants:
        if spec.dispositions and grant.disposition not in spec.dispositions:
            raise ValueError(
                f"decision policy {decision_policy.id!r} grants unknown disposition "
                f"{grant.disposition!r} for profile {spec.id!r}"
            )
        if not any(
            checker.check_id == grant.check_id
            and checker.predicate(grant.predicate) is not None
            for checker in checkers
        ):
            # The policy may only grant facts its profile has enabled.
            raise ValueError(
                f"decision policy {decision_policy.id!r} grant references checker "
                f"{grant.check_id!r} predicate {grant.predicate!r} not enabled by profile "
                f"{spec.id!r}"
            )
        if grant.role not in ASSERTION_ROLES:
            raise ValueError(
                f"decision policy grant role {grant.role!r} is not a core assertion role"
            )
    if decision_policy.fallback is not None:
        if spec.dispositions and decision_policy.fallback not in spec.dispositions:
            raise ValueError(
                f"decision policy fallback {decision_policy.fallback!r} is not a profile disposition"
            )
    if decision_policy.human_disposition is not None:
        if (
            spec.dispositions
            and decision_policy.human_disposition not in spec.dispositions
        ):
            raise ValueError(
                f"decision policy human_disposition {decision_policy.human_disposition!r} "
                "is not a profile disposition"
            )
    if decision_policy.actions:
        for disposition in decision_policy.actions:
            if spec.dispositions and disposition not in spec.dispositions:
                raise ValueError(
                    f"decision policy action {disposition!r} is not a profile disposition"
                )

    for rule in decision_policy.evidence_rules:
        if not any(
            checker.check_id == rule.check_id
            and checker.predicate(rule.predicate) is not None
            for checker in checkers
        ):
            raise ValueError(
                f"decision policy {decision_policy.id!r} evidence rule references checker "
                f"{rule.check_id!r} predicate {rule.predicate!r} not enabled by profile "
                f"{spec.id!r}"
            )
        if rule.role not in ASSERTION_ROLES:
            raise ValueError(
                f"decision policy evidence rule role {rule.role!r} is not a core assertion role"
            )

    limits = spec.limits
    policy = ResolvedPolicy(
        profile_id=spec.id,
        profile_version=spec.version,
        profile_digest=spec.digest,
        object_ref_schema=spec.object_ref_schema,
        object_text_reader=spec.object_text_reader,
        search_scope=spec.search_scope,
        object_kinds=spec.object_kinds,
        categories=spec.categories,
        impact_scale=spec.impact_scale,
        dispositions=spec.dispositions,
        checkers=tuple(checkers),
        decision_policy=decision_policy,
        verified_material_sources=spec.verified_material_sources,
        object_aliases=spec.object_aliases,
        max_links=int(limits.get("max_links", 24)),
        max_group_members=int(limits.get("max_group_members", 64)),
        report_template=spec.report_template,
        grouping_policy=spec.grouping_policy,
        profile_limits=dict(spec.limits),
    )
    ignorable_set = set(policy.decision_policy.ignorable_dispositions)
    if ignorable_set:
        if (
            policy.decision_policy.fallback in ignorable_set
            or policy.decision_policy.human_disposition in ignorable_set
        ):
            raise SchemaError(
                "profile.decision_policy",
                "fallback/human_disposition cannot be an ignorable disposition",
            )
        if ignorable_set & set(policy.decision_policy.likely_false_dispositions):
            raise SchemaError(
                "profile.decision_policy.likely_false_dispositions",
                "likely_false dispositions cannot be ignorable",
            )
    return ResolvedProfile(spec=spec, policy=policy)


def parse_resolved_policy(raw: Any, *, path: str = "policy") -> ResolvedPolicy:
    if isinstance(raw, ResolvedPolicy):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "profile", "profile_id", "profile_version", "profile_digest",
            "object_ref_schema", "object_text_reader", "search_scope",
            "object_kinds", "categories", "impact_scale", "dispositions",
            "checkers", "decision_policy", "verified_material_sources",
            "object_aliases", "exact_key_experiment", "max_links",
            "max_group_members", "report_template", "grouping_policy",
            "profile_limits",
        },
    )
    profile_meta = data.get("profile")
    if isinstance(profile_meta, Mapping):
        profile_id = profile_meta.get("id", data.get("profile_id"))
        profile_version = profile_meta.get("version", data.get("profile_version"))
        profile_digest = profile_meta.get("digest", data.get("profile_digest", ""))
    else:
        profile_id = data.get("profile_id")
        profile_version = data.get("profile_version")
        profile_digest = data.get("profile_digest", "")
    profile_id = expect_str(profile_id, f"{path}.profile.id", non_empty=True)
    profile_version = expect_str(profile_version, f"{path}.profile.version", non_empty=True)
    checkers = tuple(
        parse_checker_spec(item, path=f"{path}.checkers[{index}]")
        for index, item in enumerate(expect_list(data.get("checkers", []), f"{path}.checkers"))
    )
    seen_check: set[tuple[str, str]] = set()
    for checker in checkers:
        key = (checker.check_id, checker.checker_version)
        if key in seen_check:
            raise SchemaError(f"{path}.checkers", f"duplicate checker {key!r}")
        seen_check.add(key)
    decision_policy = parse_decision_policy(
        data["decision_policy"], path=f"{path}.decision_policy"
    )
    aliases_raw = expect_mapping(data.get("object_aliases", {}), f"{path}.object_aliases")
    aliases = {
        expect_str(k, f"{path}.object_aliases key", non_empty=True): expect_str(
            v, f"{path}.object_aliases.{k}", non_empty=True
        )
        for k, v in aliases_raw.items()
    }
    max_links = data.get("max_links", 24)
    max_group_members = data.get("max_group_members", 64)
    if isinstance(max_links, bool) or not isinstance(max_links, int) or max_links < 0:
        raise SchemaError(f"{path}.max_links", "must be a non-negative integer")
    if (
        isinstance(max_group_members, bool)
        or not isinstance(max_group_members, int)
        or max_group_members < 1
    ):
        raise SchemaError(f"{path}.max_group_members", "must be a positive integer")
    # Cross-validate declared decision policy against declared checkers so an
    # offline bundle cannot invent checker permissions or dispositions.
    checker_by_id_version = {
        (checker.check_id, checker.checker_version): checker for checker in checkers
    }
    checker_by_id: dict[str, list[CheckerSpec]] = {}
    for checker in checkers:
        checker_by_id.setdefault(checker.check_id, []).append(checker)
    dispositions = expect_str_list(data.get("dispositions"), f"{path}.dispositions")
    fallback = decision_policy.fallback
    human_disp = decision_policy.human_disposition
    if dispositions:
        for name in (fallback, human_disp):
            if name is not None and name not in dispositions:
                raise SchemaError(
                    f"{path}.decision_policy",
                    f"disposition {name!r} is not in policy dispositions",
                )
        for field_name in ("likely_false_dispositions", "ignorable_dispositions"):
            for item in getattr(decision_policy, field_name):
                if item not in dispositions:
                    raise SchemaError(
                        f"{path}.decision_policy.{field_name}",
                        f"disposition {item!r} is not in policy dispositions",
                    )
    ignorable_set = set(decision_policy.ignorable_dispositions)
    if ignorable_set:
        if fallback in ignorable_set or human_disp in ignorable_set:
            raise SchemaError(
                f"{path}.decision_policy",
                "fallback/human_disposition cannot be an ignorable disposition",
            )
        if ignorable_set & set(decision_policy.likely_false_dispositions):
            raise SchemaError(
                f"{path}.decision_policy.likely_false_dispositions",
                "likely_false dispositions cannot be ignorable",
            )
    for grant in decision_policy.grants:
        if dispositions and grant.disposition not in dispositions:
            raise SchemaError(
                f"{path}.decision_policy.grants",
                f"grant disposition {grant.disposition!r} is not in dispositions",
            )
        candidates = checker_by_id.get(grant.check_id, [])
        if not candidates:
            raise SchemaError(
                f"{path}.decision_policy.grants",
                f"grant references unknown checker {grant.check_id!r}",
            )
        if not any(
            checker.predicate(grant.predicate) is not None for checker in candidates
        ):
            raise SchemaError(
                f"{path}.decision_policy.grants",
                f"grant predicate {grant.predicate!r} is not declared by {grant.check_id!r}",
            )
    for rule in decision_policy.evidence_rules:
        candidates = checker_by_id.get(rule.check_id, [])
        if not candidates:
            raise SchemaError(
                f"{path}.decision_policy.evidence_rules",
                f"evidence rule references unknown checker {rule.check_id!r}",
            )
        if not any(
            checker.predicate(rule.predicate) is not None for checker in candidates
        ):
            raise SchemaError(
                f"{path}.decision_policy.evidence_rules",
                f"evidence rule predicate {rule.predicate!r} is not declared by {rule.check_id!r}",
            )
    return ResolvedPolicy(
        profile_id=profile_id,
        profile_version=profile_version,
        profile_digest=str(profile_digest or ""),
        object_ref_schema=expect_str(
            data["object_ref_schema"], f"{path}.object_ref_schema", non_empty=True
        ),
        object_text_reader=expect_optional_str(
            data.get("object_text_reader"), f"{path}.object_text_reader"
        ),
        search_scope=expect_optional_str(data.get("search_scope"), f"{path}.search_scope"),
        object_kinds=expect_str_list(data.get("object_kinds"), f"{path}.object_kinds"),
        categories=expect_str_list(data.get("categories"), f"{path}.categories"),
        impact_scale=expect_str_list(data.get("impact_scale"), f"{path}.impact_scale"),
        dispositions=dispositions,
        checkers=checkers,
        decision_policy=decision_policy,
        verified_material_sources=expect_str_list(
            data.get("verified_material_sources"), f"{path}.verified_material_sources"
        ),
        object_aliases=aliases,
        exact_key_experiment=expect_bool(
            data.get("exact_key_experiment", False), f"{path}.exact_key_experiment"
        ),
        max_links=max_links,
        max_group_members=max_group_members,
        report_template=expect_str(
            data.get("report_template", "generic_decision_v1"),
            f"{path}.report_template",
            non_empty=True,
        ),
        grouping_policy=expect_optional_str(
            data.get("grouping_policy"), f"{path}.grouping_policy"
        ),
        profile_limits=dict(expect_mapping(data.get("profile_limits", {}), f"{path}.profile_limits")),
    )


def policy_digest(policy: ResolvedPolicy) -> str:
    return canonical_digest(policy.to_dict())


def normalize_identifier(value: str) -> str:
    """Profile/component identifiers use ASCII segment rules."""
    return validate_segment(normalize_text(value), "identifier")


__all__ = [
    "CheckerSpec",
    "DecisionPolicy",
    "EvidenceRule",
    "Grant",
    "PredicateSpec",
    "ProfileRegistry",
    "ProfileSpec",
    "RecommendationRule",
    "ResolvedPolicy",
    "ResolvedProfile",
    "TrustedComponents",
    "parse_checker_spec",
    "parse_decision_policy",
    "parse_profile_spec",
    "parse_resolved_policy",
    "policy_digest",
    "PROFILE_SCHEMA_VERSION",
    "VERIFICATION_VALUES",
    "ASSERTION_EXPECTATIONS",
    "ASSERTION_ROLES",
]
