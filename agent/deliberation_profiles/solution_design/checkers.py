"""Trusted zero-execution evidence checkers for the solution_design profile."""
from __future__ import annotations

from typing import Any, Mapping

from agent.deliberation.canonical import canonical_copy, canonical_json, sha256_hex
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


def _key_params(query: CheckSpec, snapshot: Snapshot) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve params from the assertion key and reject query-param overrides."""
    key = query.assertion_key
    key_params = key.params if isinstance(key.params, Mapping) else None
    query_params = query.params if isinstance(query.params, Mapping) else None
    if key_params is None or query_params is None:
        return None, "missing_params"
    if canonical_json(canonical_copy(key_params)) != canonical_json(canonical_copy(query_params)):
        return None, "assertion_binding_mismatch"
    return dict(key_params), None


def _inventory_state(snapshot: Snapshot, kind: str, flag_key: str) -> bool:
    """Return True only when the snapshot explicitly covers this inventory."""
    extension = snapshot.extension if isinstance(snapshot.extension, Mapping) else {}
    if extension.get(flag_key) != "provided":
        return False
    for item in snapshot.omitted:
        if not isinstance(item, Mapping):
            continue
        item_kind = str(item.get("kind", ""))
        if kind in item_kind and item.get("blocking", True):
            return False
    return True


def _ref_matches_name(
    query: CheckSpec, snapshot: Snapshot, kind: str, name: str
) -> bool:
    """Reject object refs that target a different object of the same kind.

    Opaque refs must be checked against snapshot object metadata as well.
    Requirement/criterion refs legitimately support an absence/presence claim
    about an inventory item that has no object of its own.
    """
    for ref in query.assertion_key.object_refs:
        ref_is_target_kind = ref.kind == kind or ref.object_id.startswith(f"{kind}:")
        if not ref_is_target_kind:
            continue
        if ref.kind not in (kind, "unknown", ""):
            return False
        if ref.object_id.startswith(f"{kind}:") and ref.object_id != f"{kind}:{name}":
            return False
        if isinstance(ref.extension, Mapping):
            ref_name = ref.extension.get("name")
            if ref_name is not None and ref_name != name:
                return False
        locator = ref.locator
        if isinstance(locator, str) and locator.startswith(f"{kind}:"):
            if locator != f"{kind}:{name}":
                return False
        candidates = [
            obj
            for obj in snapshot.objects
            if obj.object_id == ref.object_id
            and (not ref.revision or obj.revision == ref.revision)
        ]
        if not candidates:
            return False
        for obj in candidates:
            if obj.kind != kind:
                return False
            if isinstance(obj.extension, Mapping):
                obj_name = obj.extension.get("name")
                if obj_name is not None and obj_name != name:
                    return False
            if obj.locator is not None and obj.locator != name:
                return False
    return True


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
        params, param_err = _key_params(query, snapshot)
        predicate = query.assertion_key.predicate
        if params is None:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": param_err or "missing_params"},
                        reason=param_err or "missing_params")
        interfaces = _interfaces(snapshot)
        complete = _inventory_state(snapshot, "interface", "interfaces_inventory")
        if predicate == "interface_exists":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                return _obs(query, snapshot, status="denied", relation="context",
                            strength="none", result={"error": "missing_name_param"},
                            reason="missing_name_param")
            if not _ref_matches_name(query, snapshot, "interface", name):
                return _obs(query, snapshot, status="denied", relation="context",
                            strength="none",
                            result={"error": "assertion_binding_mismatch"},
                            reason="assertion_binding_mismatch")
            matches = [
                obj
                for obj in interfaces
                if isinstance(obj.extension, Mapping) and obj.extension.get("name") == name
            ]
            if matches:
                return _obs(
                    query, snapshot, status="ok", relation="supports", strength="direct",
                    result={
                        "interface_exists": True,
                        "interfaces": [
                            {
                                "name": obj.extension.get("name"),
                                "signature": obj.extension.get("signature"),
                                "revision": obj.revision,
                            }
                            for obj in matches
                        ],
                    },
                    reason="interface inventory existence only; not behavior compatibility",
                )
            if not complete:
                return _obs(
                    query, snapshot, status="missing", relation="context", strength="none",
                    result={"interface_exists": None, "reason": "interface_inventory_incomplete"},
                    reason="interface_inventory_incomplete",
                )
            return _obs(
                query, snapshot, status="ok", relation="refutes", strength="direct",
                result={"interface_exists": False, "interfaces": []},
                reason="complete interface inventory contains no matching interface",
            )
        if predicate == "signature_matches":
            name = params.get("name")
            signature = params.get("signature")
            if not isinstance(name, str) or not name or not isinstance(signature, str):
                return _obs(query, snapshot, status="denied", relation="context",
                            strength="none", result={"error": "missing_signature_param"},
                            reason="missing_signature_param")
            if not _ref_matches_name(query, snapshot, "interface", name):
                return _obs(query, snapshot, status="denied", relation="context",
                            strength="none",
                            result={"error": "assertion_binding_mismatch"},
                            reason="assertion_binding_mismatch")
            matches = [
                obj
                for obj in interfaces
                if isinstance(obj.extension, Mapping) and obj.extension.get("name") == name
            ]
            if not matches:
                return _obs(
                    query, snapshot,
                    status="missing" if complete or not interfaces else "missing",
                    relation="context", strength="none",
                    result={"signature_matches": False, "reason": "interface_missing"},
                    reason="interface_missing",
                )
            signatures = {
                obj.extension.get("signature")
                for obj in matches
                if isinstance(obj.extension, Mapping)
            }
            if len(signatures) != 1:
                return _obs(
                    query, snapshot, status="missing", relation="context", strength="none",
                    result={"signature_matches": None, "reason": "ambiguous_interface",
                            "signatures": sorted(str(item) for item in signatures)},
                    reason="ambiguous_interface",
                )
            actual = next(iter(signatures))
            matched = actual == signature
            return _obs(
                query, snapshot, status="ok",
                relation="supports" if matched else "refutes", strength="direct",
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
        params, param_err = _key_params(query, snapshot)
        predicate = query.assertion_key.predicate
        if params is None:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": param_err or "missing_params"},
                        reason=param_err or "missing_params")
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "missing_name_param"}, reason="missing_name_param")
        if not _ref_matches_name(query, snapshot, "dependency", name):
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "assertion_binding_mismatch"},
                        reason="assertion_binding_mismatch")
        dependencies = _dependencies(snapshot)
        complete = _inventory_state(snapshot, "dependency", "dependencies_inventory")
        present_objs = [
            obj
            for obj in dependencies
            if isinstance(obj.extension, Mapping)
            and obj.extension.get("name") == name
            and obj.extension.get("present", True) is not False
        ]
        present = bool(present_objs)
        if predicate == "dependency_present":
            if present:
                return _obs(
                    query, snapshot, status="ok", relation="supports", strength="direct",
                    result={"dependency_present": True, "dependency": name,
                            "matches": [
                                {"name": obj.extension.get("name"), "version": obj.extension.get("version")}
                                for obj in present_objs
                            ]},
                    reason="frozen dependency snapshot lookup",
                )
            if not complete:
                return _obs(
                    query, snapshot, status="missing", relation="context", strength="none",
                    result={"dependency_present": None, "reason": "dependency_inventory_incomplete"},
                    reason="dependency_inventory_incomplete",
                )
            return _obs(
                query, snapshot, status="ok", relation="refutes", strength="direct",
                result={"dependency_present": False, "dependency": name, "matches": []},
                reason="complete dependency inventory contains no matching dependency",
            )
        if predicate == "dependency_absent":
            if present:
                return _obs(
                    query, snapshot, status="ok", relation="refutes", strength="direct",
                    result={"dependency_absent": False, "dependency": name,
                            "matches": [
                                {"name": obj.extension.get("name"), "version": obj.extension.get("version")}
                                for obj in present_objs
                            ]},
                    reason="frozen dependency snapshot shows dependency present",
                )
            if not complete:
                return _obs(
                    query, snapshot, status="missing", relation="context", strength="none",
                    result={"dependency_absent": None, "reason": "dependency_inventory_incomplete"},
                    reason="dependency_inventory_incomplete",
                )
            return _obs(
                query, snapshot, status="ok", relation="supports", strength="direct",
                result={"dependency_absent": True, "dependency": name, "matches": []},
                reason="complete dependency inventory contains no matching dependency",
            )
        return _obs(query, snapshot, status="denied", relation="context", strength="none",
                    result={"error": "predicate_not_handled"}, reason="predicate_not_handled")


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
