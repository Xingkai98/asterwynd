"""Generic minimal evidence checkers built into the deliberation core (§6.4).

These checkers are domain-neutral and only read the frozen snapshot.  Domain
specific checkers live in profile packs; ``exact_excerpt`` and
``scope_completeness`` require a profile-registered ``object_text_reader`` /
``search_scope`` and return ``denied(capability_not_registered)`` otherwise.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from agent.deliberation.canonical import canonical_json, sha256_hex
from agent.deliberation.models import (
    CheckSpec,
    ObjectRef,
    Observation,
    Snapshot,
)
from agent.deliberation.policy import CheckerSpec, PredicateSpec

CHECKER_VERSION = "1.0.0"


def _spec(
    check_id: str,
    predicates: list[PredicateSpec],
    *,
    capability_id: str | None = None,
) -> CheckerSpec:
    return CheckerSpec(
        check_id=check_id,
        checker_version=CHECKER_VERSION,
        predicates=tuple(predicates),
        capability_id=capability_id or check_id,
    )


def generic_checker_specs() -> dict[str, CheckerSpec]:
    """Return the generic minimal checker declarations keyed by capability id."""
    return {
        "reference_exists": _spec(
            "reference_exists",
            [
                PredicateSpec(
                    predicate="reference_exists",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "object_id": {"type": "string"},
                            "revision": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                    scope_schema={"type": ["string", "object", "array", "null"]},
                    allowed_uses=("verification", "assertion"),
                )
            ],
        ),
        "digest_match": _spec(
            "digest_match",
            [
                PredicateSpec(
                    predicate="digest_matches",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "digest": {"type": "string", "minLength": 1},
                            "object_id": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                    scope_schema={"type": ["string", "object", "array", "null"]},
                    allowed_uses=("verification", "assertion"),
                )
            ],
        ),
        "literal_requirement": _spec(
            "literal_requirement",
            [
                PredicateSpec(
                    predicate="literal_requirement_present",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "literal": {"type": "string", "minLength": 1},
                            "criterion_id": {"type": "string"},
                        },
                        "required": ["literal"],
                        "additionalProperties": False,
                    },
                    scope_schema={"type": ["string", "object", "array", "null"]},
                    allowed_uses=("verification", "assertion"),
                )
            ],
        ),
        "criteria_read": _spec(
            "criteria_read",
            [
                PredicateSpec(
                    predicate="criterion_declared",
                    params_schema={
                        "type": "object",
                        "properties": {"criterion_id": {"type": "string"}},
                        "additionalProperties": False,
                    },
                    scope_schema={"type": ["string", "object", "array", "null"]},
                    allowed_uses=("verification", "assertion"),
                ),
                PredicateSpec(
                    predicate="criterion_text_matches",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "criterion_id": {"type": "string"},
                            "substring": {"type": "string"},
                            "text": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                    scope_schema={"type": ["string", "object", "array", "null"]},
                    allowed_uses=("verification", "assertion"),
                ),
            ],
        ),
        "exact_excerpt": _spec(
            "exact_excerpt",
            [
                PredicateSpec(
                    predicate="excerpt_matches",
                    params_schema={
                        "anyOf": [
                            {
                                "type": "object",
                                "properties": {"excerpt": {"type": "string", "minLength": 1}},
                                "required": ["excerpt"],
                                "additionalProperties": False,
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "excerpt_hash": {"type": "string", "minLength": 1},
                                    "excerpt": {"type": "string"},
                                },
                                "required": ["excerpt_hash"],
                                "additionalProperties": False,
                            },
                        ]
                    },
                    scope_schema={"type": ["string", "object", "array", "null"]},
                    allowed_uses=("verification", "assertion"),
                )
            ],
        ),
        "scope_completeness": _spec(
            "scope_completeness",
            [
                PredicateSpec(
                    predicate="scope_completeness",
                    params_schema={
                        "type": "object",
                        "properties": {"reason": {"type": "string"}},
                        "additionalProperties": False,
                    },
                    scope_schema={"type": ["string", "object", "array", "null"]},
                    allowed_uses=("verification", "assertion"),
                )
            ],
        ),
    }


def _observation_id(query: CheckSpec, result: Any, status: str) -> str:
    digest = sha256_hex(
        canonical_json(
            {
                "query_id": query.query_id,
                "check_id": query.check_id,
                "checker_version": query.checker_version,
                "target_claim_id": query.target_claim_id,
                "target_assertion_id": query.target_assertion_id,
                "result": result,
                "status": status,
            }
        )
    )[:12]
    return f"E_{digest}"


def _target_object_ref(query: CheckSpec, snapshot: Snapshot) -> ObjectRef:
    if query.assertion_key.object_refs:
        return query.assertion_key.object_refs[0]
    for obj in snapshot.objects:
        if obj.object_id == query.target_claim_id:
            return obj
    return ObjectRef(object_id="_none", kind="unknown")


def _observation(
    query: CheckSpec,
    snapshot: Snapshot,
    *,
    status: str,
    relation: str,
    strength: str,
    result: Any,
    reason: str = "",
    source_tier: str = "trusted_checker",
    excerpt: str | None = None,
    object_ref: ObjectRef | None = None,
) -> Observation:
    obs_id = _observation_id(query, result, status)
    ref = object_ref or _target_object_ref(query, snapshot)
    return Observation(
        id=obs_id,
        query_id=query.query_id,
        object_ref=ref,
        check_id=query.check_id,
        checker_version=query.checker_version,
        input_hash=query.input_hash,
        target_claim_id=query.target_claim_id,
        target_assertion_id=query.target_assertion_id,
        assertion_key=query.assertion_key,
        scope=query.scope,
        params=query.params,
        result=result,
        source_tier=source_tier,
        status=status,
        relation=relation,
        strength=strength,
        observed_at="",
        reason=reason,
        issuer=query.check_id if source_tier == "trusted_checker" else None,
        excerpt=excerpt,
    )


def _denied(query: CheckSpec, snapshot: Snapshot, reason: str) -> Observation:
    return _observation(
        query,
        snapshot,
        status="denied",
        relation="context",
        strength="none",
        result={"error": reason},
        reason=reason,
    )


def _read_object_text(reader: Any, snapshot: Snapshot, ref: ObjectRef) -> str | None:
    """Invoke a trusted profile object_text_reader (callable or object)."""
    if reader is None:
        return None
    try:
        if callable(reader) and not hasattr(reader, "render") and not hasattr(reader, "render_text"):
            result = reader(snapshot, ref)
        elif hasattr(reader, "render_text"):
            result = reader.render_text(snapshot, ref)
        elif hasattr(reader, "render"):
            result = reader.render(ref, snapshot)
        elif callable(reader):
            result = reader(snapshot, ref)
        else:
            return None
    except Exception:
        return None
    if isinstance(result, Mapping):
        for key in ("text", "content"):
            value = result.get(key)
            if isinstance(value, str):
                return value
        return None
    if isinstance(result, str):
        return result
    return None


def _inspect_search_scope(search_scope: Any, snapshot: Snapshot, scope: Any) -> tuple[bool, Any]:
    if search_scope is None:
        return False, {"error": "capability_not_registered"}
    try:
        if callable(search_scope) and not hasattr(search_scope, "check"):
            result = search_scope(snapshot, scope)
        elif hasattr(search_scope, "check"):
            result = search_scope.check(snapshot, scope)
        else:
            return False, {"error": "invalid_search_scope_component"}
    except Exception as exc:
        return False, {"error": "search_scope_error", "detail": str(exc)}
    if isinstance(result, Mapping):
        complete = bool(result.get("complete"))
        return complete, dict(result)
    if isinstance(result, bool):
        return result, {"complete": result}
    return False, {"error": "invalid_search_scope_result"}


def run_generic_check(
    capability_id: str,
    query: CheckSpec,
    snapshot: Snapshot,
    *,
    text_reader: Any = None,
    search_scope: Any = None,
) -> Observation:
    """Execute one generic minimal checker; always returns an Observation."""
    try:
        return _run_generic_check(
            capability_id,
            query,
            snapshot,
            text_reader=text_reader,
            search_scope=search_scope,
        )
    except Exception as exc:  # noqa: BLE001 - checker failure is denied, never fabricated
        return _observation(
            query,
            snapshot,
            status="error",
            relation="context",
            strength="none",
            result={"error": "checker_exception", "detail": str(exc)},
            reason="checker_exception",
        )


def _bound_criterion_id(
    query: CheckSpec, snapshot: Snapshot
) -> tuple[str | None, str | None]:
    """Resolve the target criterion solely from assertion-key binding.

    Params may echo the key criterion id but can never contradict the key's
    criterion_id field or criterion object refs.  Returns (criterion_id, error).
    """
    key = query.assertion_key
    params = query.params if isinstance(query.params, Mapping) else {}
    key_params = key.params if isinstance(key.params, Mapping) else {}
    key_param_cid = key_params.get("criterion_id")
    query_param_cid = params.get("criterion_id")
    if (
        isinstance(key_param_cid, str)
        and isinstance(query_param_cid, str)
        and key_param_cid != query_param_cid
    ):
        return None, "assertion_binding_mismatch"
    ref_criteria = [
        ref.object_id.split(":", 1)[1]
        for ref in key.object_refs
        if isinstance(ref.object_id, str) and ref.object_id.startswith("criterion:")
    ]
    if len(set(ref_criteria)) > 1:
        return None, "assertion_binding_mismatch"
    ref_cid = ref_criteria[0] if ref_criteria else None
    if key.criterion_id is not None and ref_cid is not None and key.criterion_id != ref_cid:
        return None, "assertion_binding_mismatch"
    bound = key.criterion_id or ref_cid or (
        key_param_cid if isinstance(key_param_cid, str) and key_param_cid else None
    )
    for candidate in (query_param_cid,):
        if (
            isinstance(candidate, str)
            and candidate
            and bound is not None
            and candidate != bound
        ):
            return None, "assertion_binding_mismatch"
    if bound is None and isinstance(query_param_cid, str) and query_param_cid:
        bound = query_param_cid
    return bound, None


def _run_generic_check(
    capability_id: str,
    query: CheckSpec,
    snapshot: Snapshot,
    *,
    text_reader: Any,
    search_scope: Any,
) -> Observation:
    key = query.assertion_key
    params = query.params if isinstance(query.params, Mapping) else {}
    predicate = key.predicate

    if capability_id == "reference_exists":
        if not key.object_refs:
            return _denied(query, snapshot, "missing_object_ref")
        object_id = params.get("object_id")
        revision = params.get("revision")
        if isinstance(object_id, str):
            policy_match = any(
                ref.object_id == object_id
                and (revision is None or ref.revision == revision)
                for ref in key.object_refs
            )
            if not policy_match:
                return _denied(query, snapshot, "assertion_binding_mismatch")
        if isinstance(revision, str) and not any(
            ref.revision == revision for ref in key.object_refs
        ):
            return _denied(query, snapshot, "assertion_binding_mismatch")
        refs = {
            (ref.object_id, ref.kind, ref.revision)
            for ref in key.object_refs
        }
        candidates = [
            obj
            for obj in snapshot.objects
            if (obj.object_id, obj.kind, obj.revision) in refs
        ]
        exists = bool(candidates)
        return _observation(
            query,
            snapshot,
            status="ok",
            relation="supports" if exists else "refutes",
            strength="direct",
            result={
                "reference_exists": exists,
                "object_ids": sorted({obj.object_id for obj in candidates}),
            },
            reason="reference existence within frozen snapshot",
        )

    if capability_id == "digest_match":
        expected_digest = params.get("digest")
        if not isinstance(expected_digest, str) or not expected_digest:
            return _denied(query, snapshot, "missing_digest_param")
        object_id = params.get("object_id")
        refs = key.object_refs
        if not refs:
            return _denied(query, snapshot, "missing_object_ref")
        if isinstance(object_id, str) and not any(ref.object_id == object_id for ref in refs):
            return _denied(query, snapshot, "assertion_binding_mismatch")
        wanted = {ref.object_id for ref in refs}
        objects = [obj for obj in snapshot.objects if obj.object_id in wanted]
        if not objects:
            return _observation(
                query,
                snapshot,
                status="missing",
                relation="context",
                strength="none",
                result={"digest_matches": False, "reason": "object_missing"},
                reason="object_missing",
            )
        digests = [obj.digest for obj in objects]
        if any(not digest for digest in digests):
            return _observation(
                query,
                snapshot,
                status="missing",
                relation="context",
                strength="none",
                result={"digest_matches": False, "reason": "object_digest_missing"},
                reason="object_digest_missing",
            )
        matched = all(_normalize_digest(digest) == _normalize_digest(expected_digest) for digest in digests)
        return _observation(
            query,
            snapshot,
            status="ok",
            relation="supports" if matched else "refutes",
            strength="direct",
            result={"digest_matches": matched, "digests": sorted(digests)},
            reason="snapshot object digest comparison",
        )

    if capability_id == "literal_requirement":
        if predicate != "literal_requirement_present":
            return _denied(query, snapshot, "predicate_not_handled")
        literal = params.get("literal")
        if not isinstance(literal, str) or not literal:
            return _denied(query, snapshot, "missing_literal_param")
        criterion_id, bind_err = _bound_criterion_id(query, snapshot)
        if bind_err is not None:
            return _denied(query, snapshot, bind_err)
        if not criterion_id:
            return _denied(query, snapshot, "missing_criterion_id")
        criterion = snapshot.criterion_by_id(criterion_id)
        if criterion is None:
            return _observation(
                query, snapshot, status="missing", relation="context",
                strength="none",
                result={"literal_requirement_present": None, "reason": "criterion_missing"},
                reason="criterion_missing",
            )
        present = literal in criterion.text
        return _observation(
            query, snapshot,
            status="ok", relation="supports" if present else "refutes",
            strength="direct",
            result={
                "literal_requirement_present": present,
                "criterion_id": criterion_id,
                "searched_texts": 1,
            },
            reason="selected criterion literal comparison",
        )

    if capability_id == "criteria_read":
        criterion_id, bind_err = _bound_criterion_id(query, snapshot)
        if bind_err is not None:
            return _denied(query, snapshot, bind_err)
        if predicate == "criterion_declared":
            if not isinstance(criterion_id, str) or not criterion_id:
                return _denied(query, snapshot, "missing_criterion_id")
            exists = snapshot.criterion_by_id(criterion_id) is not None
            return _observation(
                query, snapshot,
                status="ok", relation="supports" if exists else "refutes",
                strength="direct",
                result={"criterion_declared": exists, "criterion_id": criterion_id},
                reason="criterion declaration lookup",
            )
        if predicate == "criterion_text_matches":
            if not isinstance(criterion_id, str) or not criterion_id:
                return _denied(query, snapshot, "missing_criterion_id")
            criterion = snapshot.criterion_by_id(criterion_id)
            if criterion is None:
                return _observation(
                    query, snapshot, status="missing", relation="context",
                    strength="none",
                    result={"criterion_text_matches": False, "reason": "criterion_missing"},
                    reason="criterion_missing",
                )
            substring = params.get("substring")
            exact = params.get("text")
            if isinstance(substring, str):
                matched = substring in criterion.text
            elif isinstance(exact, str):
                matched = criterion.text.strip() == exact.strip()
            else:
                return _denied(query, snapshot, "missing_comparison_text")
            return _observation(
                query, snapshot,
                status="ok", relation="supports" if matched else "refutes",
                strength="direct",
                result={
                    "criterion_text_matches": matched,
                    "criterion_id": criterion.id,
                    "matched_text": matched,
                },
                reason="criterion original text comparison",
            )
        return _denied(query, snapshot, "predicate_not_handled")

    if capability_id == "exact_excerpt":
        if predicate != "excerpt_matches":
            return _denied(query, snapshot, "predicate_not_handled")
        if text_reader is None:
            return _denied(query, snapshot, "capability_not_registered")
        if not key.object_refs:
            return _denied(query, snapshot, "missing_object_ref")
        ref = key.object_refs[0]
        text = _read_object_text(text_reader, snapshot, ref)
        if text is None:
            return _observation(
                query,
                snapshot,
                status="missing",
                relation="context",
                strength="none",
                result={"excerpt_matches": False, "reason": "object_text_unavailable"},
                reason="object_text_unavailable",
            )
        excerpt = params.get("excerpt")
        excerpt_hash = params.get("excerpt_hash")
        if isinstance(excerpt, str) and excerpt:
            matched = excerpt in text
            matched_hash = sha256_hex(excerpt)
        elif isinstance(excerpt_hash, str) and excerpt_hash:
            normalized = excerpt_hash.split(":", 1)[-1]
            line_hashes = {sha256_hex(line) for line in text.splitlines()}
            text_hash = sha256_hex(text)
            matched = normalized in line_hashes or normalized == text_hash or normalized in {
                sha256_hex(line.strip()) for line in text.splitlines()
            }
            matched_hash = normalized
        else:
            return _denied(query, snapshot, "missing_excerpt_param")
        result = {
            "excerpt_matches": matched,
            "context_complete": False,
            "excerpt_hash": matched_hash,
        }
        return _observation(
            query,
            snapshot,
            status="ok",
            relation="supports" if matched else "refutes",
            strength="direct",
            result=result,
            reason="excerpt existence only; context completeness not verified",
            excerpt=excerpt if isinstance(excerpt, str) else None,
        )

    if capability_id == "scope_completeness":
        if predicate != "scope_completeness":
            return _denied(query, snapshot, "predicate_not_handled")
        if search_scope is None:
            return _denied(query, snapshot, "capability_not_registered")
        complete, detail = _inspect_search_scope(search_scope, snapshot, query.scope)
        result = {"scope_completeness": complete, **detail}
        return _observation(
            query,
            snapshot,
            status="ok",
            relation="supports" if complete else "refutes",
            strength="direct",
            result=result,
            reason="search scope completeness declared by profile component",
        )

    return _denied(query, snapshot, "unknown_capability")


def _normalize_digest(value: str) -> str:
    return value.split(":", 1)[-1]


@dataclass
class GenericEvidenceAdapter:
    """``EvidenceAdapter`` implementation for a generic capability."""

    capability_id: str
    text_reader: Any = None
    search_scope: Any = None

    def check(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        return run_generic_check(
            self.capability_id,
            query,
            snapshot,
            text_reader=self.text_reader,
            search_scope=self.search_scope,
        )


def register_generic_checkers(components: Any) -> None:
    """Register all generic minimal checkers into ``TrustedComponents``."""
    for capability_id, spec in generic_checker_specs().items():
        adapter = GenericEvidenceAdapter(capability_id)
        components.register_checker(capability_id, spec, adapter)


__all__ = [
    "CHECKER_VERSION",
    "GenericEvidenceAdapter",
    "generic_checker_specs",
    "register_generic_checkers",
    "run_generic_check",
]
