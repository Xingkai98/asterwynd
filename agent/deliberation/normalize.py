"""Structural normalization of raw participant passes (§3.3 / §4.2).

Responsibilities:
- strict top-level pass parsing (invalid JSON -> whole pass invalid; local
  field errors isolate the item and preserve valid siblings/error paths);
- duplicate source-delivery detection and ``duplicate_source_id_conflict``;
- claim/option identity derivation, anchor_key, claim-level structural gaps;
- assertion admission (delegated to :mod:`assertions`);
- participant question collection and profile extension validation.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping

from agent.deliberation.assertions import (
    admit_assertion,
    normalize_claim_refs,
    with_admission,
)
from agent.deliberation.canonical import (
    canonical_copy,
    canonical_digest,
    canonical_json,
    digest_value,
    normalize_condition,
    sha256_hex,
    stable_claim_id,
    stable_id,
    stable_option_id,
    strict_json_loads,
)
from agent.deliberation.models import (
    Assertion,
    Claim,
    Option,
    RawOpinion,
    Snapshot,
    Source,
    DELIBERATION_PASS_VERSION,
)
from agent.deliberation.parse import parse_claim, parse_option
from agent.deliberation.parsing import SchemaError, validate_closed_schema
from agent.deliberation.policy import ResolvedPolicy

_PASS_FIELDS = frozenset(
    {"schema_version", "coverage", "claims", "options", "questions", "limitations", "truncated"}
)


@dataclass(frozen=True)
class ClaimOccurrence:
    claim: Claim
    content_digest: str
    raw_index: int
    raw_ref: str | None
    raw_pointer: str
    participant_id: str
    pass_key: str


@dataclass(frozen=True)
class OptionOccurrence:
    option: Option
    content_digest: str
    raw_index: int
    raw_ref: str | None
    raw_pointer: str
    participant_id: str
    pass_key: str


@dataclass(frozen=True)
class ParticipantQuestion:
    participant_id: str
    local_id: str
    text: str
    criterion_id: str | None = None
    claim_local_ids: tuple[str, ...] = ()
    raw_ref: str | None = None
    pointer: str | None = None


@dataclass(frozen=True)
class PassNormalization:
    opinion: RawOpinion
    status: str
    valid_original: bool
    legal_empty: bool
    claims: tuple[ClaimOccurrence, ...] = ()
    options: tuple[OptionOccurrence, ...] = ()
    questions: tuple[ParticipantQuestion, ...] = ()
    errors: tuple[dict[str, Any], ...] = ()
    omitted: tuple[dict[str, Any], ...] = ()
    coverage: tuple[Any, ...] = ()
    limitations: tuple[Any, ...] = ()
    truncated: bool = False
    reasons: tuple[str, ...] = ()
    raw_ref: str | None = None
    pass_key: str = ""


@dataclass(frozen=True)
class ValidatedPass:
    """Per-pass result returned by the public ``normalize(raw, ctx)`` entry."""

    participant_id: str
    status: str
    valid_original: bool
    legal_empty: bool
    claims: tuple[Claim, ...]
    options: tuple[Option, ...]
    questions: tuple[ParticipantQuestion, ...]
    errors: tuple[dict[str, Any], ...]
    omitted: tuple[dict[str, Any], ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class SourceContext:
    snapshot: Snapshot
    policy: ResolvedPolicy


def compute_anchor_key(
    claim: Claim,
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> str:
    """Structural candidate-recall anchor; statement never enters the key."""
    canonical_refs, _ = normalize_claim_refs(claim.object_refs, snapshot, policy)
    refs = sorted(
        (canonical_copy(item.to_dict()) for item in canonical_refs),
        key=lambda item: canonical_json(item),
    )
    extension = claim.extension if isinstance(claim.extension, Mapping) else {}
    payload: dict[str, Any] = {
        "object_refs": refs,
        "claim_type": claim.claim_type,
        "criterion_ids": sorted(set(claim.criterion_ids)),
        "condition": normalize_condition(claim.condition),
    }
    mechanism_token = extension.get("mechanism_token")
    effect_token = extension.get("effect_token")
    if isinstance(mechanism_token, str) and mechanism_token:
        payload["mechanism_token"] = mechanism_token
    if isinstance(effect_token, str) and effect_token:
        payload["effect_token"] = effect_token
    anchor_fields = policy.profile_limits.get("anchor_fields")
    if isinstance(anchor_fields, list):
        for field_name in sorted(str(item) for item in anchor_fields):
            if field_name in extension:
                payload[f"anchor:{field_name}"] = canonical_copy(extension[field_name])
    return canonical_json(payload)


def _max_output_bytes(policy: ResolvedPolicy) -> int:
    value = policy.profile_limits.get("max_output_bytes", 64 * 1024)
    return int(value) if isinstance(value, int) and value > 0 else 64 * 1024


def _max_claims(policy: ResolvedPolicy) -> int:
    value = policy.profile_limits.get("max_claims", 12)
    return int(value) if isinstance(value, int) and value > 0 else 12


def _max_options(policy: ResolvedPolicy) -> int:
    value = policy.profile_limits.get("max_options", 4)
    return int(value) if isinstance(value, int) and value > 0 else 4


def _max_evidence_requests(policy: ResolvedPolicy) -> int:
    value = policy.profile_limits.get("max_evidence_requests", 4)
    return int(value) if isinstance(value, int) and value > 0 else 4


def _source_hash_matches(raw_output: Any, output_hash: str | None) -> bool:
    if not output_hash:
        return True
    candidate = output_hash
    if candidate.startswith("sha256:"):
        candidate = candidate[len("sha256:"):]
    parsed: Any = raw_output
    raw_text: str | None = None
    if isinstance(raw_output, str):
        raw_text = raw_output
        try:
            parsed = strict_json_loads(raw_output)
        except Exception:
            parsed = None
    checks: list[str] = []
    if raw_text is not None:
        checks.append(sha256_hex(raw_text))
    if parsed is not None:
        checks.append(digest_value(parsed).split(":", 1)[1])
    return candidate in checks


def _strip_assertion_host_fields(assertion: Assertion) -> Assertion:
    return Assertion(
        assertion_id=assertion.assertion_id,
        assertion_key=assertion.assertion_key,
        expected=assertion.expected,
        role=assertion.role,
        raw_span=assertion.raw_span,
        validation="valid",
        gap_reasons=(),
        extension=assertion.extension,
        admitted_check_id=None,
        admitted_checker_version=None,
    )


_HOST_CLAIM_FIELDS = {
    "validation", "gap_reasons", "source_claim_id", "anchor_key",
    "source", "admitted_check_id", "admitted_checker_version",
    "raw_ref", "raw_pointer", "local_id", "validation_gaps",
}
_HOST_ASSERTION_FIELDS = {
    "validation", "gap_reasons", "admitted_check_id",
    "admitted_checker_version",
}


def _strip_host_metadata(raw: Any) -> Any:
    """Strip host-owned metadata only at claim/assertion top levels.

    Participant content nested inside mechanism/effect/extension may legally
    contain keys like ``source``; those must remain part of the content
    digest so duplicate-local-id conflicts are still detected.
    """
    if not isinstance(raw, Mapping):
        return raw
    out = {
        key: item
        for key, item in raw.items()
        if key not in _HOST_CLAIM_FIELDS
    }
    assertions = out.get("assertions")
    if isinstance(assertions, list):
        out["assertions"] = [
            (
                {
                    key: item
                    for key, item in assertion.items()
                    if key not in _HOST_ASSERTION_FIELDS
                }
                if isinstance(assertion, Mapping)
                else assertion
            )
            for assertion in assertions
        ]
    return out


def _claim_content_digest(raw_item: Any, claim: Claim) -> str:
    """Digest of the participant-supplied content (host fields excluded)."""
    if isinstance(raw_item, Mapping):
        filtered = _strip_host_metadata(raw_item)
        try:
            return digest_value(canonical_copy(filtered))
        except Exception:
            pass
    return digest_value(
        {
            "id": claim.identifier,
            "statement": claim.statement,
            "object_refs": [item.to_dict() for item in claim.object_refs],
            "claim_type": claim.claim_type,
            "category": claim.category,
            "criterion_ids": list(claim.criterion_ids),
            "condition": claim.condition,
            "assertions": [item.to_dict() for item in claim.assertions],
            "extension": claim.extension,
        }
    )


def _option_content_digest(raw_item: Any, option: Option) -> str:
    if isinstance(raw_item, Mapping):
        filtered = {
            key: value
            for key, value in raw_item.items()
            if key not in {"source", "local_id", "raw_ref", "raw_pointer"}
        }
        try:
            return digest_value(canonical_copy(filtered))
        except Exception:
            pass
    return digest_value(option.to_dict())


def _claim_structure_gaps(
    claim: Claim,
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> tuple[str, ...]:
    gaps: list[str] = []
    _, ref_gaps = normalize_claim_refs(claim.object_refs, snapshot, policy)
    gaps.extend(ref_gaps)
    if policy.categories and claim.category and claim.category not in policy.categories:
        gaps.append("unknown_category")
    if claim.impact and policy.impact_scale and claim.impact not in policy.impact_scale:
        gaps.append("invalid_impact")
    for criterion_id in claim.criterion_ids:
        if snapshot.criterion_by_id(criterion_id) is None:
            gaps.append("criterion_not_in_snapshot")
    return tuple(dict.fromkeys(gaps))


def _validate_extension(
    extension: Any,
    schema: Mapping[str, Any] | None,
    path: str,
) -> dict[str, Any] | None:
    if schema is None:
        return None
    try:
        validate_closed_schema(extension, schema, path)
    except SchemaError as exc:
        return {"path": path, "error": "extension_schema_mismatch", "detail": exc.message}
    return None


def normalize_pass(
    opinion: RawOpinion,
    snapshot: Snapshot,
    policy: ResolvedPolicy,
    *,
    pass_key_prefix: str = "pass",
    claim_extension_schema: Mapping[str, Any] | None = None,
    option_extension_schema: Mapping[str, Any] | None = None,
) -> PassNormalization:
    participant_id = opinion.source.participant_id
    pass_key = f"{pass_key_prefix}:{participant_id}:{opinion.source.run_id or opinion.source.node_id or ''}"
    errors: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []
    reasons: list[str] = []
    raw_ref = opinion.raw_ref or opinion.source.raw_ref
    if opinion.source.participant_id == "":
        return PassNormalization(
            opinion=opinion,
            status=opinion.status,
            valid_original=False,
            legal_empty=False,
            errors=({"path": "$.source.participant_id", "error": "missing_participant_id"},),
            reasons=("missing_participant_id",),
            raw_ref=raw_ref,
            pass_key=pass_key,
        )
    if opinion.status != "completed":
        reasons.append(opinion.status)
        if opinion.stop_reason:
            reasons.append(str(opinion.stop_reason))
        return PassNormalization(
            opinion=opinion,
            status=opinion.status,
            valid_original=False,
            legal_empty=False,
            errors=tuple(errors),
            reasons=tuple(dict.fromkeys(reasons)),
            raw_ref=raw_ref,
            pass_key=pass_key,
        )
    if opinion.parse_errors:
        errors.extend(
            item if isinstance(item, dict) else {"path": "$", "error": str(item)}
            for item in opinion.parse_errors
        )
        return PassNormalization(
            opinion=opinion,
            status=opinion.status,
            valid_original=False,
            legal_empty=False,
            errors=tuple(errors),
            reasons=tuple(dict.fromkeys(["pass_parse_errors", *[str(e.get("error", "")) for e in errors if isinstance(e, dict)]])),
            raw_ref=raw_ref,
            pass_key=pass_key,
        )

    raw_output = opinion.output
    raw_text: str | None = None
    if isinstance(raw_output, str):
        raw_text = raw_output
    if raw_text is not None:
        if len(raw_text.encode("utf-8")) > _max_output_bytes(policy):
            errors.append({"path": "$", "error": "output_too_large"})
            return PassNormalization(
                opinion=opinion,
                status=opinion.status,
                valid_original=False,
                legal_empty=False,
                errors=tuple(errors),
                reasons=("output_too_large",),
                raw_ref=raw_ref,
                pass_key=pass_key,
            )
        try:
            parsed = strict_json_loads(raw_text)
        except Exception as exc:
            errors.append({"path": "$", "error": "json_decode_error", "detail": str(exc)})
            return PassNormalization(
                opinion=opinion,
                status=opinion.status,
                valid_original=False,
                legal_empty=False,
                errors=tuple(errors),
                reasons=("json_decode_error",),
                raw_ref=raw_ref,
                pass_key=pass_key,
            )
    elif isinstance(raw_output, Mapping):
        try:
            parsed = canonical_copy(raw_output)
        except Exception as exc:
            errors.append({"path": "$", "error": "invalid_json_value", "detail": str(exc)})
            return PassNormalization(
                opinion=opinion,
                status=opinion.status,
                valid_original=False,
                legal_empty=False,
                errors=tuple(errors),
                reasons=("invalid_json_value",),
                raw_ref=raw_ref,
                pass_key=pass_key,
            )
    else:
        errors.append({"path": "$", "error": "output_not_object"})
        return PassNormalization(
            opinion=opinion,
            status=opinion.status,
            valid_original=False,
            legal_empty=False,
            errors=tuple(errors),
            reasons=("output_not_object",),
            raw_ref=raw_ref,
            pass_key=pass_key,
        )

    if not isinstance(parsed, Mapping):
        errors.append({"path": "$", "error": "output_not_object"})
        return PassNormalization(
            opinion=opinion,
            status=opinion.status,
            valid_original=False,
            legal_empty=False,
            errors=tuple(errors),
            reasons=("output_not_object",),
            raw_ref=raw_ref,
            pass_key=pass_key,
        )
    try:
        if len(canonical_json(parsed).encode("utf-8")) > _max_output_bytes(policy):
            errors.append({"path": "$", "error": "output_too_large"})
            return PassNormalization(
                opinion=opinion,
                status=opinion.status,
                valid_original=False,
                legal_empty=False,
                errors=tuple(errors),
                reasons=("output_too_large",),
                raw_ref=raw_ref,
                pass_key=pass_key,
            )
    except Exception:
        pass
    if not _source_hash_matches(raw_output, opinion.output_hash):
        errors.append({"path": "$.output_hash", "error": "output_hash_mismatch"})
        return PassNormalization(
            opinion=opinion,
            status=opinion.status,
            valid_original=False,
            legal_empty=False,
            errors=tuple(errors),
            reasons=("output_hash_mismatch",),
            raw_ref=raw_ref,
            pass_key=pass_key,
        )

    unknown_top = sorted(set(parsed) - _PASS_FIELDS)
    if unknown_top:
        errors.append(
            {"path": "$", "error": "unknown_field", "fields": unknown_top}
        )
        return PassNormalization(
            opinion=opinion,
            status=opinion.status,
            valid_original=False,
            legal_empty=False,
            errors=tuple(errors),
            reasons=("unknown_field",),
            raw_ref=raw_ref,
            pass_key=pass_key,
        )
    schema_version = parsed.get("schema_version", DELIBERATION_PASS_VERSION)
    if schema_version != DELIBERATION_PASS_VERSION:
        errors.append(
            {
                "path": "$.schema_version",
                "error": "unsupported_schema_version",
                "value": schema_version,
            }
        )
        return PassNormalization(
            opinion=opinion,
            status=opinion.status,
            valid_original=False,
            legal_empty=False,
            errors=tuple(errors),
            reasons=("unsupported_schema_version",),
            raw_ref=raw_ref,
            pass_key=pass_key,
        )

    def _list_field(name: str) -> list[Any]:
        value = parsed.get(name, [])
        if value is None:
            return []
        if not isinstance(value, list):
            errors.append({"path": f"$.{name}", "error": "must_be_list"})
            return []
        return value

    claims_raw = _list_field("claims")
    options_raw = _list_field("options")
    questions_raw = _list_field("questions")
    coverage = tuple(
        canonical_copy(item) for item in _list_field("coverage")
    )
    limitations = tuple(
        canonical_copy(item) for item in _list_field("limitations")
    )
    truncated = bool(parsed.get("truncated", False))
    if not isinstance(parsed.get("truncated", False), bool):
        errors.append({"path": "$.truncated", "error": "must_be_bool"})
        truncated = False

    # Build canonical pass source identity (provider/model from RawOpinion).
    base_source = replace(
        opinion.source,
        raw_ref=raw_ref,
    )

    claims: list[ClaimOccurrence] = []
    max_claims = _max_claims(policy)
    max_requests = _max_evidence_requests(policy)
    for index, raw_item in enumerate(claims_raw):
        path = f"/claims/{index}"
        if len(claims) >= max_claims:
            omitted.append(
                {"kind": "claim", "path": path, "reason": "max_claims_exceeded"}
            )
            continue
        if not isinstance(raw_item, Mapping):
            errors.append({"path": path, "error": "item_not_object"})
            continue
        try:
            # Parse claim core fields first; assertions are parsed item-by-item so
            # one malformed assertion cannot discard valid siblings.
            claim_core_raw = {
                k: v for k, v in raw_item.items() if k != "assertions"
            }
            claim_core_raw["assertions"] = []
            parsed_claim = parse_claim(
                claim_core_raw,
                f"{path}",
                source=base_source,
            )
        except SchemaError as exc:
            errors.append({"path": exc.path, "error": "invalid_claim", "detail": exc.message})
            continue
        # Strip host-controlled fields supplied by the participant.
        assertions_clean: list[Assertion] = []
        seen_assertion_ids: set[str] = set()
        raw_assertions = raw_item.get("assertions", []) if isinstance(raw_item, Mapping) else []
        if not isinstance(raw_assertions, (list, tuple)):
            errors.append({"path": f"{path}.assertions", "error": "must_be_list"})
            raw_assertions = []
        for a_index, raw_assertion in enumerate(raw_assertions):
            a_path = f"{path}/assertions/{a_index}"
            if not isinstance(raw_assertion, Mapping):
                errors.append({"path": a_path, "error": "assertion_not_object"})
                continue
            try:
                # Re-parse with host fields cleared on the raw dict.
                sanitized = {
                    k: v
                    for k, v in raw_assertion.items()
                    if k
                    not in {
                        "validation", "gap_reasons", "admitted_check_id",
                        "admitted_checker_version",
                    }
                }
                from agent.deliberation.parse import parse_assertion as _parse_assertion

                parsed_assertion = _parse_assertion(sanitized, a_path)
            except SchemaError as exc:
                errors.append({"path": exc.path, "error": "invalid_assertion", "detail": exc.message})
                continue
            parsed_assertion = _strip_assertion_host_fields(parsed_assertion)
            if parsed_assertion.assertion_id in seen_assertion_ids:
                parsed_assertion = replace(
                    parsed_assertion,
                    validation="assertion_invalid",
                    gap_reasons=("duplicate_assertion_id",),
                )
                errors.append(
                    {
                        "path": f"{a_path}.assertion_id",
                        "error": "duplicate_assertion_id",
                        "assertion_id": parsed_assertion.assertion_id,
                    }
                )
            else:
                seen_assertion_ids.add(parsed_assertion.assertion_id)
                admission = admit_assertion(parsed_claim, parsed_assertion, snapshot, policy)
                parsed_assertion = with_admission(parsed_assertion, admission)
            assertions_clean.append(parsed_assertion)

        extension_error = _validate_extension(
            parsed_claim.extension, claim_extension_schema, f"{path}.extension"
        )
        if extension_error is not None:
            errors.append(extension_error)
            continue

        source_id = stable_claim_id(
            snapshot.input_hash, participant_id, parsed_claim.identifier
        )
        source_pointer = f"{path}"
        claim_source = replace(
            base_source,
            pointer=source_pointer,
        )
        structure_gaps = _claim_structure_gaps(parsed_claim, snapshot, policy)
        # Normalize condition on claim.
        claim = replace(
            parsed_claim,
            id=source_id,
            object_refs=parsed_claim.object_refs,
            condition=normalize_condition(parsed_claim.condition),
            assertions=tuple(assertions_clean),
            source_claim_id=source_id,
            source=claim_source,
            raw_ref=raw_ref,
            raw_pointer=source_pointer,
            # Host recomputes structure gaps; participant-supplied
            # validation_gaps/metadata are never trusted.
            validation_gaps=tuple(dict.fromkeys(structure_gaps)),
        )
        # Truncate evidence requests beyond the per-claim cap, preserving omission.
        requests = list(claim.evidence_requests)
        if len(requests) > max_requests:
            omitted.extend(
                {
                    "kind": "evidence_request",
                    "claim_id": claim.identifier,
                    "path": f"{path}.evidence_requests/{i}",
                    "reason": "max_evidence_requests_exceeded",
                }
                for i in range(max_requests, len(requests))
            )
            claim = replace(claim, evidence_requests=tuple(requests[:max_requests]))
        # Re-run admission with final claim source/id (binding uses id/local id).
        final_assertions = []
        for assertion in claim.assertions:
            if assertion.validation == "assertion_invalid" and "duplicate_assertion_id" in assertion.gap_reasons:
                final_assertions.append(assertion)
                continue
            admission = admit_assertion(claim, assertion, snapshot, policy)
            final_assertions.append(with_admission(assertion, admission))
        claim = replace(
            claim,
            assertions=tuple(final_assertions),
            anchor_key=compute_anchor_key(
                replace(claim, assertions=tuple(final_assertions)), snapshot, policy
            ),
        )
        content_digest = _claim_content_digest(raw_item, claim)
        claims.append(
            ClaimOccurrence(
                claim=claim,
                content_digest=content_digest,
                raw_index=index,
                raw_ref=raw_ref,
                raw_pointer=source_pointer,
                participant_id=participant_id,
                pass_key=pass_key,
            )
        )

    options: list[OptionOccurrence] = []
    max_options = _max_options(policy)
    for index, raw_item in enumerate(options_raw):
        path = f"/options/{index}"
        if len(options) >= max_options:
            omitted.append(
                {"kind": "option", "path": path, "reason": "max_options_exceeded"}
            )
            continue
        if not isinstance(raw_item, Mapping):
            errors.append({"path": path, "error": "item_not_object"})
            continue
        try:
            parsed_option = parse_option(raw_item, path, source=base_source)
        except SchemaError as exc:
            errors.append({"path": exc.path, "error": "invalid_option", "detail": exc.message})
            continue
        extension_error = _validate_extension(
            parsed_option.extension, option_extension_schema, f"{path}.extension"
        )
        if extension_error is not None:
            errors.append(extension_error)
            continue
        source_id = stable_option_id(
            snapshot.input_hash, participant_id, parsed_option.identifier
        )
        option_source = replace(base_source, pointer=path)
        option = replace(
            parsed_option,
            id=source_id,
            source=option_source,
            raw_ref=raw_ref,
            raw_pointer=path,
        )
        options.append(
            OptionOccurrence(
                option=option,
                content_digest=_option_content_digest(raw_item, option),
                raw_index=index,
                raw_ref=raw_ref,
                raw_pointer=path,
                participant_id=participant_id,
                pass_key=pass_key,
            )
        )

    questions: list[ParticipantQuestion] = []
    for index, raw_question in enumerate(questions_raw):
        path = f"/questions/{index}"
        if isinstance(raw_question, str):
            text = raw_question
            local_id = f"q{index}"
            criterion_id = None
            claim_local_ids: tuple[str, ...] = ()
        elif isinstance(raw_question, Mapping):
            text = raw_question.get("text")
            if not isinstance(text, str) or not text.strip():
                errors.append({"path": path, "error": "invalid_question"})
                continue
            local_id = raw_question.get("id", raw_question.get("local_id", f"q{index}"))
            if not isinstance(local_id, str) or not local_id:
                local_id = f"q{index}"
            criterion_id = raw_question.get("criterion_id")
            if criterion_id is not None and not isinstance(criterion_id, str):
                criterion_id = None
            claim_ids_raw = raw_question.get("claim_ids", [])
            if not isinstance(claim_ids_raw, list) or not all(
                isinstance(item, str) for item in claim_ids_raw
            ):
                claim_ids_raw = []
            claim_local_ids = tuple(claim_ids_raw)
        else:
            errors.append({"path": path, "error": "invalid_question"})
            continue
        questions.append(
            ParticipantQuestion(
                participant_id=participant_id,
                local_id=local_id,
                text=text,
                criterion_id=criterion_id,
                claim_local_ids=claim_local_ids,
                raw_ref=raw_ref,
                pointer=path,
            )
        )

    legal_empty = (
        not claims
        and not options
        and bool(coverage)
        and not errors
    )
    valid_original = True
    status = "completed"
    return PassNormalization(
        opinion=opinion,
        status=status,
        valid_original=valid_original,
        legal_empty=legal_empty,
        claims=tuple(claims),
        options=tuple(options),
        questions=tuple(questions),
        errors=tuple(errors),
        omitted=tuple(omitted),
        coverage=coverage,
        limitations=limitations,
        truncated=truncated,
        reasons=(),
        raw_ref=raw_ref,
        pass_key=pass_key,
    )


def normalize(raw: RawOpinion, ctx: SourceContext) -> ValidatedPass:
    """Single-pass normalization entry (design §2.1 ``normalize(raw, ctx)``)."""
    norm = normalize_pass(raw, ctx.snapshot, ctx.policy)
    return ValidatedPass(
        participant_id=raw.source.participant_id,
        status=norm.status,
        valid_original=norm.valid_original,
        legal_empty=norm.legal_empty,
        claims=tuple(
            _annotate_isolated(occ, "duplicate_isolated") for occ in norm.claims
        ),
        options=tuple(occ.option for occ in norm.options),
        questions=norm.questions,
        errors=norm.errors,
        omitted=norm.omitted,
        reasons=norm.reasons,
    )


def _annotate_isolated(occurrence: ClaimOccurrence, _reason: str) -> Claim:
    return occurrence.claim


@dataclass
class NormalizedCorpus:
    claims: tuple[Claim, ...]
    options: tuple[Option, ...]
    pass_normalizations: tuple[PassNormalization, ...]
    questions: tuple[ParticipantQuestion, ...]
    diagnostics: dict[str, Any]
    valid_original_participants: tuple[str, ...]
    legal_empty_participants: tuple[str, ...]
    omitted: tuple[Any, ...]


def build_corpus(
    passes: tuple[RawOpinion, ...],
    snapshot: Snapshot,
    policy: ResolvedPolicy,
    *,
    profile_spec: Any = None,
) -> NormalizedCorpus:
    """Normalize all raw passes and resolve duplicate source-delivery identities."""
    claim_extension_schema = getattr(profile_spec, "claim_extension_schema", None)
    option_extension_schema = getattr(profile_spec, "option_extension_schema", None)
    normalizations: list[PassNormalization] = []
    for index, opinion in enumerate(passes):
        normalizations.append(
            normalize_pass(
                opinion,
                snapshot,
                policy,
                pass_key_prefix=f"pass{index}",
                claim_extension_schema=claim_extension_schema,
                option_extension_schema=option_extension_schema,
            )
        )

    # Merge pass-level diagnostics.
    diagnostics: dict[str, Any] = {
        "pass_errors": {},
        "omitted": [],
        "deduplicated_deliveries": [],
        "duplicate_source_id_conflicts": [],
        "duplicate_observation_conflicts": [],
        "invalid_assertions": [],
        "rejected_requests": [],
        "plan_warnings": [],
    }
    for norm in normalizations:
        pid = norm.opinion.source.participant_id
        if norm.errors:
            diagnostics["pass_errors"].setdefault(pid, []).extend(list(norm.errors))
        if norm.omitted:
            diagnostics["omitted"].extend(
                {**item, "participant_id": pid} for item in norm.omitted
            )
    omitted_all = tuple(diagnostics["omitted"]) + tuple(
        item for norm in normalizations for item in norm.omitted
    )
    # Avoid duplicates in omitted list (diagnostic list already mirrors them).
    diagnostics["omitted"] = list(dict.fromkeys(canonical_json(item) for item in diagnostics["omitted"]))
    omitted_clean: list[Any] = []
    seen_omitted: set[str] = set()
    for item in omitted_all:
        key = canonical_json(item)
        if key in seen_omitted:
            continue
        seen_omitted.add(key)
        omitted_clean.append(item)

    # Group claim occurrences by source identity (participant_id, local_id).
    by_source: dict[tuple[str, str], list[ClaimOccurrence]] = {}
    claim_occurrences: list[ClaimOccurrence] = []
    for norm in normalizations:
        for occurrence in norm.claims:
            key = (occurrence.participant_id, occurrence.claim.identifier)
            by_source.setdefault(key, []).append(occurrence)
            claim_occurrences.append(occurrence)

    final_claims: list[Claim] = []
    identity_conflicts: list[dict[str, Any]] = []
    for key in sorted(by_source):
        occurrences = sorted(
            by_source[key],
            key=lambda item: (
                item.content_digest,
                item.pass_key,
                item.raw_index,
                item.raw_pointer,
            ),
        )
        digests = {item.content_digest for item in occurrences}
        if len(digests) == 1:
            representative = occurrences[0]
            if len(occurrences) > 1:
                diagnostics["deduplicated_deliveries"].append(
                    {
                        "participant_id": key[0],
                        "local_claim_id": key[1],
                        "source_claim_id": representative.claim.id,
                        "deliveries": [
                            {
                                "raw_ref": item.raw_ref,
                                "pointer": item.raw_pointer,
                                "pass_key": item.pass_key,
                            }
                            for item in occurrences
                        ],
                        "content_digest": representative.content_digest,
                    }
                )
            final_claims.append(representative.claim)
            continue
        # Same source + same local id + different content -> preserve both isolated.
        isolated_ids: list[str] = []
        conflict_records: list[dict[str, Any]] = []
        for occurrence in occurrences:
            isolated_id = stable_id(
                "claim_isolated",
                {
                    "source_claim_id": occurrence.claim.source_claim_id,
                    "local_id": occurrence.claim.identifier,
                    "content_digest": occurrence.content_digest,
                },
                snapshot.input_hash,
            )
            isolated_ids.append(isolated_id)
            isolated_assertions = tuple(
                replace(
                    assertion,
                    validation="assertion_invalid",
                    gap_reasons=tuple(
                        dict.fromkeys([*assertion.gap_reasons, "duplicate_source_id_conflict"])
                    ),
                    admitted_check_id=None,
                    admitted_checker_version=None,
                )
                for assertion in occurrence.claim.assertions
            )
            isolated_claim = replace(
                occurrence.claim,
                id=isolated_id,
                assertions=isolated_assertions,
                validation_gaps=tuple(
                    dict.fromkeys(
                        [*occurrence.claim.validation_gaps, "duplicate_source_id_conflict"]
                    )
                ),
            )
            final_claims.append(isolated_claim)
            conflict_records.append(
                {
                    "isolated_claim_id": isolated_id,
                    "raw_ref": occurrence.raw_ref,
                    "pointer": occurrence.raw_pointer,
                    "pass_key": occurrence.pass_key,
                    "content_digest": occurrence.content_digest,
                    "statement": occurrence.claim.statement,
                }
            )
        conflict = {
            "code": "duplicate_source_id_conflict",
            "participant_id": key[0],
            "local_claim_id": key[1],
            "ambiguous_source_claim_id": occurrences[0].claim.source_claim_id,
            "isolated_claim_ids": sorted(isolated_ids),
            "occurrences": sorted(
                conflict_records, key=lambda item: item["isolated_claim_id"]
            ),
        }
        identity_conflicts.append(conflict)
    if identity_conflicts:
        diagnostics["duplicate_source_id_conflicts"] = sorted(
            identity_conflicts, key=lambda item: (item["participant_id"], item["local_claim_id"])
        )

    # Options: duplicate handling for same source identity.
    option_by_source: dict[tuple[str, str], list[OptionOccurrence]] = {}
    for norm in normalizations:
        for occurrence in norm.options:
            option_by_source.setdefault(
                (occurrence.participant_id, occurrence.option.identifier), []
            ).append(occurrence)
    final_options: list[Option] = []
    for key in sorted(option_by_source):
        occurrences = sorted(
            option_by_source[key],
            key=lambda item: (item.content_digest, item.pass_key, item.raw_index),
        )
        digests = {item.content_digest for item in occurrences}
        if len(digests) == 1:
            representative = occurrences[0]
            if len(occurrences) > 1:
                diagnostics["deduplicated_deliveries"].append(
                    {
                        "participant_id": key[0],
                        "local_option_id": key[1],
                        "option_id": representative.option.id,
                        "deliveries": [
                            {
                                "raw_ref": item.raw_ref,
                                "pointer": item.raw_pointer,
                                "pass_key": item.pass_key,
                            }
                            for item in occurrences
                        ],
                        "content_digest": representative.content_digest,
                    }
                )
            final_options.append(representative.option)
        else:
            # Options cannot silently merge; isolate each occurrence.
            isolated_options = []
            for occurrence in occurrences:
                isolated_id = stable_id(
                    "option_isolated",
                    {
                        "option_id": occurrence.option.id,
                        "local_id": occurrence.option.identifier,
                        "content_digest": occurrence.content_digest,
                    },
                    snapshot.input_hash,
                )
                isolated_options.append(replace(occurrence.option, id=isolated_id))
            diagnostics["duplicate_source_id_conflicts"].append(
                {
                    "code": "duplicate_source_id_conflict",
                    "participant_id": key[0],
                    "local_option_id": key[1],
                    "ambiguous_option_id": occurrences[0].option.id,
                    "isolated_option_ids": sorted(item.id for item in isolated_options),
                    "occurrences": [
                        {
                            "isolated_option_id": item.id,
                            "raw_ref": occurrence.raw_ref,
                            "pointer": occurrence.raw_pointer,
                            "content_digest": occurrence.content_digest,
                            "title": occurrence.option.title,
                        }
                        for item, occurrence in zip(isolated_options, occurrences)
                    ],
                }
            )
            # Isolated ambiguous options are kept for preservation but not selectable
            # as active candidates (they carry no claims; marked in diagnostics).
            final_options.extend(isolated_options)

    # Collect participant questions.
    questions: list[ParticipantQuestion] = []
    for norm in normalizations:
        questions.extend(norm.questions)

    # Invalid assertion diagnostics (handy for report/trace and tests).
    for claim in final_claims:
        for assertion in claim.assertions:
            if assertion.validation != "valid":
                diagnostics["invalid_assertions"].append(
                    {
                        "claim_id": claim.id,
                        "local_claim_id": claim.identifier,
                        "assertion_id": assertion.assertion_id,
                        "gap_reasons": list(assertion.gap_reasons),
                    }
                )

    valid_participants = tuple(
        sorted(
            {
                norm.opinion.source.participant_id
                for norm in normalizations
                if norm.valid_original
            }
        )
    )
    legal_empty = tuple(
        sorted(
            {
                norm.opinion.source.participant_id
                for norm in normalizations
                if norm.valid_original and norm.legal_empty
            }
        )
    )
    return NormalizedCorpus(
        claims=tuple(sorted(final_claims, key=lambda item: item.id)),
        options=tuple(sorted(final_options, key=lambda item: item.id)),
        pass_normalizations=tuple(normalizations),
        questions=tuple(questions),
        diagnostics=diagnostics,
        valid_original_participants=valid_participants,
        legal_empty_participants=legal_empty,
        omitted=tuple(omitted_clean),
    )


__all__ = [
    "ClaimOccurrence",
    "NormalizedCorpus",
    "OptionOccurrence",
    "PassNormalization",
    "ParticipantQuestion",
    "SourceContext",
    "ValidatedPass",
    "build_corpus",
    "compute_anchor_key",
    "normalize",
    "normalize_pass",
]
