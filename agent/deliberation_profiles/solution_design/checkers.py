"""Trusted zero-execution evidence checkers for the solution_design profile."""
from __future__ import annotations

from typing import Any, Mapping

from agent.deliberation.canonical import canonical_json, sha256_hex
from agent.deliberation.models import CheckSpec, ObjectRef, Observation, Snapshot
from agent.deliberation.policy import CheckerSpec, PredicateSpec

CHECKER_VERSION = "1.0.0"
_SCOPE = {"type": ["string", "object", "array", "null"]}


def _spec(check_id: str, predicates: list[PredicateSpec]) -> CheckerSpec:
    return CheckerSpec(
        check_id=check_id,
        checker_version=CHECKER_VERSION,
        predicates=tuple(predicates),
        capability_id=check_id,
    )


def solution_design_checker_specs() -> dict[str, CheckerSpec]:
    return {
        "interface_lookup": _spec(
            "interface_lookup",
            [
                PredicateSpec(
                    predicate="interface_exists",
                    params_schema={
                        "type": "object",
                        "properties": {"name": {"type": "string", "minLength": 1}},
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE,
                    allowed_uses=("verification", "assertion"),
                ),
                PredicateSpec(
                    predicate="signature_matches",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "minLength": 1},
                            "signature": {"type": "string", "minLength": 1},
                        },
                        "required": ["name", "signature"],
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE,
                    allowed_uses=("verification", "assertion"),
                ),
            ],
        ),
        "dependency_snapshot": _spec(
            "dependency_snapshot",
            [
                PredicateSpec(
                    predicate="dependency_present",
                    params_schema={
                        "type": "object",
                        "properties": {"name": {"type": "string", "minLength": 1}},
                        "required": ["name"],
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE,
                    allowed_uses=("verification", "assertion"),
                ),
                PredicateSpec(
                    predicate="dependency_absent",
                    params_schema={
                        "type": "object",
                        "properties": {"name": {"type": "string", "minLength": 1}},
                        "required": ["name"],
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE,
                    allowed_uses=("verification", "assertion"),
                ),
            ],
        ),
    }


def _obs(
    query: CheckSpec,
    snapshot: Snapshot,
    *,
    status: str,
    relation: str,
    strength: str,
    result: Any,
    reason: str = "",
) -> Observation:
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
    ref = (
        query.assertion_key.object_refs[0]
        if query.assertion_key.object_refs
        else ObjectRef(object_id="_none", kind="unknown")
    )
    return Observation(
        id=f"E_{digest}",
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
        source_tier="trusted_checker",
        status=status,
        relation=relation,
        strength=strength,
        observed_at="",
        reason=reason,
        issuer=query.check_id,
    )


def _interfaces(snapshot: Snapshot) -> list[ObjectRef]:
    return [obj for obj in snapshot.objects if obj.kind == "interface"]


def _dependencies(snapshot: Snapshot) -> list[ObjectRef]:
    return [obj for obj in snapshot.objects if obj.kind == "dependency"]


class _SolutionDesignCheckers:
    def check(self, capability_id: str, query: CheckSpec, snapshot: Snapshot) -> Observation:
        try:
            if capability_id == "interface_lookup":
                return self._interface_lookup(query, snapshot)
            if capability_id == "dependency_snapshot":
                return self._dependency_snapshot(query, snapshot)
        except Exception as exc:  # noqa: BLE001
            return _obs(
                query, snapshot, status="error", relation="context", strength="none",
                result={"error": "checker_exception", "detail": str(exc)},
                reason="checker_exception",
            )
        return _obs(
            query, snapshot, status="denied", relation="context", strength="none",
            result={"error": "unknown_capability"}, reason="unknown_capability",
        )

    def _interface_lookup(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = query.params if isinstance(query.params, Mapping) else {}
        predicate = query.assertion_key.predicate
        interfaces = _interfaces(snapshot)
        if predicate == "interface_exists":
            name = params.get("name")
            if isinstance(name, str) and name:
                matches = [
                    obj
                    for obj in interfaces
                    if isinstance(obj.extension, Mapping) and obj.extension.get("name") == name
                ]
            else:
                ref_ids = {ref.object_id for ref in query.assertion_key.object_refs}
                matches = [obj for obj in interfaces if obj.object_id in ref_ids]
                if not matches and not ref_ids:
                    matches = interfaces
            if not matches and not interfaces:
                # No interface inventory in the frozen snapshot: absence cannot be
                # confirmed as a complete negative.
                omitted = [
                    item for item in snapshot.omitted
                    if isinstance(item, Mapping) and "interface" in str(item.get("kind", ""))
                ]
                if omitted:
                    return _obs(
                        query, snapshot, status="missing", relation="context",
                        strength="none", result={"interface_exists": False, "reason": "omitted"},
                        reason="interface_inventory_omitted",
                    )
            return _obs(
                query,
                snapshot,
                status="ok",
                relation="supports" if matches else "refutes",
                strength="direct",
                result={
                    "interface_exists": bool(matches),
                    "interfaces": [
                        {
                            "name": obj.extension.get("name"),
                            "signature": obj.extension.get("signature"),
                            "revision": obj.revision,
                        }
                        if isinstance(obj.extension, Mapping)
                        else obj.object_id
                        for obj in matches
                    ],
                },
                reason="interface inventory existence only; not behavior compatibility",
            )
        if predicate == "signature_matches":
            name = params.get("name")
            signature = params.get("signature")
            if not isinstance(name, str) or not name or not isinstance(signature, str):
                return _obs(query, snapshot, status="denied", relation="context",
                            strength="none", result={"error": "missing_signature_param"},
                            reason="missing_signature_param")
            matches = [
                obj
                for obj in interfaces
                if isinstance(obj.extension, Mapping) and obj.extension.get("name") == name
            ]
            if not matches:
                return _obs(query, snapshot, status="missing", relation="context",
                            strength="none",
                            result={"signature_matches": False, "reason": "interface_missing"},
                            reason="interface_missing")
            actual = matches[0].extension.get("signature")
            matched = actual == signature
            return _obs(
                query,
                snapshot,
                status="ok",
                relation="supports" if matched else "refutes",
                strength="direct",
                result={
                    "signature_matches": matched,
                    "name": name,
                    "expected_signature": signature,
                    "actual_signature": actual,
                },
                reason="registered interface signature comparison",
            )
        return _obs(query, snapshot, status="denied", relation="context", strength="none",
                    result={"error": "predicate_not_handled"}, reason="predicate_not_handled")

    def _dependency_snapshot(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = query.params if isinstance(query.params, Mapping) else {}
        predicate = query.assertion_key.predicate
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "missing_name_param"}, reason="missing_name_param")
        dependencies = _dependencies(snapshot)
        present_objs = [
            obj
            for obj in dependencies
            if isinstance(obj.extension, Mapping) and obj.extension.get("name") == name
        ]
        present = bool(present_objs)
        if predicate == "dependency_present":
            holds = present
        elif predicate == "dependency_absent":
            holds = not present
        else:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "predicate_not_handled"}, reason="predicate_not_handled")
        return _obs(
            query,
            snapshot,
            status="ok",
            relation="supports" if holds else "refutes",
            strength="direct",
            result={
                predicate: holds,
                "dependency": name,
                "matches": [
                    {"name": obj.extension.get("name"), "version": obj.extension.get("version")}
                    for obj in present_objs
                ],
            },
            reason="frozen dependency snapshot lookup",
        )


_CHECKERS = _SolutionDesignCheckers()


def make_solution_design_adapter(capability_id: str):
    def _check(query: CheckSpec, snapshot: Snapshot) -> Observation:
        return _CHECKERS.check(capability_id, query, snapshot)

    return _check


def register_solution_design_checkers(components) -> None:
    for capability_id, spec in solution_design_checker_specs().items():
        components.register_checker(
            capability_id, spec, make_solution_design_adapter(capability_id)
        )


__all__ = [
    "make_solution_design_adapter",
    "register_solution_design_checkers",
    "solution_design_checker_specs",
]
