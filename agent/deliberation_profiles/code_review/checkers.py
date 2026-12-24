"""Trusted zero-execution evidence checkers for the code_review profile."""
from __future__ import annotations

import ast
from typing import Any, Mapping

from agent.deliberation.canonical import canonical_json, sha256_hex
from agent.deliberation.checkers import run_generic_check
from agent.deliberation.models import CheckSpec, ObjectRef, Observation, Snapshot
from agent.deliberation.policy import CheckerSpec, PredicateSpec
from agent.deliberation_profiles.code_review.adapter import (
    CodeSnapshotSearchScope,
    CodeSpanReader,
)

CHECKER_VERSION = "1.0.0"
_SCOPE_SCHEMA = {"type": ["string", "object", "array", "null"]}


def _spec(check_id: str, predicates: list[PredicateSpec]) -> CheckerSpec:
    return CheckerSpec(
        check_id=check_id,
        checker_version=CHECKER_VERSION,
        predicates=tuple(predicates),
        capability_id=check_id,
    )


def code_review_checker_specs() -> dict[str, CheckerSpec]:
    return {
        "snapshot_quote": _spec(
            "snapshot_quote",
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
                    scope_schema=_SCOPE_SCHEMA,
                    allowed_uses=("verification", "assertion"),
                )
            ],
        ),
        "symbol_definition": _spec(
            "symbol_definition",
            [
                PredicateSpec(
                    predicate="symbol_exists",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "symbol": {"type": "string", "minLength": 1},
                            "file": {"type": "string"},
                            "side": {"type": "string", "enum": ["old", "new"]},
                        },
                        "required": ["symbol"],
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE_SCHEMA,
                    allowed_uses=("verification", "assertion"),
                )
            ],
        ),
        "call_site_reachable": _spec(
            "call_site_reachable",
            [
                PredicateSpec(
                    predicate="call_site_exists",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "callee": {"type": "string", "minLength": 1},
                            "file": {"type": "string"},
                            "side": {"type": "string", "enum": ["old", "new"]},
                        },
                        "required": ["callee"],
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE_SCHEMA,
                    allowed_uses=("verification", "assertion"),
                ),
                PredicateSpec(
                    predicate="repeated_query_on_path",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "callee": {"type": "string"},
                            "function": {"type": "string"},
                            "file": {"type": "string"},
                            "side": {"type": "string", "enum": ["old", "new"]},
                        },
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE_SCHEMA,
                    allowed_uses=("verification", "assertion"),
                ),
            ],
        ),
        "diff_attribution": _spec(
            "diff_attribution",
            [
                PredicateSpec(
                    predicate="change_introduced",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "side": {"type": "string", "enum": ["old", "new"]},
                        },
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE_SCHEMA,
                    allowed_uses=("verification", "assertion"),
                )
            ],
        ),
        "test_report_import": _spec(
            "test_report_import",
            [
                PredicateSpec(
                    predicate="contract_case_failed",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "case_id": {"type": "string"},
                            "test_name": {"type": "string"},
                            "report_id": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE_SCHEMA,
                    allowed_uses=("verification", "assertion"),
                )
            ],
        ),
        "ci_record_import": _spec(
            "ci_record_import",
            [
                PredicateSpec(
                    predicate="ci_check_failed",
                    params_schema={
                        "type": "object",
                        "properties": {
                            "check_name": {"type": "string"},
                            "record_id": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                    scope_schema=_SCOPE_SCHEMA,
                    allowed_uses=("verification", "assertion"),
                )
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
    source_tier: str = "trusted_checker",
    issuer: str | None = None,
    excerpt: str | None = None,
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
        source_tier=source_tier,
        status=status,
        relation=relation,
        strength=strength,
        observed_at="",
        reason=reason,
        issuer=issuer or (query.check_id if source_tier == "trusted_checker" else None),
        excerpt=excerpt,
    )


def _params(query: CheckSpec) -> Mapping[str, Any]:
    return query.params if isinstance(query.params, Mapping) else {}


def _file_objects(snapshot: Snapshot, *, file: str | None, side: str | None) -> list[ObjectRef]:
    objects: list[ObjectRef] = []
    for obj in snapshot.objects:
        if obj.kind != "file":
            continue
        ext = obj.extension if isinstance(obj.extension, Mapping) else {}
        if file is not None and ext.get("path") != file and obj.locator != file:
            continue
        if side is not None and ext.get("side") != side:
            continue
        objects.append(obj)
    return objects


def _canonical_object_ref(snapshot: Snapshot, ref: ObjectRef) -> ObjectRef | None:
    """Resolve a (possibly partial) assertion-key ref to its snapshot object."""
    candidates = [
        obj
        for obj in snapshot.objects
        if obj.object_id == ref.object_id
    ]
    if not candidates:
        return None
    exact = [
        obj
        for obj in candidates
        if (ref.revision is None or obj.revision == ref.revision)
        and (ref.kind is None or obj.kind == ref.kind)
    ]
    if exact:
        return exact[0]
    by_revision = [
        obj
        for obj in candidates
        if ref.revision is None or obj.revision == ref.revision
    ]
    if len(by_revision) == 1:
        return by_revision[0]
    return None


def _object_path_and_span(snapshot: Snapshot, ref: ObjectRef) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Extract canonical path/span/side from snapshot metadata, ignoring partial refs.

    Partial refs (only object_id/kind/revision) are admitted by assertion
    admission; checkers must therefore read locator/span/side from the
    resolved snapshot object rather than trusting missing/malicious payload
    fields or falling back to caller-supplied params.
    """
    canonical = _canonical_object_ref(snapshot, ref)
    source = canonical if canonical is not None else ref

    def _path_from(obj: ObjectRef) -> str | None:
        if isinstance(obj.locator, str) and obj.locator:
            return obj.locator
        if isinstance(obj.locator, Mapping) and isinstance(obj.locator.get("path"), str):
            return obj.locator["path"]
        ext = obj.extension if isinstance(obj.extension, Mapping) else {}
        for key in ("path", "file"):
            value = ext.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    path = _path_from(source)
    if path is None and source is not ref:
        path = _path_from(ref)
    if path is None and ref.object_id.startswith("file:"):
        parts = ref.object_id.split(":")
        if len(parts) >= 2 and parts[1]:
            path = parts[1]
    span = source.span if isinstance(source.span, Mapping) else None
    if span is None and isinstance(ref.span, Mapping):
        span = ref.span
    side = None
    if isinstance(span, Mapping) and isinstance(span.get("side"), str):
        side = span["side"]
    if side is None:
        ext = source.extension if isinstance(source.extension, Mapping) else {}
        if isinstance(ext.get("side"), str):
            side = ext["side"]
    if side is None and source is not ref:
        ext = ref.extension if isinstance(ref.extension, Mapping) else {}
        if isinstance(ext.get("side"), str):
            side = ext["side"]
    return path, span, side


def _target_file_binding(
    snapshot: Snapshot,
    query: CheckSpec,
    params: Mapping[str, Any],
) -> tuple[str | None, str | None, str | None]:
    """Resolve the target file/side from the assertion key; params may only echo it."""
    key = query.assertion_key
    path = None
    side = None
    span = None
    if key.object_refs:
        ref = key.object_refs[0]
        obj = _canonical_object_ref(snapshot, ref)
        path, span, side = _object_path_and_span(snapshot, obj or ref)
    if side is None:
        ext = snapshot.extension if isinstance(snapshot.extension, Mapping) else {}
        base_sha = ext.get("base_sha")
        head_sha = ext.get("head_sha") or snapshot.revision
        if key.object_refs:
            rev = key.object_refs[0].revision
            if rev is not None and rev == head_sha:
                side = "new"
            elif rev is not None and rev == base_sha:
                side = "old"
    param_file = params.get("file") if isinstance(params.get("file"), str) else None
    param_side = params.get("side") if isinstance(params.get("side"), str) else None
    if key.object_refs:
        if param_file and (path is None or param_file != path):
            return None, None, "assertion_binding_mismatch"
        if param_side and (side is None or param_side != side):
            return None, None, "assertion_binding_mismatch"
        return path, side, None
    return (path or param_file), (side or param_side), None


def _file_parse_state(
    snapshot: Snapshot,
    file: str | None,
    side: str | None,
) -> tuple[str, list[ObjectRef]]:
    objs = _file_objects(snapshot, file=file, side=side)
    if not objs:
        return "file_content_missing", []
    for obj in objs:
        ext = obj.extension if isinstance(obj.extension, Mapping) else {}
        content = ext.get("content")
        if not isinstance(content, str):
            return "file_content_missing", objs
        path = ext.get("path") or obj.locator or file or ""
        if not str(path).endswith(".py"):
            return "not_python_file", objs
        try:
            ast.parse(content)
        except SyntaxError:
            return "unparseable_python_file", objs
    return "ok", objs


class _CodeReviewCheckers:
    def __init__(self) -> None:
        self.reader = CodeSpanReader()
        self.search_scope = CodeSnapshotSearchScope()

    def check(self, capability_id: str, query: CheckSpec, snapshot: Snapshot) -> Observation:
        try:
            if capability_id == "snapshot_quote":
                return run_generic_check(
                    "exact_excerpt", query, snapshot, text_reader=self.reader
                )
            if capability_id == "symbol_definition":
                return self._symbol_definition(query, snapshot)
            if capability_id == "call_site_reachable":
                if query.assertion_key.predicate == "call_site_exists":
                    return self._call_site_exists(query, snapshot)
                if query.assertion_key.predicate == "repeated_query_on_path":
                    return self._repeated_query(query, snapshot)
                return _obs(
                    query, snapshot, status="denied", relation="context",
                    strength="none", result={"error": "predicate_not_handled"},
                    reason="predicate_not_handled",
                )
            if capability_id == "diff_attribution":
                return self._diff_attribution(query, snapshot)
            if capability_id == "test_report_import":
                return self._test_report_import(query, snapshot)
            if capability_id == "ci_record_import":
                return self._ci_record_import(query, snapshot)
        except Exception as exc:  # noqa: BLE001 - checker failures are always denied
            return _obs(
                query,
                snapshot,
                status="error",
                relation="context",
                strength="none",
                result={"error": "checker_exception", "detail": str(exc)},
                reason="checker_exception",
            )
        return _obs(
            query,
            snapshot,
            status="denied",
            relation="context",
            strength="none",
            result={"error": "unknown_capability"},
            reason="unknown_capability",
        )

    # -- symbol_definition --------------------------------------------------
    def _symbol_definition(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        symbol = params.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "missing_symbol_param"}, reason="missing_symbol_param")
        file, side, bind_err = _target_file_binding(snapshot, query, params)
        if bind_err is not None:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": bind_err}, reason=bind_err)
        state, _objs = _file_parse_state(snapshot, file, side)
        if state != "ok":
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        result={"symbol_exists": False, "reason": state},
                        reason=state)
        matches = []
        for obj in snapshot.objects:
            if obj.kind != "symbol":
                continue
            ext = obj.extension if isinstance(obj.extension, Mapping) else {}
            if ext.get("name") != symbol and ext.get("signature") != symbol:
                continue
            if file is not None and ext.get("file") != file:
                continue
            if side is not None and ext.get("side") != side:
                continue
            matches.append(obj)
        return _obs(
            query,
            snapshot,
            status="ok",
            relation="supports" if matches else "refutes",
            strength="direct",
            result={
                "symbol_exists": bool(matches),
                "symbol": symbol,
                "file": file,
                "side": side,
                "objects": sorted(obj.object_id for obj in matches),
            },
            reason="snapshot Python AST symbol scan (complete in selected file scope)",
        )

    # -- call_site_reachable ------------------------------------------------
    def _call_site_exists(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        callee = params.get("callee")
        if not isinstance(callee, str) or not callee:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "missing_callee_param"}, reason="missing_callee_param")
        file, side, bind_err = _target_file_binding(snapshot, query, params)
        if bind_err is not None:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": bind_err}, reason=bind_err)
        state, _objs = _file_parse_state(snapshot, file, side)
        if state != "ok":
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        result={"call_site_exists": False, "reason": state},
                        reason=state)
        matches = []
        for obj in snapshot.objects:
            if obj.kind != "call":
                continue
            ext = obj.extension if isinstance(obj.extension, Mapping) else {}
            if str(ext.get("callee")) != callee and not str(ext.get("callee")).endswith("." + callee):
                continue
            if file is not None and ext.get("file") != file:
                continue
            if side is not None and ext.get("side") != side:
                continue
            matches.append(obj)
        return _obs(
            query,
            snapshot,
            status="ok",
            relation="supports" if matches else "refutes",
            strength="direct",
            result={
                "call_site_exists": bool(matches),
                "callee": callee,
                "file": file,
                "side": side,
                "objects": sorted(obj.object_id for obj in matches),
            },
            reason="static call site existence only (not reachability for a specific input)",
        )

    def _repeated_query(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        callee_filter = params.get("callee") if isinstance(params.get("callee"), str) else None
        function_filter = params.get("function") if isinstance(params.get("function"), str) else None
        file_bind, side_bind, bind_err = _target_file_binding(snapshot, query, params)
        if bind_err is not None:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": bind_err}, reason=bind_err)
        file_filter = file_bind
        side_filter = side_bind or "new"
        files = _file_objects(snapshot, file=file_filter, side=side_filter)
        if not files and side_bind is None:
            files = _file_objects(snapshot, file=file_filter, side=None)
        if not files:
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        result={"repeated_query_on_path": False, "reason": "file_content_missing"},
                        reason="file_content_missing")
        findings: list[dict[str, Any]] = []
        parsed_any = False
        unparsed: list[str] = []
        for obj in files:
            ext = obj.extension if isinstance(obj.extension, Mapping) else {}
            content = ext.get("content")
            path = ext.get("path") or obj.locator or file_filter or ""
            if not isinstance(content, str):
                unparsed.append(str(path))
                continue
            if not str(path).endswith(".py"):
                unparsed.append(str(path))
                continue
            try:
                tree = ast.parse(content)
            except SyntaxError:
                unparsed.append(str(path))
                continue
            parsed_any = True
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if function_filter is not None and node.name != function_filter:
                    continue
                counts: dict[str, list[int]] = {}
                for child in ast.walk(node):
                    if not isinstance(child, ast.Call):
                        continue
                    try:
                        callee = ast.unparse(child.func)
                    except Exception:
                        callee = getattr(child.func, "id", None) or getattr(child.func, "attr", "call")
                    if callee_filter and callee != callee_filter and not callee.endswith("." + callee_filter):
                        continue
                    counts.setdefault(callee, []).append(getattr(child, "lineno", 1))
                for callee, lines in sorted(counts.items()):
                    if len(lines) >= 2:
                        findings.append(
                            {
                                "file": ext.get("path") or obj.locator,
                                "side": ext.get("side") or "new",
                                "function": node.name,
                                "callee": callee,
                                "lines": lines,
                            }
                        )
        if findings:
            result = {
                "repeated_query_on_path": True,
                "findings": findings,
                "unparsed_files": sorted(set(unparsed)),
                "basis": "static repeated call sites within one function; strength is indirect",
            }
            return _obs(
                query, snapshot, status="ok", relation="supports", strength="indirect",
                result=result, reason="static repeated-call path basis only; runtime effect unverified",
            )
        if unparsed or not parsed_any:
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        result={"repeated_query_on_path": False, "unparsed_files": sorted(set(unparsed)),
                                "reason": "scope_not_fully_parseable_python"},
                        reason="scope_not_fully_parseable_python")
        result = {
            "repeated_query_on_path": False,
            "findings": [],
            "unparsed_files": [],
            "basis": "static repeated call sites within one function; complete parsed scope",
        }
        return _obs(
            query, snapshot, status="ok", relation="refutes", strength="direct",
            result=result, reason="no repeated call sites found in fully parsed functions",
        )

    # -- diff_attribution ---------------------------------------------------
    def _diff_attribution(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        extension = snapshot.extension if isinstance(snapshot.extension, Mapping) else {}
        changed_lines = extension.get("changed_lines")
        diff_paths = set(extension.get("diff_paths") or [])
        deleted_paths = set(extension.get("deleted_paths") or [])
        base_sha = extension.get("base_sha")
        head_sha = extension.get("head_sha")
        if not isinstance(changed_lines, Mapping):
            return _obs(query, snapshot, status="ok", relation="inconclusive", strength="none",
                        result={"introduced": "unknown", "reason": "diff_context_missing"},
                        reason="diff_context_missing")
        ref = query.assertion_key.object_refs[0] if query.assertion_key.object_refs else None
        if ref is None:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "missing_object_ref"}, reason="missing_object_ref")
        canonical = _canonical_object_ref(snapshot, ref)
        target_ref = canonical or ref
        path, span, side = _object_path_and_span(snapshot, target_ref)
        if side is None and target_ref.revision == base_sha:
            side = "old"
        if side is None and target_ref.revision == head_sha:
            side = "new"
        param_path = params.get("path") if isinstance(params.get("path"), str) else None
        param_side = params.get("side") if isinstance(params.get("side"), str) else None
        if param_path is not None and (path is None or param_path != path):
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "assertion_binding_mismatch"}, reason="assertion_binding_mismatch")
        if param_side is not None and (side is None or param_side != side):
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "assertion_binding_mismatch"}, reason="assertion_binding_mismatch")
        if path is None:
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        result={"introduced": "unknown", "reason": "path_unknown"},
                        reason="path_unknown")
        if side == "old":
            return _obs(query, snapshot, status="ok", relation="inconclusive", strength="none",
                        result={"introduced": "unknown", "reason": "old_side_line_mapping_unavailable"},
                        reason="old_side_line_mapping_unavailable")
        files = extension.get("files")
        if path in deleted_paths:
            return _obs(query, snapshot, status="ok", relation="inconclusive", strength="none",
                        result={"introduced": "unknown", "path": path, "reason": "file_deleted_in_diff"},
                        reason="file_deleted_in_diff")
        if isinstance(files, list) and files and path not in files and path not in diff_paths:
            return _obs(query, snapshot, status="ok", relation="inconclusive", strength="none",
                        result={"introduced": "unknown", "reason": "file_not_in_diff"},
                        reason="file_not_in_diff")
        raw_lines = changed_lines.get(path)
        if raw_lines is None:
            if path in diff_paths:
                return _obs(query, snapshot, status="ok", relation="inconclusive", strength="none",
                            result={"introduced": "unknown", "path": path, "reason": "changed_lines_missing"},
                            reason="changed_lines_missing")
            return _obs(query, snapshot, status="ok", relation="inconclusive", strength="none",
                        result={"introduced": "unknown", "path": path, "reason": "file_not_in_diff"},
                        reason="file_not_in_diff")
        if not isinstance(raw_lines, list):
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        result={"introduced": "unknown", "path": path, "reason": "changed_lines_invalid"},
                        reason="changed_lines_invalid")
        changed = sorted({int(item) for item in raw_lines if isinstance(item, int)})
        if not changed:
            return _obs(query, snapshot, status="ok", relation="inconclusive", strength="none",
                        result={"introduced": "unknown", "path": path, "reason": "changed_lines_empty"},
                        reason="changed_lines_empty")
        if span and isinstance(span.get("start"), int) and isinstance(span.get("end"), int):
            start, end = int(span["start"]), int(span["end"])
            touched = [line for line in changed if start <= line <= end]
        else:
            touched = changed
        introduced = bool(touched)
        result = {
            "introduced": "yes" if introduced else "no",
            "path": path,
            "span": span,
            "changed_lines_hit": touched,
            "changed_lines": changed,
        }
        return _obs(
            query,
            snapshot,
            status="ok",
            relation="supports" if introduced else "refutes",
            strength="direct",
            result=result,
            reason=(
                "changed-line intersection with snapshot diff attribution"
                if touched
                else "span has no intersection with changed lines (direct scope check)"
            ),
        )

    # -- imported evidence --------------------------------------------------
    def _test_report_import(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        extension = snapshot.extension if isinstance(snapshot.extension, Mapping) else {}
        reports = extension.get("test_reports", [])
        head_sha = extension.get("head_sha") or snapshot.revision
        report_id = params.get("report_id") if isinstance(params.get("report_id"), str) else None
        case_id = params.get("case_id") if isinstance(params.get("case_id"), str) else None
        test_name = params.get("test_name") if isinstance(params.get("test_name"), str) else None
        if not report_id or not (case_id or test_name):
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        source_tier="verified_material", issuer="test_report_import",
                        result={"contract_case_failed": False, "reason": "missing_target_case_params"},
                        reason="report_id and case_id/test_name are required for binding")
        if not isinstance(reports, list) or not reports:
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        source_tier="verified_material", issuer="test_report_import",
                        result={"contract_case_failed": False, "reason": "no_test_report"},
                        reason="no_test_report")
        if not query.assertion_key.object_refs:
            return _obs(
                query, snapshot, status="denied", relation="context", strength="none",
                source_tier="verified_material", issuer="test_report_import",
                result={"contract_case_failed": False, "reason": "target_location_unbound"},
                reason="test report import requires a file/span assertion target",
            )
        target_ref = query.assertion_key.object_refs[0]
        canonical_target = _canonical_object_ref(snapshot, target_ref) or target_ref
        target_path, target_span, target_side = _object_path_and_span(snapshot, target_ref)
        target_revision = canonical_target.revision or target_ref.revision
        base_sha = extension.get("base_sha")
        if target_side is None:
            if target_revision is not None and target_revision == base_sha:
                target_side = "old"
            elif target_revision is not None and target_revision == head_sha:
                target_side = "new"
        non_head_target = (
            target_side == "old"
            or (target_side is not None and target_side != "new")
            or (
                target_revision is not None
                and bool(head_sha)
                and target_revision != head_sha
            )
            or (target_side is None and not target_revision)
        )
        if non_head_target:
            return _obs(
                query,
                snapshot,
                status="stale",
                relation="context",
                strength="none",
                source_tier="verified_material",
                issuer="test_report_import",
                result={
                    "contract_case_failed": False,
                    "reason": "target_side_or_revision_mismatch",
                    "target_side": target_side,
                    "target_revision": target_revision,
                },
                reason="head-bound test report cannot verify an old/non-head target",
            )
        param_path = params.get("path") if isinstance(params.get("path"), str) else None
        param_file = params.get("file") if isinstance(params.get("file"), str) else None
        for supplied in (param_path, param_file):
            if supplied is not None and (target_path is None or supplied != target_path):
                return _obs(
                    query, snapshot, status="denied", relation="context", strength="none",
                    source_tier="verified_material", issuer="test_report_import",
                    result={"contract_case_failed": False, "reason": "assertion_binding_mismatch"},
                    reason="test report target path must match the assertion key object",
                )
        if target_path is None:
            return _obs(
                query, snapshot, status="denied", relation="context", strength="none",
                source_tier="verified_material", issuer="test_report_import",
                result={"contract_case_failed": False, "reason": "target_location_unbound"},
                reason="test report import requires a file/span assertion target",
            )
        stale_reports: list[dict[str, Any]] = []
        unbound_reports: list[dict[str, Any]] = []
        matched_failed: list[dict[str, Any]] = []
        matched_passed: list[dict[str, Any]] = []
        matched_other: list[dict[str, Any]] = []
        for report in reports:
            if not isinstance(report, Mapping):
                continue
            if report.get("id") != report_id:
                continue
            report_head = report.get("head_sha")
            report_input_hash = report.get("input_hash")
            if not isinstance(report_head, str) or not report_head:
                unbound_reports.append({"id": report.get("id"), "reason": "missing_head_sha"})
                continue
            if not isinstance(report_input_hash, str) or not report_input_hash:
                unbound_reports.append({"id": report.get("id"), "reason": "missing_input_hash"})
                continue
            if report_head != head_sha or report_input_hash != snapshot.input_hash:
                stale_reports.append(dict(report))
                continue
            cases = report.get("cases", [])
            if not isinstance(cases, list):
                continue
            for case in cases:
                if not isinstance(case, Mapping):
                    continue
                if case_id is not None and case.get("id") != case_id and case.get("case_id") != case_id:
                    continue
                if test_name is not None and case.get("name") != test_name and case.get("test_name") != test_name:
                    continue
                # A case must bind to the assertion target path/span when the
                # target is a file/hunk; a case with no location cannot verify it.
                case_file = case.get("file")
                if target_path:
                    if not isinstance(case_file, str) or case_file != target_path:
                        continue
                    case_line = case.get("line")
                    if (
                        target_span
                        and isinstance(target_span.get("start"), int)
                        and isinstance(target_span.get("end"), int)
                    ):
                        if not isinstance(case_line, int) or not (
                            target_span["start"] <= case_line <= target_span["end"]
                        ):
                            continue
                case_line = case.get("line")
                entry = {
                    "report_id": report.get("id"),
                    "case_id": case.get("id", case.get("case_id")),
                    "name": case.get("name", case.get("test_name")),
                    "status": case.get("status"),
                    "file": case_file,
                    "line": case_line,
                }
                status_text = str(case.get("status", "")).lower()
                if status_text in ("failed", "failure", "error", "broken"):
                    matched_failed.append(entry)
                elif status_text in ("passed", "pass", "success", "ok"):
                    matched_passed.append(entry)
                else:
                    matched_other.append(entry)
        if matched_failed:
            return _obs(
                query, snapshot, status="ok", relation="supports", strength="direct",
                source_tier="verified_material", issuer="test_report_import",
                result={
                    "contract_case_failed": True,
                    "cases": matched_failed,
                    "head_sha": head_sha,
                    "input_hash": snapshot.input_hash,
                },
                reason="verified imported test report bound to the same head/input hash and target",
            )
        if matched_passed:
            return _obs(
                query, snapshot, status="ok", relation="refutes", strength="direct",
                source_tier="verified_material", issuer="test_report_import",
                result={
                    "contract_case_failed": False,
                    "cases": matched_passed,
                    "head_sha": head_sha,
                    "input_hash": snapshot.input_hash,
                },
                reason="matching contract case passed in verified imported report",
            )
        if stale_reports:
            return _obs(
                query, snapshot, status="stale", relation="context", strength="none",
                source_tier="verified_material", issuer="test_report_import",
                result={
                    "contract_case_failed": False,
                    "reason": "head_or_input_hash_mismatch",
                    "stale_reports": len(stale_reports),
                },
                reason="imported report does not match frozen head/input hash",
            )
        if unbound_reports:
            return _obs(
                query, snapshot, status="missing", relation="context", strength="none",
                source_tier="verified_material", issuer="test_report_import",
                result={
                    "contract_case_failed": False,
                    "reason": unbound_reports[0]["reason"],
                    "unbound_reports": len(unbound_reports),
                },
                reason="imported report lacks head_sha/input_hash binding",
            )
        return _obs(
            query, snapshot, status="missing", relation="context", strength="none",
            source_tier="verified_material", issuer="test_report_import",
            result={"contract_case_failed": False, "reason": "case_not_found",
                    "other_statuses": matched_other},
            reason="requested test case not found in verified reports",
        )

    def _ci_record_import(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        extension = snapshot.extension if isinstance(snapshot.extension, Mapping) else {}
        records = extension.get("ci_records", [])
        head_sha = extension.get("head_sha") or snapshot.revision
        record_id = params.get("record_id") if isinstance(params.get("record_id"), str) else None
        check_name = params.get("check_name") if isinstance(params.get("check_name"), str) else None
        if not record_id or not check_name:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        source_tier="verified_material", issuer="ci_record_import",
                        result={"ci_check_failed": False, "reason": "missing_target_check_params"},
                        reason="record_id and check_name are required for binding")
        if not isinstance(records, list) or not records:
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        source_tier="verified_material", issuer="ci_record_import",
                        result={"ci_check_failed": False, "reason": "no_ci_record"},
                        reason="no_ci_record")
        stale = 0
        unbound = 0
        failed: list[dict[str, Any]] = []
        passed: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            if record.get("id") != record_id:
                continue
            report_head = record.get("head_sha")
            report_input_hash = record.get("input_hash")
            if not isinstance(report_head, str) or not report_head:
                unbound += 1
                continue
            if not isinstance(report_input_hash, str) or not report_input_hash:
                unbound += 1
                continue
            if report_head != head_sha or report_input_hash != snapshot.input_hash:
                stale += 1
                continue
            checks = record.get("checks", [])
            if not isinstance(checks, list):
                continue
            for check in checks:
                if not isinstance(check, Mapping):
                    continue
                name = check.get("name", check.get("check_name"))
                if name != check_name:
                    continue
                entry = {"record_id": record.get("id"), "name": name, "status": check.get("status")}
                status_text = str(check.get("status", "")).lower()
                if status_text in ("failed", "failure", "error", "cancelled", "timed_out"):
                    failed.append(entry)
                elif status_text in ("passed", "pass", "success", "ok"):
                    passed.append(entry)
        if failed:
            return _obs(
                query, snapshot, status="ok", relation="supports", strength="direct",
                source_tier="verified_material", issuer="ci_record_import",
                result={"ci_check_failed": True, "checks": failed, "head_sha": head_sha,
                        "input_hash": snapshot.input_hash},
                reason="verified imported CI record bound to the frozen head/input and check",
            )
        if passed:
            return _obs(
                query, snapshot, status="ok", relation="refutes", strength="direct",
                source_tier="verified_material", issuer="ci_record_import",
                result={"ci_check_failed": False, "checks": passed, "head_sha": head_sha,
                        "input_hash": snapshot.input_hash},
                reason="matching CI check passed in verified imported record",
            )
        if stale:
            return _obs(
                query, snapshot, status="stale", relation="context", strength="none",
                source_tier="verified_material", issuer="ci_record_import",
                result={"ci_check_failed": False, "reason": "stale", "stale_records": stale},
                reason="imported CI record does not match frozen head/input hash",
            )
        if unbound:
            return _obs(
                query, snapshot, status="missing", relation="context", strength="none",
                source_tier="verified_material", issuer="ci_record_import",
                result={"ci_check_failed": False, "reason": "unbound_ci_record", "unbound_records": unbound},
                reason="imported CI record lacks head_sha/input_hash binding",
            )
        return _obs(
            query, snapshot, status="missing", relation="context", strength="none",
            source_tier="verified_material", issuer="ci_record_import",
            result={"ci_check_failed": False, "reason": "check_not_found"},
            reason="requested CI check not found",
        )

_CODE_CHECKERS = _CodeReviewCheckers()


def make_code_review_adapter(capability_id: str):
    def _check(query: CheckSpec, snapshot: Snapshot) -> Observation:
        return _CODE_CHECKERS.check(capability_id, query, snapshot)

    return _check


def register_code_review_checkers(components) -> None:
    for capability_id, spec in code_review_checker_specs().items():
        components.register_checker(
            capability_id, spec, make_code_review_adapter(capability_id)
        )


__all__ = [
    "code_review_checker_specs",
    "make_code_review_adapter",
    "register_code_review_checkers",
]
