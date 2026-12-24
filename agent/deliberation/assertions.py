"""Assertion admission, evidence binding and deterministic verification rules.

Implements v8 §4.3:
- three admission checks (registered predicate, object subset/revision, params/scope);
- CheckSpec construction from validated assertions only;
- applicability + tier ranking (trusted_checker > verified_material > clues);
- one-time direction mapping from canonical predicate P to sub-assertion expected;
- same-tier conflict -> disputed; lower-tier conflict -> context + preserved dissent;
- indirect evidence -> likely only when the registered policy allows it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from agent.deliberation.canonical import (
    canonical_copy,
    canonical_digest,
    canonical_json,
    normalize_condition,
    sha256_hex,
    stable_id,
)
from agent.deliberation.models import (
    Assertion,
    AssertionEvidence,
    AssertionKey,
    CheckSpec,
    Claim,
    Observation,
    ObjectRef,
    Snapshot,
)
from agent.deliberation.parsing import validate_closed_schema
from agent.deliberation.policy import (
    CheckerSpec,
    PredicateSpec,
    ResolvedPolicy,
    VERIFICATION_VALUES,
)

TIER_RANK = {
    "trusted_checker": 3,
    "verified_material": 2,
    "user_supplied": 1,
    "model_claim": 0,
}
DIRECT_TIERS = ("trusted_checker", "verified_material")


def resolve_alias(object_id: str, policy: ResolvedPolicy) -> str:
    current = object_id
    seen: set[str] = set()
    while current in policy.object_aliases:
        if current in seen:
            return current
        seen.add(current)
        current = policy.object_aliases[current]
    return current


def _alias_ref(ref: ObjectRef, policy: ResolvedPolicy) -> ObjectRef:
    canonical_id = resolve_alias(ref.object_id, policy)
    if canonical_id == ref.object_id:
        return ref
    return ObjectRef(
        object_id=canonical_id,
        kind=ref.kind,
        revision=ref.revision,
        locator=ref.locator,
        span=ref.span,
        digest=ref.digest,
        extension=ref.extension,
    )


def _ref_provided_fields(ref: ObjectRef) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "object_id": ref.object_id,
        "kind": ref.kind,
        "revision": ref.revision,
    }
    for name in ("locator", "span", "digest", "extension"):
        value = getattr(ref, name)
        if value is not None:
            fields[name] = value
    return fields


def _snapshot_object(ref: ObjectRef, snapshot: Snapshot, policy: ResolvedPolicy) -> tuple[ObjectRef | None, str | None]:
    """Resolve a claim/assertion ref against snapshot objects and return gaps."""
    resolved = _alias_ref(ref, policy)
    candidates = [obj for obj in snapshot.objects if obj.object_id == resolved.object_id]
    if not candidates:
        return None, "object_not_in_snapshot"
    if not resolved.revision:
        return None, "missing_revision"
    matches = [
        obj
        for obj in candidates
        if obj.revision == resolved.revision and obj.kind == resolved.kind
    ]
    if not matches:
        if any(obj.revision == resolved.revision for obj in candidates):
            return None, "object_kind_mismatch"
        return None, "object_revision_mismatch"
    match = matches[0]
    if any(
        obj.revision == resolved.revision and obj.kind != resolved.kind
        for obj in candidates
    ):
        return None, "object_kind_mismatch"
    if not ref.revision:
        return None, "missing_revision"
    if match.revision is None or not str(match.revision):
        return None, "snapshot_missing_revision"
    provided = _ref_provided_fields(resolved)
    for field_name, value in provided.items():
        expected_value = getattr(match, field_name)
        if field_name in ("object_id", "kind", "revision"):
            if value != expected_value:
                return None, "object_identity_mismatch"
        else:
            if expected_value is None:
                return None, "object_scope_mismatch"
            if canonical_json(value) != canonical_json(expected_value):
                return None, "object_scope_expanded"
    return match, None


def normalize_claim_refs(
    refs: tuple[ObjectRef, ...],
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> tuple[tuple[ObjectRef, ...], tuple[str, ...]]:
    """Canonicalize claim object refs; return gaps for malformed/unknown refs."""
    canonical: list[ObjectRef] = []
    gaps: list[str] = []
    for ref in refs:
        match, gap = _snapshot_object(ref, snapshot, policy)
        if gap is not None:
            gaps.append(gap)
            continue
        assert match is not None
        canonical.append(match)
    canonical.sort(key=lambda item: canonical_json(item.to_dict()))
    return tuple(canonical), tuple(dict.fromkeys(gaps))


@dataclass(frozen=True)
class AssertionAdmission:
    valid: bool
    gap_reasons: tuple[str, ...]
    binding_mismatch: bool
    checker: CheckerSpec | None
    predicate_spec: PredicateSpec | None


def _normalize_scope_path(value: str) -> str | None:
    """Lexically normalize a scope path; reject traversal/absolute paths."""
    if not isinstance(value, str) or not value:
        return None
    if "\x00" in value or "\\" in value:
        return None
    if value.startswith("/") or (len(value) >= 2 and value[1] == ":"):
        return None
    parts: list[str] = []
    for segment in value.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(segment)
    if not parts:
        return None
    return "/".join(parts)


def _scope_authorized(scope: Any, snapshot: Snapshot) -> bool:
    if not snapshot.scope:
        return True
    if scope is None:
        return False
    if scope in snapshot.scope:
        return True
    if isinstance(scope, Mapping):
        for allowed in snapshot.scope:
            if isinstance(allowed, Mapping) and _json_subset(allowed, scope):
                return True
            if isinstance(allowed, str):
                for key in ("id", "name", "scope", "root"):
                    if scope.get(key) == allowed:
                        return True
        return False
    if isinstance(scope, str):
        normalized_scope = _normalize_scope_path(scope)
        if normalized_scope is None:
            return False
        for allowed in snapshot.scope:
            if isinstance(allowed, str):
                if scope == allowed:
                    return True
                # Colon-delimited namespace scopes (e.g. object:revision) are
                # matched exactly or by a safe namespace prefix.
                if ":" in allowed and scope.startswith(allowed + ":"):
                    return True
                normalized_allowed = _normalize_scope_path(allowed)
                if normalized_allowed is None:
                    continue
                if normalized_scope == normalized_allowed:
                    return True
                if normalized_scope.startswith(normalized_allowed + "/"):
                    return True
            elif isinstance(allowed, Mapping):
                for key in ("id", "name", "scope", "root"):
                    if allowed.get(key) == scope:
                        return True
        return False
    return False


def _json_subset(small: Any, large: Any) -> bool:
    """True when ``small`` is structurally contained in ``large`` (generic JSON)."""
    if isinstance(small, Mapping):
        if not isinstance(large, Mapping):
            return False
        return all(key in large and _json_subset(value, large[key]) for key, value in small.items())
    if isinstance(small, (list, tuple)):
        if not isinstance(large, (list, tuple)):
            return False
        return all(any(_json_subset(item, candidate) for candidate in large) for item in small)
    return small == large


def _scope_applicable(scope: Any, spec: PredicateSpec) -> bool:
    applicable = spec.applicable_scope
    if applicable is None:
        return True
    if isinstance(applicable, list):
        return scope in applicable or (
            isinstance(scope, Mapping)
            and any(scope.get(k) in applicable for k in ("id", "name", "scope", "root"))
        )
    if isinstance(applicable, str):
        return scope == applicable
    if isinstance(applicable, Mapping):
        try:
            validate_closed_schema(scope, applicable, "scope")
            return True
        except Exception:
            return False
    return scope == applicable


def _role_allowed(spec: PredicateSpec, role: str) -> bool:
    if not spec.allowed_roles:
        return True
    return role in spec.allowed_roles


def _use_allowed(spec: PredicateSpec) -> bool:
    if not spec.allowed_uses:
        return True
    return bool(set(spec.allowed_uses) & {"verification", "assertion", "check", "finding"})


def _interim_checker_for(
    claim: Claim,
    assertion: Assertion,
    policy: ResolvedPolicy,
) -> tuple[CheckerSpec | None, PredicateSpec | None, tuple[str, ...]]:
    """Resolve one verifier for the assertion predicate.

    Every explicitly chosen ``check_id``/version must declare the predicate.  A
    host-admitted binding or a request naming a checker is checked here; request
    mismatches are also reported later by :func:`build_check_specs`.
    """
    gaps: list[str] = []
    predicate = assertion.assertion_key.predicate
    declaring = policy.checkers_declaring(predicate)
    if not declaring:
        return None, None, ("unknown_predicate",)

    # Assertion admission only considers the host-stamped binding (if any).
    # Request-level check_id/version selection is validated in build_check_specs;
    # a bad request must not invalidate an otherwise admissible assertion.
    explicit: list[tuple[str, str | None]] = []
    if assertion.admitted_check_id:
        explicit.append((assertion.admitted_check_id, assertion.admitted_checker_version))

    chosen: list[tuple[CheckerSpec, PredicateSpec]] = []
    for check_id, version in explicit:
        candidates = policy.checkers_declaring(predicate)
        matching_id = [c for c in candidates if c.check_id == check_id]
        if not matching_id:
            known_checker = policy.checker(check_id, version)
            if known_checker is None:
                gaps.append("checker_not_registered")
            else:
                gaps.append("check_predicate_mismatch")
            continue
        if version is not None:
            matching_id = [c for c in matching_id if c.checker_version == version]
            if not matching_id:
                gaps.append("checker_version_mismatch")
                continue
        chosen.extend((checker, checker.predicate(predicate)) for checker in matching_id)  # type: ignore[arg-type]

    if not chosen:
        # No explicit or all invalid explicit -> any declaring checker may be used
        # for admission only when there was no explicit binding at all.
        if explicit:
            return None, None, tuple(dict.fromkeys(gaps or ["checker_not_registered"]))
        chosen = [(checker, checker.predicate(predicate)) for checker in declaring]  # type: ignore[misc]

    usable: list[tuple[CheckerSpec, PredicateSpec]] = []
    rejected_reason: str | None = None
    for checker, predicate_spec in chosen:
        assert predicate_spec is not None
        if not _use_allowed(predicate_spec):
            rejected_reason = rejected_reason or "predicate_use_denied"
            continue
        if not _role_allowed(predicate_spec, assertion.role):
            rejected_reason = rejected_reason or "predicate_role_denied"
            continue
        usable.append((checker, predicate_spec))
    if not usable:
        return None, None, tuple(dict.fromkeys([*gaps, rejected_reason or "predicate_role_denied"]))
    usable.sort(key=lambda pair: (pair[0].check_id, pair[0].checker_version))
    return usable[0][0], usable[0][1], tuple(dict.fromkeys(gaps))


def _request_targets_assertion(
    request: Mapping[str, Any],
    claim: Claim,
    assertion: Assertion,
    *,
    strict: bool,
) -> bool:
    target_assertion = request.get("target_assertion_id", request.get("assertion_id"))
    target_claim = request.get("target_claim_id", request.get("claim_id"))
    if strict:
        if target_assertion != assertion.assertion_id:
            return False
        if target_claim is not None and target_claim not in (claim.id, claim.identifier):
            return False
        return True
    if target_assertion is None:
        return False
    if target_assertion != assertion.assertion_id:
        return False
    if target_claim is not None and target_claim not in (claim.id, claim.identifier):
        return False
    return True


def admit_assertion(
    claim: Claim,
    assertion: Assertion,
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> AssertionAdmission:
    """Apply the three admission checks from §4.3.

    Returns a pure result; callers attach ``validation`` / ``gap_reasons`` to a
    new Assertion copy (never mutating the parsed input).
    """
    gaps: list[str] = []
    binding_mismatch = False
    key = assertion.assertion_key

    checker, predicate_spec, predicate_gaps = _interim_checker_for(
        claim, assertion, policy
    )
    gaps.extend(predicate_gaps)
    if checker is None or predicate_spec is None:
        # still run structural checks to report all gap reasons deterministically
        pass

    # --- object subset + snapshot revisions --------------------------------
    if not key.object_refs:
        gaps.append("empty_object_refs")
    claim_canonical, claim_gaps = normalize_claim_refs(
        claim.object_refs, snapshot, policy
    )
    if claim_gaps:
        gaps.extend(claim_gaps)
    canonical_claim_ids = {canonical_json(item.to_dict()) for item in claim_canonical}

    canonical_assertion_refs: list[ObjectRef] = []
    for ref in key.object_refs:
        match, gap = _snapshot_object(ref, snapshot, policy)
        if gap is not None:
            gaps.append(gap)
            if gap in (
                "object_not_in_snapshot",
                "object_revision_mismatch",
                "object_kind_mismatch",
                "object_scope_expanded",
                "object_scope_mismatch",
                "object_identity_mismatch",
                "missing_revision",
            ):
                binding_mismatch = True
            continue
        assert match is not None
        canonical_assertion_refs.append(match)
        if canonical_json(match.to_dict()) not in canonical_claim_ids:
            gaps.append("assertion_object_not_in_claim")
            binding_mismatch = True

    # Criterion binding (criteria are snapshot objects when they carry a version).
    if key.criterion_id is not None:
        criterion = snapshot.criterion_by_id(key.criterion_id)
        if criterion is None:
            gaps.append("criterion_not_in_snapshot")
        if claim.criterion_ids and key.criterion_id not in claim.criterion_ids:
            gaps.append("criterion_not_in_claim")
            binding_mismatch = True
    if key.condition != normalize_condition(claim.condition):
        gaps.append("assertion_condition_conflict")

    # --- params / scope schema + snapshot authorization ---------------------
    if not isinstance(key.params, Mapping):
        gaps.append("params_schema_mismatch")
    if predicate_spec is not None:
        if isinstance(key.params, Mapping):
            try:
                validate_closed_schema(key.params, predicate_spec.params_schema, "params")
            except Exception:
                gaps.append("params_schema_mismatch")
        if predicate_spec.scope_schema is not None:
            try:
                validate_closed_schema(key.scope, predicate_spec.scope_schema, "scope")
            except Exception:
                gaps.append("scope_schema_mismatch")
        if not _scope_applicable(key.scope, predicate_spec):
            gaps.append("scope_not_applicable")
        if not _scope_authorized(key.scope, snapshot):
            gaps.append("scope_not_authorized")
    else:
        if key.scope is None:
            gaps.append("missing_scope")
        elif not _scope_authorized(key.scope, snapshot):
            gaps.append("scope_not_authorized")

    unique_gaps = tuple(dict.fromkeys(gaps))
    if binding_mismatch and "assertion_binding_mismatch" not in unique_gaps:
        unique_gaps = (*unique_gaps, "assertion_binding_mismatch")
    valid = not unique_gaps
    return AssertionAdmission(
        valid=valid,
        gap_reasons=unique_gaps,
        binding_mismatch=binding_mismatch,
        checker=checker if valid else None,
        predicate_spec=predicate_spec if valid else None,
    )


def with_admission(assertion: Assertion, admission: AssertionAdmission) -> Assertion:
    return Assertion(
        assertion_id=assertion.assertion_id,
        assertion_key=assertion.assertion_key,
        expected=assertion.expected,
        role=assertion.role,
        raw_span=assertion.raw_span,
        validation="valid" if admission.valid else "assertion_invalid",
        gap_reasons=admission.gap_reasons,
        extension=assertion.extension,
        admitted_check_id=admission.checker.check_id if admission.valid and admission.checker else None,
        admitted_checker_version=(
            admission.checker.checker_version
            if admission.valid and admission.checker
            else None
        ),
    )


@dataclass(frozen=True)
class CheckSpecResult:
    specs: tuple[CheckSpec, ...]
    rejected: tuple[dict[str, Any], ...]


def build_check_specs(
    claim: Claim,
    assertion: Assertion,
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> CheckSpecResult:
    """Resolve a claim's evidence requests into CheckSpecs for one assertion.

    The host copies ``assertion_key`` from the validated assertion; requests can
    never rewrite predicate/params/scope/condition/object refs.
    """
    if assertion.validation != "valid":
        return CheckSpecResult((), ())
    key = assertion.assertion_key
    specs: list[CheckSpec] = []
    rejected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw_request in enumerate(claim.evidence_requests):
        request = raw_request if isinstance(raw_request, Mapping) else None
        mismatch_reason: str | None = None
        if request is None:
            rejected.append(
                {"request_index": index, "reason": "assertion_binding_mismatch",
                 "detail": "evidence request must be an object"}
            )
            continue
        target_assertion = request.get("target_assertion_id", request.get("assertion_id"))
        target_claim = request.get("target_claim_id", request.get("claim_id"))
        if target_claim is not None and target_claim not in (claim.id, claim.identifier):
            rejected.append(
                {
                    "request_index": index,
                    "reason": "assertion_binding_mismatch",
                    "detail": "evidence request targets a different or unknown claim",
                    "target_claim_id": target_claim,
                    "target_assertion_id": target_assertion,
                }
            )
            continue
        if target_assertion != assertion.assertion_id:
            if target_assertion is None:
                mismatch_reason = "assertion_binding_mismatch"
            elif target_assertion in {item.assertion_id for item in claim.assertions}:
                # Belongs to a sibling assertion; that assertion's pass handles it.
                continue
            else:
                rejected.append(
                    {
                        "request_index": index,
                        "reason": "assertion_binding_mismatch",
                        "detail": "evidence request targets an unknown assertion",
                        "target_claim_id": target_claim,
                        "target_assertion_id": target_assertion,
                    }
                )
                continue
        if mismatch_reason is None:
            # Requests may echo key fields; any disagreement is a rewrite attempt.
            for field_name, actual in (
                ("predicate", key.predicate),
                ("condition", key.condition),
                ("criterion_id", key.criterion_id),
            ):
                if field_name in request and request.get(field_name) != actual:
                    mismatch_reason = "assertion_binding_mismatch"
                    break
        if mismatch_reason is None and "params" in request:
            if canonical_json(canonical_copy(request["params"])) != canonical_json(
                canonical_copy(key.params)
            ):
                mismatch_reason = "assertion_binding_mismatch"
        if mismatch_reason is None and "scope" in request:
            if canonical_json(canonical_copy(request["scope"])) != canonical_json(
                canonical_copy(key.scope)
            ):
                mismatch_reason = "assertion_binding_mismatch"
        if mismatch_reason is None and "object_refs" in request:
            try:
                req_refs = tuple(
                    ObjectRef(**item) if isinstance(item, Mapping) else None
                    for item in request["object_refs"]
                )
                req_canonical = sorted(
                    (
                        _snapshot_object(ref, snapshot, policy)[0]
                        for ref in req_refs
                        if ref is not None
                    ),
                    key=lambda item: canonical_json(item.to_dict()) if item is not None else "",
                )
            except Exception:
                req_canonical = []
            actual_canonical = sorted(
                (
                    _snapshot_object(ref, snapshot, policy)[0]
                    for ref in key.object_refs
                ),
                key=lambda item: canonical_json(item.to_dict()) if item is not None else "",
            )
            if [item.to_dict() for item in req_canonical if item] != [
                item.to_dict() for item in actual_canonical if item
            ]:
                mismatch_reason = "assertion_binding_mismatch"
        if mismatch_reason is None:
            explicit_check = request.get("check_id")
            explicit_version = request.get("checker_version")
            if explicit_check is None:
                explicit_check = assertion.admitted_check_id
                explicit_version = explicit_version or assertion.admitted_checker_version
                if explicit_check is None:
                    declaring = policy.checkers_declaring(key.predicate)
                    declaring = [
                        c
                        for c in declaring
                        if _use_allowed(c.predicate(key.predicate))  # type: ignore[arg-type]
                        and _role_allowed(c.predicate(key.predicate), assertion.role)  # type: ignore[arg-type]
                    ]
                    if not declaring:
                        rejected.append(
                            {"request_index": index, "reason": "unknown_predicate",
                             "detail": f"no checker declares {key.predicate!r}"}
                        )
                        continue
                    explicit_check = declaring[0].check_id
                    explicit_version = declaring[0].checker_version
            if not isinstance(explicit_check, str) or not explicit_check:
                mismatch_reason = "checker_not_registered"
            else:
                candidates = [
                    checker
                    for checker in policy.checkers_declaring(key.predicate)
                    if checker.check_id == explicit_check
                ]
                if not candidates:
                    if policy.checker(explicit_check, explicit_version) is None:
                        mismatch_reason = "checker_not_registered"
                    else:
                        mismatch_reason = "check_predicate_mismatch"
                elif explicit_version is not None:
                    candidates = [
                        checker
                        for checker in candidates
                        if checker.checker_version == explicit_version
                    ]
                    if not candidates:
                        mismatch_reason = "checker_version_mismatch"
                if mismatch_reason is None and candidates:
                    predicate_spec = candidates[0].predicate(key.predicate)
                    if predicate_spec is None or not _role_allowed(
                        predicate_spec, assertion.role
                    ):
                        mismatch_reason = "predicate_role_denied"
                    elif not _use_allowed(predicate_spec):
                        mismatch_reason = "predicate_use_denied"
                    if mismatch_reason is None:
                        query_payload = {
                            "claim": claim.id,
                            "assertion": assertion.assertion_id,
                            "request_index": index,
                            "check_id": candidates[0].check_id,
                            "checker_version": candidates[0].checker_version,
                            "predicate": key.predicate,
                            "params": key.params,
                            "scope": key.scope,
                        }
                        query_id = (
                            "Q_"
                            + sha256_hex(canonical_json(query_payload))[:12]
                        )
                        spec = CheckSpec(
                            query_id=query_id,
                            target_claim_id=claim.id,
                            target_assertion_id=assertion.assertion_id,
                            assertion_key=key,
                            check_id=candidates[0].check_id,
                            checker_version=candidates[0].checker_version,
                            input_hash=snapshot.input_hash,
                            params=canonical_copy(key.params),
                            scope=canonical_copy(key.scope),
                        )
                        spec_digest = canonical_digest(spec.to_dict())
                        if spec_digest not in seen:
                            seen.add(spec_digest)
                            specs.append(spec)
        if mismatch_reason is not None:
            rejected.append(
                {
                    "request_index": index,
                    "reason": mismatch_reason,
                    "target_claim_id": target_claim,
                    "target_assertion_id": target_assertion,
                }
            )
    specs.sort(key=lambda item: (item.query_id, item.check_id, item.checker_version))
    return CheckSpecResult(tuple(specs), tuple(rejected))


def assertion_key_digest(key: AssertionKey) -> str:
    return canonical_digest(_canonical_key_dict(key))


def _canonical_key_dict(
    key: AssertionKey,
    snapshot: Snapshot | None = None,
    policy: ResolvedPolicy | None = None,
) -> dict[str, Any]:
    refs_list: list[dict[str, Any]] = []
    for item in key.object_refs:
        if snapshot is not None and policy is not None:
            canonical, gap = _snapshot_object(item, snapshot, policy)
            if gap is None and canonical is not None:
                refs_list.append(canonical_copy(canonical.to_dict()))
                continue
        refs_list.append(canonical_copy(item.to_dict()))
    refs = sorted(refs_list, key=lambda item: canonical_json(item))
    return {
        "criterion_id": key.criterion_id,
        "object_refs": refs,
        "condition": normalize_condition(key.condition),
        "params": canonical_copy(key.params),
        "scope": canonical_copy(key.scope),
        "predicate": key.predicate,
    }


def direction_mapping(expected: str, relation: str) -> str | None:
    """Single direction mapping table from §4.3 (relative to canonical P)."""
    if expected == "holds":
        if relation == "supports":
            return "verified_true"
        if relation == "refutes":
            return "verified_false"
    elif expected == "not_holds":
        if relation == "supports":
            return "verified_false"
        if relation == "refutes":
            return "verified_true"
    return None


def likely_mapping(expected: str, relation: str) -> str | None:
    if expected == "holds":
        if relation == "supports":
            return "likely_true"
        if relation == "refutes":
            return "likely_false"
    elif expected == "not_holds":
        if relation == "supports":
            return "likely_false"
        if relation == "refutes":
            return "likely_true"
    return None


def likely_allowed_for(
    policy: ResolvedPolicy,
    *,
    check_id: str,
    predicate: str,
    role: str,
    expected: str,
    verification: str,
) -> bool:
    for grant in policy.decision_policy.grants:
        if grant.check_id != check_id or grant.predicate != predicate:
            continue
        if grant.role != role or grant.expected != expected:
            continue
        if verification in grant.allowed_verifications:
            return True
    return False


def _observation_trusted(
    observation: Observation,
    policy: ResolvedPolicy,
) -> tuple[bool, str | None, CheckerSpec | None]:
    checker = policy.checker(observation.check_id, observation.checker_version)
    if checker is None:
        return False, "checker_not_registered", None
    if observation.source_tier == "trusted_checker":
        if observation.issuer != observation.check_id:
            return False, "untrusted_checker_issuer", checker
        return True, None, checker
    if observation.source_tier == "verified_material":
        if (
            not observation.issuer
            or observation.issuer != observation.check_id
            or observation.issuer not in policy.verified_material_sources
        ):
            return False, "untrusted_material_source", checker
        return True, None, checker
    return False, "untrusted_tier", checker


def _assertion_key_matches(
    observation: Observation,
    assertion_key: AssertionKey,
    snapshot: Snapshot | None = None,
    policy: ResolvedPolicy | None = None,
) -> bool:
    if observation.assertion_key is None:
        return False
    return canonical_json(
        _canonical_key_dict(observation.assertion_key, snapshot, policy)
    ) == canonical_json(_canonical_key_dict(assertion_key, snapshot, policy))


def _observation_object_matches(
    observation: Observation,
    assertion_key: AssertionKey,
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> bool:
    obs_object, gap = _snapshot_object(observation.object_ref, snapshot, policy)
    if gap is not None or obs_object is None:
        return False
    allowed = set()
    for ref in assertion_key.object_refs:
        canonical, _ = _snapshot_object(ref, snapshot, policy)
        if canonical is not None:
            allowed.add(canonical_json(canonical.to_dict()))
    return canonical_json(obs_object.to_dict()) in allowed


@dataclass
class EvidenceBinding:
    observation: Observation
    binding_valid: bool
    direct: bool
    indirect: bool
    effective_relation: str
    mapping_result: str
    tier_rank: int
    reasons: tuple[str, ...] = ()
    applied: bool = False
    lower_tier_conflict: bool = False
    adopted_evidence_ids: tuple[str, ...] = ()

    def to_view(self) -> AssertionEvidence:
        return AssertionEvidence(
            evidence_id=self.observation.id,
            source_tier=self.observation.source_tier,
            relation=self.observation.relation,
            effective_relation=self.effective_relation,
            mapping_result=self.mapping_result,
            reason="; ".join(self.reasons) if self.reasons else None,
        )


@dataclass(frozen=True)
class AssertionSettlement:
    verification: str | None
    display_status: str | None
    mapping_results: Mapping[str, str]
    effective_relations: Mapping[str, str]
    binding_reasons: Mapping[str, tuple[str, ...]]
    evidence_ids: tuple[str, ...]
    gap_reasons: tuple[str, ...]
    verification_next: tuple[str, ...]
    rule_ids: tuple[str, ...]
    same_tier_conflict: dict[str, Any] | None = None
    lower_tier_conflict: dict[str, Any] | None = None
    conflict_evidence_ids: tuple[str, ...] = ()


def bind_and_settle_assertion(
    claim: Claim,
    assertion: Assertion,
    observations: tuple[Observation, ...],
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> tuple[tuple[EvidenceBinding, ...], AssertionSettlement]:
    key = assertion.assertion_key
    bindings: list[EvidenceBinding] = []
    observed_ids = {obs.id: obs for obs in observations}
    if len(observed_ids) != len(observations):
        # Duplicate observation ids are handled by the replay layer (isolated);
        # here keep only the first canonical entry deterministically.
        pass

    for observation in observations:
        reasons: list[str] = []
        target_claim = observation.target_claim_id
        target_assertion = observation.target_assertion_id
        if target_claim is None or target_assertion is None:
            # Context-only imported observation: only attach when its key/object
            # match this assertion; never used for direct verification.
            if not _assertion_key_matches(observation, key, snapshot, policy):
                continue
            if not _observation_object_matches(observation, key, snapshot, policy):
                continue
            bindings.append(
                EvidenceBinding(
                    observation=observation,
                    binding_valid=False,
                    direct=False,
                    indirect=False,
                    effective_relation="context",
                    mapping_result="not_applied",
                    tier_rank=TIER_RANK.get(observation.source_tier, -1),
                    reasons=("missing_target_ids",),
                )
            )
            continue
        if target_claim != claim.id or target_assertion != assertion.assertion_id:
            continue

        binding_valid = True
        trusted, trust_reason, checker = _observation_trusted(observation, policy)
        if not trusted:
            binding_valid = False
            reasons.append(trust_reason or "untrusted_tier")
        else:
            assert checker is not None
            pred_spec = checker.predicate(key.predicate)
            if pred_spec is None:
                binding_valid = False
                reasons.append("predicate_not_declared_by_checker")
            elif not _role_allowed(pred_spec, assertion.role):
                binding_valid = False
                reasons.append("predicate_role_denied")
            elif not _use_allowed(pred_spec):
                binding_valid = False
                reasons.append("predicate_use_denied")
        if observation.input_hash != snapshot.input_hash:
            binding_valid = False
            reasons.append("stale_input_hash")
        if observation.status != "ok":
            binding_valid = False
            reasons.append(f"observation_{observation.status}")
        if observation.assertion_key is None:
            binding_valid = False
            reasons.append("missing_assertion_key")
        elif not _assertion_key_matches(observation, key, snapshot, policy):
            binding_valid = False
            reasons.append("assertion_binding_mismatch")
        if not _observation_object_matches(observation, key, snapshot, policy):
            binding_valid = False
            reasons.append("object_scope_mismatch")
        if observation.params is not None:
            try:
                if canonical_json(canonical_copy(observation.params)) != canonical_json(
                    canonical_copy(key.params)
                ):
                    binding_valid = False
                    reasons.append("assertion_binding_mismatch")
            except Exception:
                binding_valid = False
                reasons.append("assertion_binding_mismatch")
        if observation.scope is not None:
            try:
                if canonical_json(canonical_copy(observation.scope)) != canonical_json(
                    canonical_copy(key.scope)
                ):
                    binding_valid = False
                    reasons.append("assertion_binding_mismatch")
            except Exception:
                binding_valid = False
                reasons.append("assertion_binding_mismatch")

        relation = observation.relation
        direct = (
            binding_valid
            and observation.source_tier in DIRECT_TIERS
            and observation.strength == "direct"
            and relation in ("supports", "refutes")
        )
        indirect = (
            binding_valid
            and observation.source_tier in DIRECT_TIERS
            and observation.strength == "indirect"
            and relation in ("supports", "refutes")
        )
        if relation in ("context", "inconclusive"):
            reasons.append("context_only_observation")
        elif observation.strength == "none":
            reasons.append("no_strength")
        effective = relation if relation in ("supports", "refutes", "context", "inconclusive") else "context"
        bindings.append(
            EvidenceBinding(
                observation=observation,
                binding_valid=binding_valid,
                direct=direct,
                indirect=indirect,
                effective_relation=effective,
                mapping_result="not_applied",
                tier_rank=TIER_RANK.get(observation.source_tier, -1),
                reasons=tuple(dict.fromkeys(reasons)),
                applied=direct,
            )
        )

    bindings.sort(key=lambda item: item.observation.id)

    # --- select highest applicable trust tier ------------------------------
    direct_bindings = [item for item in bindings if item.direct]
    indirect_bindings = [item for item in bindings if item.indirect]
    gap_reasons: list[str] = []
    rule_ids: list[str] = []
    same_tier_conflict_payload: dict[str, Any] | None = None
    lower_tier_conflict_payload: dict[str, Any] | None = None
    conflict_evidence_ids: list[str] = []
    verification: str | None = None
    display_status: str | None = None

    if direct_bindings:
        highest = max(item.tier_rank for item in direct_bindings)
        top = [item for item in direct_bindings if item.tier_rank == highest]
        lower = [item for item in direct_bindings if item.tier_rank < highest]
        top_supports = [item for item in top if item.observation.relation == "supports"]
        top_refutes = [item for item in top if item.observation.relation == "refutes"]
        for item in top:
            mapped = direction_mapping(assertion.expected, item.observation.relation)
            item.mapping_result = mapped or "not_applied"
            item.applied = mapped is not None
        if top_supports and top_refutes:
            verification = "disputed"
            display_status = "disputed"
            gap_reasons.append("same_tier_evidence_conflict")
            rule_ids.append("same_tier_conflict.v1")
            conflict_evidence_ids = [
                item.observation.id
                for item in sorted(top, key=lambda b: b.observation.id)
            ]
            same_tier_conflict_payload = {
                "tier": top[0].observation.source_tier,
                "supports_ids": sorted(item.observation.id for item in top_supports),
                "refutes_ids": sorted(item.observation.id for item in top_refutes),
                "check_ids": sorted({item.observation.check_id for item in top}),
                "reason": "same_tier_direct_evidence_conflict",
            }
            # Lower-tier evidence remains context when top-level is disputed too.
            for item in lower:
                item.effective_relation = "context"
                item.mapping_result = "not_applied"
                item.lower_tier_conflict = True
                item.reasons = (*item.reasons, "lower_tier_conflict")
        else:
            direction = "supports" if top_supports else "refutes"
            mapped = direction_mapping(assertion.expected, direction)
            verification = mapped
            display_status = "confirmed"
            rule_ids.append("direction_mapping.v1")
            contradiction = False
            adopted_ids = sorted(item.observation.id for item in top)
            for item in lower:
                if item.observation.relation != direction:
                    contradiction = True
                    item.effective_relation = "context"
                    item.mapping_result = "not_applied"
                    item.lower_tier_conflict = True
                    item.adopted_evidence_ids = tuple(adopted_ids)
                    item.reasons = (*item.reasons, "lower_tier_conflict")
                else:
                    mapped_lower = direction_mapping(
                        assertion.expected, item.observation.relation
                    )
                    item.mapping_result = mapped_lower or "not_applied"
            if contradiction:
                gap_reasons.append("lower_tier_conflict")
                rule_ids.append("lower_tier_conflict.v1")
                lower_tier_conflict_payload = {
                    "adopted_evidence_ids": adopted_ids,
                    "adopted_tier": top[0].observation.source_tier,
                    "lower_tier_context_ids": sorted(
                        item.observation.id for item in lower if item.lower_tier_conflict
                    ),
                    "reason": "lower_tier_opposite_evidence_demoted_to_context",
                }
            # Indirect evidence at higher/lower tier never overrides direct evidence.
            for item in indirect_bindings:
                item.mapping_result = "not_applied"
                item.reasons = (*item.reasons, "direct_evidence_present")
    elif indirect_bindings:
        highest = max(item.tier_rank for item in indirect_bindings)
        top = [item for item in indirect_bindings if item.tier_rank == highest]
        directions = {item.observation.relation for item in top}
        expected_likely = likely_mapping(
            assertion.expected, next(iter(directions)) if len(directions) == 1 else "supports"
        )
        allowed = len(directions) == 1 and expected_likely is not None and all(
            likely_allowed_for(
                policy,
                check_id=item.observation.check_id,
                predicate=key.predicate,
                role=assertion.role,
                expected=assertion.expected,
                verification=expected_likely,
            )
            for item in top
        )
        if len(directions) > 1:
            verification = "unsubstantiated"
            display_status = "unsubstantiated"
            gap_reasons.append("conflicting_indirect_evidence")
            for item in indirect_bindings:
                item.mapping_result = "not_applied"
        elif allowed and expected_likely is not None:
            verification = expected_likely
            display_status = "likely"
            gap_reasons.append("indirect_evidence")
            rule_ids.append("indirect_likely.v1")
            for item in top:
                item.mapping_result = likely_mapping(
                    assertion.expected, item.observation.relation
                ) or "not_applied"
            for item in indirect_bindings:
                if item not in top:
                    item.mapping_result = "not_applied"
        else:
            verification = "unsubstantiated"
            display_status = "unsubstantiated"
            gap_reasons.append("indirect_evidence_not_granted")
            for item in indirect_bindings:
                item.mapping_result = "not_applied"
    else:
        verification = "unsubstantiated"
        display_status = "unsubstantiated"
        if not bindings:
            gap_reasons.append("missing_evidence")
        elif any(not item.binding_valid for item in bindings):
            untrusted = any(
                item.observation.source_tier in ("user_supplied", "model_claim")
                for item in bindings
            )
            gap_reasons.append(
                "only_untrusted_evidence" if untrusted else "no_applicable_direct_evidence"
            )
        else:
            gap_reasons.append("no_applicable_direct_evidence")
        for item in bindings:
            if item.binding_valid:
                item.effective_relation = "context"
            item.mapping_result = "not_applied"

    # If a valid observation was explicitly targeted to this assertion but its
    # assertion_key/params/scope disagree, record the binding mismatch code.
    if any(
        "assertion_binding_mismatch" in item.reasons for item in bindings
    ):
        gap_reasons.append("assertion_binding_mismatch")

    verification_next = _verification_next(claim, assertion, policy)
    evidence_ids = tuple(item.observation.id for item in bindings)
    return tuple(bindings), AssertionSettlement(
        verification=verification,
        display_status=display_status,
        mapping_results={item.observation.id: item.mapping_result for item in bindings},
        effective_relations={
            item.observation.id: item.effective_relation for item in bindings
        },
        binding_reasons={item.observation.id: item.reasons for item in bindings},
        evidence_ids=evidence_ids,
        gap_reasons=tuple(dict.fromkeys(gap_reasons)),
        verification_next=verification_next,
        rule_ids=tuple(dict.fromkeys(rule_ids)),
        same_tier_conflict=same_tier_conflict_payload,
        lower_tier_conflict=lower_tier_conflict_payload,
        conflict_evidence_ids=tuple(conflict_evidence_ids),
    )


def _verification_next(
    claim: Claim,
    assertion: Assertion,
    policy: ResolvedPolicy,
) -> tuple[str, ...]:
    suggestions: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        if value and value not in seen:
            seen.add(value)
            suggestions.append(value)

    for request in claim.evidence_requests:
        if isinstance(request, Mapping):
            check_id = request.get("check_id")
            predicate = request.get("predicate") or assertion.assertion_key.predicate
            if isinstance(check_id, str) and check_id:
                add(f"run_check:{check_id}:{predicate}")
    for item in claim.suggested_checks:
        if isinstance(item, str) and item:
            add(f"run_check:{item}:{assertion.assertion_key.predicate}")
        elif isinstance(item, Mapping):
            check_id = item.get("check_id")
            predicate = item.get("predicate") or assertion.assertion_key.predicate
            if isinstance(check_id, str) and check_id:
                add(f"run_check:{check_id}:{predicate}")
    if not suggestions:
        for checker in sorted(
            policy.checkers_declaring(assertion.assertion_key.predicate),
            key=lambda item: (item.check_id, item.checker_version),
        ):
            add(f"run_check:{checker.check_id}:{assertion.assertion_key.predicate}")
    if not suggestions:
        add(f"supply_evidence:{assertion.assertion_key.predicate}")
    return tuple(suggestions)


def assertion_evidence_rows(
    bindings: tuple[EvidenceBinding, ...],
) -> tuple[AssertionEvidence, ...]:
    return tuple(item.to_view() for item in bindings)


def observation_refs_for_claim(claim: Claim, assertion: Assertion) -> tuple[str, str]:
    return claim.id, assertion.assertion_id


__all__ = [
    "AssertionAdmission",
    "AssertionSettlement",
    "CheckSpecResult",
    "EvidenceBinding",
    "TIER_RANK",
    "DIRECT_TIERS",
    "admit_assertion",
    "assertion_evidence_rows",
    "assertion_key_digest",
    "bind_and_settle_assertion",
    "build_check_specs",
    "direction_mapping",
    "likely_allowed_for",
    "likely_mapping",
    "normalize_claim_refs",
    "resolve_alias",
    "with_admission",
]
