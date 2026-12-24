"""Strict machine-readable output contracts injected into restricted prompts.

The participant/analyst prompts used to say "match the provided pass schema"
without ever providing that schema.  Real models therefore invented top-level
fields and claim/option shapes that the strict parser correctly rejected.  This
module renders the *actual* closed JSON contracts from the resolved profile,
policy and registered checkers so the model is told exactly which fields,
enums, predicates and parameters are accepted.

Only trusted profile/policy metadata is placed here; snapshot scope strings are
display data copied from the frozen snapshot and are bounded/control-sanitised.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from agent.deliberation.models import (
    CLAIM_TYPES,
    CONFLICT_KINDS,
    DELIBERATION_ANALYSIS_VERSION,
    DELIBERATION_PASS_VERSION,
    STANCES,
)
from agent.deliberation.policy import (
    ASSERTION_EXPECTATIONS,
    ASSERTION_ROLES,
    ResolvedProfile,
    ResolvedPolicy,
)

_MAX_SCOPE_VALUES = 20
_MAX_SCOPE_CHARS = 160


def _clean(value: Any) -> str:
    text = str(value)
    return "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _object_ref_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "object_id": {"type": "string", "minLength": 1},
            "kind": {"type": "string", "minLength": 1},
            "revision": {"type": "string", "minLength": 1},
        },
        "required": ["object_id", "kind", "revision"],
        "additionalProperties": False,
    }


def _predicate_entries(policy: ResolvedPolicy) -> list[dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for checker in policy.checkers:
        for predicate in checker.predicates:
            entry = entries.setdefault(
                predicate.predicate,
                {
                    "predicate": predicate.predicate,
                    "check_ids": [],
                    "params_schema": predicate.params_schema,
                    "scope_schema": predicate.scope_schema,
                    "allowed_roles": list(predicate.allowed_roles),
                    "allowed_uses": list(predicate.allowed_uses),
                },
            )
            if checker.check_id not in entry["check_ids"]:
                entry["check_ids"].append(checker.check_id)
    for entry in entries.values():
        entry["check_ids"] = sorted(entry["check_ids"])
    return [entries[key] for key in sorted(entries)]


def _check_ids(policy: ResolvedPolicy) -> list[str]:
    return sorted({checker.check_id for checker in policy.checkers})


def _scope_values(snapshot: Any | None) -> tuple[list[str], int]:
    if snapshot is None:
        return [], 0
    values: list[str] = []
    total = 0
    for item in getattr(snapshot, "scope", ()) or ():
        if not isinstance(item, str):
            continue
        total += 1
        if len(values) >= _MAX_SCOPE_VALUES:
            continue
        cleaned = _clean(item).strip()
        if len(cleaned) > _MAX_SCOPE_CHARS:
            cleaned = cleaned[: _MAX_SCOPE_CHARS - 1] + "…"
        if cleaned and cleaned not in values:
            values.append(cleaned)
    return values, total


def _evidence_request_schema(check_ids: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "target_claim_id": {"type": "string", "minLength": 1},
            "target_assertion_id": {"type": "string", "minLength": 1},
            "check_id": {"type": "string", "enum": check_ids},
        },
        "required": ["target_claim_id", "target_assertion_id", "check_id"],
        "additionalProperties": False,
    }


def _claim_schema(profile: ResolvedProfile) -> dict[str, Any]:
    spec = profile.spec
    policy = profile.policy
    check_ids = _check_ids(policy)
    properties: dict[str, Any] = {
        "id": {"type": "string", "minLength": 1},
        "object_refs": {"type": "array", "items": _object_ref_schema()},
        "claim_type": {"type": "string", "enum": list(CLAIM_TYPES)},
        "category": (
            {"type": "string", "enum": list(spec.categories)}
            if spec.categories
            else {"type": "string"}
        ),
        "criterion_ids": {"type": "array", "items": {"type": "string"}},
        "condition": {"type": "string"},
        "statement": {"type": "string", "minLength": 1},
        "stance": {"type": "string", "enum": list(STANCES)},
        "assertions": {
            "type": "array",
            "items": _assertion_schema(policy, check_ids),
        },
        "evidence_requests": {
            "type": "array",
            "items": _evidence_request_schema(check_ids),
        },
        "rationale": {"type": "array", "items": {"type": "string"}},
        "impact": (
            {"type": "string", "enum": list(policy.impact_scale)}
            if policy.impact_scale
            else {"type": "string"}
        ),
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    }
    if spec.claim_extension_schema is not None:
        properties["extension"] = dict(spec.claim_extension_schema)
    return {
        "type": "object",
        "properties": properties,
        "required": [
            "id",
            "object_refs",
            "claim_type",
            "statement",
            "stance",
            "assertions",
            "evidence_requests",
        ],
        "additionalProperties": False,
    }


def _assertion_schema(policy: ResolvedPolicy, check_ids: list[str]) -> dict[str, Any]:
    del check_ids  # predicate enum already bounds evidence check ids
    predicates = [entry["predicate"] for entry in _predicate_entries(policy)]
    return {
        "type": "object",
        "properties": {
            "assertion_id": {"type": "string", "minLength": 1},
            "assertion_key": {
                "type": "object",
                "properties": {
                    "predicate": {"type": "string", "enum": predicates},
                    "object_refs": {
                        "type": "array",
                        "minItems": 1,
                        "items": _object_ref_schema(),
                    },
                    "condition": {"type": "string"},
                    "params": {"type": "object"},
                    "scope": {"type": "string", "minLength": 1},
                    "criterion_id": {"type": "string"},
                },
                "required": ["predicate", "object_refs", "params", "scope"],
                "additionalProperties": False,
            },
            "expected": {"type": "string", "enum": list(ASSERTION_EXPECTATIONS)},
            "role": {"type": "string", "enum": list(ASSERTION_ROLES)},
        },
        "required": ["assertion_id", "assertion_key", "expected", "role"],
        "additionalProperties": False,
    }


def _option_schema(profile: ResolvedProfile) -> dict[str, Any]:
    spec = profile.spec
    properties: dict[str, Any] = {
        "id": {"type": "string", "minLength": 1},
        "title": {"type": "string", "minLength": 1},
        "assumptions": {"type": "array"},
        "decisions": {"type": "array"},
        "criterion_claims": {"type": "array"},
        "risks": {"type": "array"},
        "alternatives": {"type": "array"},
    }
    if spec.option_extension_schema is not None:
        properties["extension"] = dict(spec.option_extension_schema)
    return {
        "type": "object",
        "properties": properties,
        "required": ["id", "title"],
        "additionalProperties": False,
    }


def _question_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "id": {"type": "string", "minLength": 1},
            "text": {"type": "string", "minLength": 1},
            "criterion_id": {"type": "string"},
            "claim_ids": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["text"],
        "additionalProperties": False,
    }


def _pass_schema(profile: ResolvedProfile) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "schema_version": {"const": DELIBERATION_PASS_VERSION},
            "coverage": {"type": "array", "items": {"type": "string"}},
            "claims": {"type": "array", "items": _claim_schema(profile)},
            "options": {"type": "array", "items": _option_schema(profile)},
            "questions": {"type": "array", "items": _question_schema()},
            "limitations": {"type": "array", "items": {"type": "string"}},
            "truncated": {"type": "boolean"},
        },
        "required": [
            "schema_version",
            "coverage",
            "claims",
            "options",
            "questions",
            "limitations",
            "truncated",
        ],
        "additionalProperties": False,
    }


def _analysis_schema(profile: ResolvedProfile) -> dict[str, Any]:
    check_ids = _check_ids(profile.policy)
    evidence_request = _evidence_request_schema(check_ids)
    side_schema = {
        "anyOf": [
            {"type": "string", "minLength": 1},
            {
                "type": "object",
                "properties": {
                    "claim_ids": {"type": "array", "items": {"type": "string"}},
                    "assertion_ids": {"type": "array", "items": {"type": "string"}},
                    "evidence_ids": {"type": "array", "items": {"type": "string"}},
                    "assumptions": {"type": "array"},
                },
                "additionalProperties": False,
            },
        ]
    }
    return {
        "type": "object",
        "properties": {
            "schema_version": {"const": DELIBERATION_ANALYSIS_VERSION},
            "groups": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "members": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                        },
                        "relation": {
                            "type": "string",
                            "enum": [
                                "same_cause",
                                "same_issue",
                                "same_mechanism",
                                "related",
                                "other",
                            ],
                        },
                        "basis_ids": {"type": "array", "items": {"type": "string"}},
                        "rationale": {"type": "string"},
                        "display_only": {"type": "boolean"},
                        "origin": {"type": "string", "enum": ["analyst"]},
                    },
                    "required": ["members", "relation", "basis_ids", "rationale", "display_only"],
                    "additionalProperties": False,
                },
            },
            "links": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "left": {"type": "string", "minLength": 1},
                        "right": {"type": "string", "minLength": 1},
                        "relation": {
                            "type": "string",
                            "enum": ["same_cause", "related", "contradicts", "independent"],
                        },
                        "common_mechanism": {"type": "string"},
                        "basis_ids": {"type": "array", "items": {"type": "string"}},
                        "reason": {"type": "string"},
                    },
                    "required": ["left", "right", "relation", "basis_ids", "reason"],
                    "additionalProperties": False,
                },
            },
            "conflicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": list(CONFLICT_KINDS)},
                        "sides": {"type": "array", "minItems": 2, "items": side_schema},
                        "basis_ids": {"type": "array", "items": {"type": "string"}},
                        "rationale": {"type": "string"},
                        "target_ref": {"type": "string"},
                    },
                    "required": ["kind", "sides", "basis_ids", "rationale"],
                    "additionalProperties": False,
                },
            },
            "challenges": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "minLength": 1},
                        "condition": {"type": "string"},
                        "statement": {"type": "string"},
                        "evidence_requests": {
                            "type": "array",
                            "items": evidence_request,
                        },
                        "test": {},
                    },
                    "required": ["target_id", "condition", "statement", "evidence_requests"],
                    "additionalProperties": False,
                },
            },
            "comparisons": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "option_id": {"type": "string", "minLength": 1},
                        "criterion_id": {"type": "string", "minLength": 1},
                        "claim_ids": {"type": "array", "items": {"type": "string"}},
                        "assessment": {
                            "type": "string",
                            "enum": ["met", "violated", "unknown", "not_applicable"],
                        },
                        "assumptions": {"type": "array"},
                    },
                    "required": [
                        "option_id",
                        "criterion_id",
                        "claim_ids",
                        "assessment",
                        "assumptions",
                    ],
                    "additionalProperties": False,
                },
            },
            "proposed_choice": {"type": ["string", "object", "null"]},
            "open_questions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "minLength": 1},
                        "text": {"type": "string", "minLength": 1},
                        "criterion_id": {"type": "string"},
                        "claim_ids": {"type": "array", "items": {"type": "string"}},
                        "option_ids": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
            },
            "omitted_ids": {"type": "array", "items": {"type": "string"}},
        },
        "required": [
            "schema_version",
            "groups",
            "links",
            "conflicts",
            "challenges",
            "comparisons",
            "proposed_choice",
            "open_questions",
            "omitted_ids",
        ],
        "additionalProperties": False,
    }


def _predicate_lines(policy: ResolvedPolicy) -> list[str]:
    lines: list[str] = []
    for entry in _predicate_entries(policy):
        roles = entry["allowed_roles"]
        role_text = f"; allowed_roles={_compact(roles)}" if roles else ""
        lines.append(
            "- "
            + _clean(entry["predicate"])
            + f": check_ids={_compact(entry['check_ids'])}"
            + f"; params_schema={_compact(entry['params_schema'])}"
            + (f"; scope_schema={_compact(entry['scope_schema'])}" if entry["scope_schema"] else "")
            + role_text
        )
    return lines


def build_pass_contract(profile: ResolvedProfile, *, snapshot: Any | None = None) -> str:
    """Render the exact strict PassOutput contract for one participant lane."""
    spec = profile.spec
    policy = profile.policy
    schema = _pass_schema(profile)
    limits = policy.profile_limits
    max_claims = int(limits.get("max_claims", 12) or 12)
    max_options = int(limits.get("max_options", 4) or 4)
    max_requests = int(limits.get("max_evidence_requests", 4) or 4)
    lines = [
        "OUTPUT CONTRACT — STRICT AND AUTHORITATIVE OVER GENERAL ROLE TEXT ABOVE.",
        "Return exactly one raw JSON object (no markdown, no code fences, no prose before or after).",
        "The top-level object and every nested object are closed: keys not listed in the JSON Schema below are rejected.",
        "PASS OUTPUT JSON SCHEMA (strict): " + _compact(schema),
        "FIELD RULES:",
        "- Use exact field names from the schema. Do NOT invent aliases such as claim_id, option_id, target_objects, citations, participant_id, role, focus, summary, verdict, notes, or criteria_results.",
        "- object_refs items MUST use object_id, kind and revision copied exactly from the authorized snapshot catalog. Do not add locator/span/digest fields.",
        "- Every assertion_key.object_refs entry MUST also appear in the same claim's object_refs with identical object_id/kind/revision.",
        "- assertion_key.condition: either omit condition on BOTH claim and assertion_key, or set the exact same string on both.",
        "- assertion_key.criterion_id, when set, must exist in the snapshot criteria and also appear in claim.criterion_ids.",
        "- expected is relative to the assertion predicate P (holds = P is true for the bound object/condition; not_holds = P is false). Never flip expected because of claim.stance.",
        "- evidence_requests must target an assertion_id in the same claim (target_claim_id = the claim's id, target_assertion_id = the assertion's assertion_id) and choose a check_id listed for that predicate below.",
        "- Use only registered predicates listed below; params must satisfy that predicate's params_schema; scope must be a string from the authorized scope values below.",
        f"- Output limits: at most {max_claims} claims, {max_requests} evidence_requests per claim, {max_options} options; return empty arrays instead of prose.",
    ]
    scope_values, scope_total = _scope_values(snapshot)
    if scope_values:
        suffix = f" ({scope_total} total; use 'snapshot' or a value shown)" if scope_total > len(scope_values) else ""
        lines.append(
            "AUTHORIZED SCOPE STRINGS (choose one exact string; 'snapshot' is always valid): "
            + _compact(scope_values)
            + suffix
        )
    if spec.claim_extension_schema is not None:
        lines.append(
            "CLAIM extension schema (applies only to claim.extension, additionalProperties=false): "
            + _compact(spec.claim_extension_schema)
        )
    if spec.option_extension_schema is not None:
        lines.append(
            "OPTION extension schema (put all option dimensions inside options[].extension, never at the option top level; additionalProperties=false): "
            + _compact(spec.option_extension_schema)
        )
    predicate_lines = _predicate_lines(policy)
    if predicate_lines:
        lines.append("REGISTERED PREDICATES AND CHECK IDS (only these exact names are accepted):")
        lines.extend(predicate_lines)
    else:
        lines.append("REGISTERED PREDICATES AND CHECK IDS: none available; return empty claims/assertions.")
    if snapshot is not None and getattr(snapshot, "criteria", None):
        criteria_bits = []
        for criterion in list(snapshot.criteria)[:20]:
            check_id = getattr(criterion, "check_id", None)
            if check_id:
                criteria_bits.append(f"{_clean(criterion.id)}->{_clean(check_id)}")
        if criteria_bits:
            lines.append(
                "SNAPSHOT CRITERIA WITH REQUIRED CHECK IDS (cover these with criterion_ids and assertion_key.criterion_id + matching evidence_request check_id): "
                + _compact(criteria_bits)
            )
    return "\n".join(lines)


def build_analysis_contract(profile: ResolvedProfile) -> str:
    """Render the exact strict AnalysisOutput contract for the analyst lane."""
    policy = profile.policy
    schema = _analysis_schema(profile)
    lines = [
        "ANALYSIS OUTPUT CONTRACT — STRICT AND AUTHORITATIVE OVER GENERAL ROLE TEXT ABOVE.",
        "Return exactly one raw JSON object (no markdown, no code fences, no prose before or after).",
        "The top-level object and every nested object are closed: keys not listed in the JSON Schema below are rejected.",
        "ANALYSIS OUTPUT JSON SCHEMA (strict): " + _compact(schema),
        "FIELD RULES:",
        "- Use exact field names and ONLY the top-level keys: schema_version, groups, links, conflicts, challenges, comparisons, proposed_choice, open_questions, omitted_ids. Never add participant_id, role, focus, summary, notes, verdict or any other key.",
        "- Read the anonymized packet via ReadPacket(packet_ref=..., page=0..total_pages-1). Use IDs exactly as they appear in the packet (claim id, option id, observation id, assertion_id); never invent or rewrite IDs.",
        "- groups: display_only MUST be true; members must be existing claim IDs; basis_ids must be existing claim/observation IDs; relation must be one of the listed enum values.",
        "- links: left/right must be existing claim IDs; relation must be one of the listed enum values.",
        "- conflicts: provide both sides (at least 2 sides); each side is a claim ID string or an object with only claim_ids/assertion_ids/evidence_ids/assumptions; basis_ids must be existing IDs.",
        "- challenges: target_id must be an existing claim/option/observation ID; evidence_requests may only reference an existing assertion in that claim using target_claim_id, target_assertion_id and a registered check_id listed below.",
        "- comparisons: option_id, criterion_id and claim_ids must reference IDs from the packet/snapshot; use [] when there are no options (e.g. code_review).",
        "- proposed_choice is a suggestion only: use null or an existing option_id string (never a final approval).",
        "- open_questions: objects with text (required), optional id, criterion_id, claim_ids, option_ids; omitted_ids: list of existing claim IDs omitted from analysis.",
    ]
    predicate_lines = _predicate_lines(policy)
    if predicate_lines:
        lines.append("REGISTERED PREDICATES AND CHECK IDS (for challenge evidence_requests; only these exact names are accepted):")
        lines.extend(predicate_lines)
    else:
        lines.append("REGISTERED PREDICATES AND CHECK IDS: none available; do not emit evidence_requests.")
    return "\n".join(lines)


def build_restricted_contract_text(
    profile: ResolvedProfile,
    *,
    analyst: bool,
    snapshot: Any | None = None,
) -> str:
    if analyst:
        return build_analysis_contract(profile)
    return build_pass_contract(profile, snapshot=snapshot)


__all__ = [
    "build_analysis_contract",
    "build_pass_contract",
    "build_restricted_contract_text",
]
