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


def _object_path_and_span(snapshot: Snapshot, ref: ObjectRef) -> tuple[str | None, dict[str, Any] | None, str | None]:
    path: str | None = None
    if isinstance(ref.locator, str):
        path = ref.locator
    elif isinstance(ref.locator, Mapping) and isinstance(ref.locator.get("path"), str):
        path = ref.locator["path"]
    ext = ref.extension if isinstance(ref.extension, Mapping) else {}
    if path is None and isinstance(ext.get("path"), str):
        path = ext["path"]
    if path is None:
        for obj in snapshot.objects:
            if obj.object_id == ref.object_id and obj.kind != "file":
                if isinstance(obj.locator, str):
                    path = obj.locator
                break
    span = ref.span if isinstance(ref.span, Mapping) else None
    side = None
    if span and isinstance(span.get("side"), str):
        side = span["side"]
    elif isinstance(ext.get("side"), str):
        side = ext["side"]
    return path, span, side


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
        file = params.get("file") if isinstance(params.get("file"), str) else None
        side = params.get("side") if isinstance(params.get("side"), str) else None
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
        if not matches:
            # If no file text was available at all, absence cannot be confirmed.
            if not _file_objects(snapshot, file=file, side=side):
                return _obs(query, snapshot, status="missing", relation="context", strength="none",
                            result={"symbol_exists": False, "reason": "file_content_missing"},
                            reason="file_content_missing")
        return _obs(
            query,
            snapshot,
            status="ok",
            relation="supports" if matches else "refutes",
            strength="direct",
            result={
                "symbol_exists": bool(matches),
                "symbol": symbol,
                "objects": sorted(obj.object_id for obj in matches),
            },
            reason="snapshot Python AST symbol scan",
        )

    # -- call_site_reachable ------------------------------------------------
    def _call_site_exists(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        callee = params.get("callee")
        if not isinstance(callee, str) or not callee:
            return _obs(query, snapshot, status="denied", relation="context", strength="none",
                        result={"error": "missing_callee_param"}, reason="missing_callee_param")
        file = params.get("file") if isinstance(params.get("file"), str) else None
        side = params.get("side") if isinstance(params.get("side"), str) else None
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
        if not matches and not _file_objects(snapshot, file=file, side=side):
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        result={"call_site_exists": False, "reason": "file_content_missing"},
                        reason="file_content_missing")
        return _obs(
            query,
            snapshot,
            status="ok",
            relation="supports" if matches else "refutes",
            strength="direct",
            result={
                "call_site_exists": bool(matches),
                "callee": callee,
                "objects": sorted(obj.object_id for obj in matches),
            },
            reason="static call site existence only (not reachability for a specific input)",
        )

    def _repeated_query(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        callee_filter = params.get("callee") if isinstance(params.get("callee"), str) else None
        function_filter = params.get("function") if isinstance(params.get("function"), str) else None
        file_filter = params.get("file") if isinstance(params.get("file"), str) else None
        side_filter = params.get("side") if isinstance(params.get("side"), str) else "new"
        files = _file_objects(snapshot, file=file_filter, side=side_filter)
        if not files:
            files = _file_objects(snapshot, file=file_filter, side=None)
        if not files:
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        result={"repeated_query_on_path": False, "reason": "file_content_missing"},
                        reason="file_content_missing")
        findings: list[dict[str, Any]] = []
        parsed_any = False
        for obj in files:
            ext = obj.extension if isinstance(obj.extension, Mapping) else {}
            content = ext.get("content")
            if not isinstance(content, str):
                continue
            try:
                tree = ast.parse(content)
            except SyntaxError:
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
        if not parsed_any:
            return _obs(query, snapshot, status="error", relation="context", strength="none",
                        result={"repeated_query_on_path": False, "reason": "no_parseable_python_file"},
                        reason="no_parseable_python_file")
        result = {
            "repeated_query_on_path": bool(findings),
            "findings": findings,
            "basis": "static repeated call sites within one function; strength is indirect",
        }
        if findings:
            return _obs(
                query, snapshot, status="ok", relation="supports", strength="indirect",
                result=result, reason="static repeated-call path basis only; runtime effect unverified",
            )
        return _obs(
            query, snapshot, status="ok", relation="refutes", strength="direct",
            result=result, reason="no repeated call sites found in parsed functions",
        )

    # -- diff_attribution ---------------------------------------------------
    def _diff_attribution(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        extension = snapshot.extension if isinstance(snapshot.extension, Mapping) else {}
        changed_lines = extension.get("changed_lines")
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
        path, span, side = _object_path_and_span(snapshot, ref)
        if isinstance(params.get("path"), str):
            path = params["path"]
        if isinstance(params.get("side"), str):
            side = params["side"]
        if side is None and ref.revision == base_sha:
            side = "old"
        if side is None and ref.revision == head_sha:
            side = "new"
        if path is None:
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        result={"introduced": "unknown", "reason": "path_unknown"},
                        reason="path_unknown")
        if side == "old":
            return _obs(query, snapshot, status="ok", relation="inconclusive", strength="none",
                        result={"introduced": "unknown", "reason": "old_side_line_mapping_missing"},
                        reason="old_side_line_mapping_missing")
        files = extension.get("files")
        if isinstance(files, list) and path not in files:
            return _obs(query, snapshot, status="ok", relation="inconclusive", strength="none",
                        result={"introduced": "unknown", "reason": "file_not_in_diff"},
                        reason="file_not_in_diff")
        lines = changed_lines.get(path)
        if lines is None:
            result = {"introduced": "no", "path": path, "changed_lines": []}
            return _obs(query, snapshot, status="ok", relation="refutes", strength="direct",
                        result=result, reason="no changed lines for path")
        changed = sorted({int(item) for item in lines if isinstance(item, int)})
        if not changed:
            return _obs(query, snapshot, status="ok", relation="refutes", strength="direct",
                        result={"introduced": "no", "path": path}, reason="no changed lines for path")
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
            reason="changed-line intersection with snapshot diff attribution",
        )

    # -- imported evidence --------------------------------------------------
    def _test_report_import(self, query: CheckSpec, snapshot: Snapshot) -> Observation:
        params = _params(query)
        extension = snapshot.extension if isinstance(snapshot.extension, Mapping) else {}
        reports = extension.get("test_reports", [])
        head_sha = extension.get("head_sha") or snapshot.revision
        if not isinstance(reports, list) or not reports:
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        source_tier="verified_material", issuer="test_report_import",
                        result={"contract_case_failed": False, "reason": "no_test_report"},
                        reason="no_test_report")
        report_id = params.get("report_id") if isinstance(params.get("report_id"), str) else None
        case_id = params.get("case_id") if isinstance(params.get("case_id"), str) else None
        test_name = params.get("test_name") if isinstance(params.get("test_name"), str) else None
        stale_reports: list[dict[str, Any]] = []
        matched_failed: list[dict[str, Any]] = []
        matched_passed: list[dict[str, Any]] = []
        matched_other: list[dict[str, Any]] = []
        for report in reports:
            if not isinstance(report, Mapping):
                continue
            if report_id is not None and report.get("id") != report_id:
                continue
            report_head = report.get("head_sha")
            report_input_hash = report.get("input_hash")
            stale = False
            if report_head is not None and head_sha is not None and report_head != head_sha:
                stale = True
            if report_input_hash is not None and report_input_hash != snapshot.input_hash:
                stale = True
            if stale:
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
                entry = {
                    "report_id": report.get("id"),
                    "case_id": case.get("id", case.get("case_id")),
                    "name": case.get("name", case.get("test_name")),
                    "status": case.get("status"),
                    "file": case.get("file"),
                    "line": case.get("line"),
                }
                status = str(case.get("status", "")).lower()
                if status in ("failed", "failure", "error", "broken"):
                    matched_failed.append(entry)
                elif status in ("passed", "pass", "success", "ok"):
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
                },
                reason="verified imported test report bound to the same head/input hash",
            )
        if matched_passed:
            return _obs(
                query, snapshot, status="ok", relation="refutes", strength="direct",
                source_tier="verified_material", issuer="test_report_import",
                result={
                    "contract_case_failed": False,
                    "cases": matched_passed,
                    "head_sha": head_sha,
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
        if not isinstance(records, list) or not records:
            return _obs(query, snapshot, status="missing", relation="context", strength="none",
                        source_tier="verified_material", issuer="ci_record_import",
                        result={"ci_check_failed": False, "reason": "no_ci_record"},
                        reason="no_ci_record")
        record_id = params.get("record_id") if isinstance(params.get("record_id"), str) else None
        check_name = params.get("check_name") if isinstance(params.get("check_name"), str) else None
        stale = 0
        failed: list[dict[str, Any]] = []
        passed: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            if record_id is not None and record.get("id") != record_id:
                continue
            if (
                record.get("head_sha") is not None
                and head_sha is not None
                and record.get("head_sha") != head_sha
            ) or (
                record.get("input_hash") is not None
                and record.get("input_hash") != snapshot.input_hash
            ):
                stale += 1
                continue
            checks = record.get("checks", [])
            if not isinstance(checks, list):
                continue
            for check in checks:
                if not isinstance(check, Mapping):
                    continue
                name = check.get("name", check.get("check_name"))
                if check_name is not None and name != check_name:
                    continue
                entry = {"record_id": record.get("id"), "name": name, "status": check.get("status")}
                status = str(check.get("status", "")).lower()
                if status in ("failed", "failure", "error", "cancelled", "timed_out"):
                    failed.append(entry)
                elif status in ("passed", "pass", "success", "ok"):
                    passed.append(entry)
        if failed:
            return _obs(
                query, snapshot, status="ok", relation="supports", strength="direct",
                source_tier="verified_material", issuer="ci_record_import",
                result={"ci_check_failed": True, "checks": failed, "head_sha": head_sha},
                reason="verified imported CI record bound to the frozen head",
            )
        if passed:
            return _obs(
                query, snapshot, status="ok", relation="refutes", strength="direct",
                source_tier="verified_material", issuer="ci_record_import",
                result={"ci_check_failed": False, "checks": passed, "head_sha": head_sha},
                reason="matching CI check passed in verified imported record",
            )
        if stale:
            return _obs(
                query, snapshot, status="stale", relation="context", strength="none",
                source_tier="verified_material", issuer="ci_record_import",
                result={"ci_check_failed": False, "reason": "stale", "stale_records": stale},
                reason="imported CI record does not match frozen head/input hash",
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
