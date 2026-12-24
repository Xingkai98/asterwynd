"""Code-review input adapter (offline bundle + read-only local git objects).

Phase 1 is zero-execution: the adapter reads a frozen offline bundle or uses
read-only git plumbing (``rev-parse`` / ``diff`` / ``show``) without checkout,
fetch, apply or any write to the repository.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Mapping

from agent.deliberation.models import Criterion, ObjectRef
from agent.deliberation_profiles.common import (
    InputAdapterError,
    build_snapshot,
    load_json_file,
    parse_criteria,
    redact_value,
)

ALLOWED_EVIDENCE_SCOPES = (
    "snapshot_only",
    "snapshot_plus_existing_ci",
    "snapshot_plus_zero_exec_checks",
)
MAX_GIT_FILES = 200
MAX_FILE_BYTES = 512 * 1024
MAX_REPORT_BYTES = 4 * 1024 * 1024


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _lines(content: str) -> list[str]:
    return content.splitlines()


def _span_content(content: str, span: Any) -> str:
    lines = _lines(content)
    if isinstance(span, Mapping):
        start = span.get("start")
        end = span.get("end")
        if isinstance(start, int) and isinstance(end, int):
            if start < 1 or end < start:
                return ""
            return "\n".join(lines[start - 1:end])
    return content


def _changed_ranges(line_numbers: list[int]) -> list[tuple[int, int]]:
    if not line_numbers:
        return []
    values = sorted({int(item) for item in line_numbers if int(item) >= 1})
    ranges: list[tuple[int, int]] = []
    start = prev = values[0]
    for value in values[1:]:
        if value == prev + 1:
            prev = value
            continue
        ranges.append((start, prev))
        start = prev = value
    ranges.append((start, prev))
    return ranges


def _parse_unified_diff(diff: str) -> dict[str, dict[str, Any]]:
    """Extract per-file added(new-side)/removed(old-side) line numbers.

    Hunk bodies are consumed by their declared old/new line counts so added or
    removed content lines that look like ``---``/``+++`` headers are treated as
    content, never mistaken for a new file header.
    """
    files: dict[str, dict[str, Any]] = {}
    current: str | None = None
    pending_old: str | None = None
    old_line = 0
    new_line = 0
    in_hunk = False
    old_remaining = 0
    new_remaining = 0
    for line in diff.splitlines():
        if in_hunk:
            if line.startswith("+"):
                files[current]["added"].append(new_line)
                new_line += 1
                new_remaining = max(0, new_remaining - 1)
            elif line.startswith("-"):
                files[current]["removed_old"].append(old_line)
                old_line += 1
                old_remaining = max(0, old_remaining - 1)
            elif line.startswith(" "):
                old_line += 1
                new_line += 1
                old_remaining = max(0, old_remaining - 1)
                new_remaining = max(0, new_remaining - 1)
            elif line.startswith("\\"):
                pass
            else:
                # Malformed/truncated hunk: fall through to header parsing.
                in_hunk = False
            if in_hunk:
                if old_remaining <= 0 and new_remaining <= 0:
                    in_hunk = False
                continue
        if line.startswith("--- a/"):
            pending_old = line[len("--- a/"):].strip()
            continue
        if line.startswith("+++ b/"):
            current = line[len("+++ b/"):].strip()
            files.setdefault(
                current,
                {"hunks": [], "added": [], "removed": [], "removed_old": [], "deleted": False},
            )
            continue
        if line.startswith("+++ /dev/null"):
            current = pending_old or ""
            if current:
                files.setdefault(
                    current,
                    {"hunks": [], "added": [], "removed": [], "removed_old": [], "deleted": True},
                )
                files[current]["deleted"] = True
            continue
        match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if match and current:
            old_line = int(match.group(1))
            new_line = int(match.group(3))
            old_remaining = int(match.group(2)) if match.group(2) is not None else 1
            new_remaining = int(match.group(4)) if match.group(4) is not None else 1
            in_hunk = True
            continue
        if line.startswith("diff --git "):
            current = None
            pending_old = None
            continue
    for path, info in files.items():
        info["changed_lines"] = sorted(set(info["added"]))
    return files


def _python_objects(
    *,
    path: str,
    content: str,
    side: str,
    revision: str,
) -> list[ObjectRef]:
    objects: list[ObjectRef] = []
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return objects
    lines = _lines(content)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = getattr(node, "lineno", 1)
            end = getattr(node, "end_lineno", start) or start
            name = node.name
            kind_word = "class" if isinstance(node, ast.ClassDef) else "function"
            signature = name
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = [arg.arg for arg in node.args.args]
                signature = f"{name}({', '.join(args)})"
            objects.append(
                ObjectRef(
                    object_id=f"symbol:{path}:{side}:{name}:{start}",
                    kind="symbol",
                    revision=revision,
                    locator=path,
                    span={"start": start, "end": end, "side": side},
                    digest=_digest("\n".join(lines[start - 1:end])),
                    extension={
                        "name": name,
                        "kind": kind_word,
                        "signature": signature,
                        "file": path,
                        "side": side,
                        "start": start,
                        "end": end,
                    },
                )
            )
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            try:
                callee = ast.unparse(node.func)
            except Exception:
                callee = getattr(node.func, "id", None) or getattr(node.func, "attr", "call")
            line = getattr(node, "lineno", 1)
            col = getattr(node, "col_offset", 0)
            objects.append(
                ObjectRef(
                    object_id=f"call:{path}:{side}:{line}:{col}:{callee}",
                    kind="call",
                    revision=revision,
                    locator=path,
                    span={"start": line, "end": line, "side": side},
                    digest=_digest(ast.unparse(node) if hasattr(ast, "unparse") else callee),
                    extension={
                        "callee": callee,
                        "file": path,
                        "side": side,
                        "line": line,
                        "col": col,
                    },
                )
            )
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            module = node.module if isinstance(node, ast.ImportFrom) else None
            if isinstance(node, ast.Import):
                module = ",".join(alias.name for alias in node.names)
            line = getattr(node, "lineno", 1)
            objects.append(
                ObjectRef(
                    object_id=f"import:{path}:{side}:{line}:{module}",
                    kind="import",
                    revision=revision,
                    locator=path,
                    span={"start": line, "end": getattr(node, "end_lineno", line) or line, "side": side},
                    digest=_digest(ast.unparse(node) if hasattr(ast, "unparse") else str(module)),
                    extension={
                        "module": module,
                        "file": path,
                        "side": side,
                        "line": line,
                    },
                )
            )
    return objects


def _parse_python_imports_only(content: str) -> list[str]:
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def _build_snapshot_from_bundle(
    bundle: Mapping[str, Any],
    *,
    source_kind: str,
    created_at: str | None = None,
) -> "Snapshot":  # noqa: F821
    from agent.deliberation.models import Snapshot

    if not isinstance(bundle, Mapping):
        raise InputAdapterError("invalid_bundle", "bundle must be a JSON object")
    allowed_keys = {
        "schema_version", "repository", "number", "subject", "id",
        "base_sha", "head_sha", "diff", "files", "changed_lines",
        "criteria", "constraints", "assumptions", "test_reports", "ci_records",
        "omitted", "evidence_scope", "questions", "redactions", "dependencies",
        "paths", "created_at",
    }
    unknown = sorted(set(bundle) - allowed_keys)
    if unknown:
        raise InputAdapterError(
            "invalid_bundle",
            f"unknown field(s): {', '.join(unknown)}",
            path="bundle",
        )
    if bundle.get("schema_version") not in (None, "pr_snapshot_bundle.v1"):
        raise InputAdapterError(
            "unsupported_bundle_version",
            f"unsupported schema_version {bundle.get('schema_version')!r}",
        )
    base_sha = str(bundle.get("base_sha") or "base")
    head_sha = str(bundle.get("head_sha") or "head")
    if not base_sha or not head_sha:
        raise InputAdapterError("invalid_bundle", "base_sha and head_sha required")
    repository = str(bundle.get("repository") or "local")
    number = bundle.get("number")
    subject_id = str(
        bundle.get("subject")
        if isinstance(bundle.get("subject"), str) and bundle.get("subject")
        else bundle.get("id")
        or (f"{repository}#{number}" if number is not None else repository)
    )

    # Redact the whole bundle first so no secret enters the frozen snapshot.
    redacted_bundle, redaction_records = redact_value(dict(bundle), "bundle")
    files_info = redacted_bundle.get("files", [])
    if not isinstance(files_info, list):
        raise InputAdapterError("invalid_bundle", "files must be a list", path="bundle.files")

    objects: list[ObjectRef] = []
    omitted: list[Any] = list(redacted_bundle.get("omitted", []) or [])
    redactions: list[Any] = list(redacted_bundle.get("redactions", []) or []) + redaction_records
    changed_lines: dict[str, list[int]] = {}
    raw_changed = redacted_bundle.get("changed_lines", {})
    if isinstance(raw_changed, Mapping):
        for path, values in raw_changed.items():
            if isinstance(values, list) and all(isinstance(v, int) and not isinstance(v, bool) for v in values):
                changed_lines[str(path)] = sorted({int(v) for v in values})
    diff_text = redacted_bundle.get("diff") if isinstance(redacted_bundle.get("diff"), str) else ""
    diff_files = _parse_unified_diff(diff_text) if diff_text else {}
    for path, info in diff_files.items():
        if path not in changed_lines:
            changed_lines[path] = info["changed_lines"]

    file_contents: dict[tuple[str, str], str] = {}
    for index, raw_file in enumerate(files_info):
        if not isinstance(raw_file, Mapping):
            raise InputAdapterError(
                "invalid_bundle", "file entry must be an object", path=f"bundle.files[{index}]"
            )
        path = raw_file.get("path")
        if not isinstance(path, str) or not path or path.startswith("/") or ".." in Path(path).parts:
            raise InputAdapterError(
                "invalid_bundle", "file path must be relative", path=f"bundle.files[{index}].path"
            )
        if raw_file.get("binary") is True:
            omitted.append({"path": path, "reason": "binary_file"})
            continue
        if raw_file.get("omitted"):
            omitted.append({"path": path, "reason": str(raw_file.get("omitted"))})
        old_content = raw_file.get("old_content")
        new_content = raw_file.get("new_content")
        if old_content is not None and not isinstance(old_content, str):
            raise InputAdapterError("invalid_bundle", "old_content must be string", path=f"bundle.files[{index}]")
        if new_content is not None and not isinstance(new_content, str):
            raise InputAdapterError("invalid_bundle", "new_content must be string", path=f"bundle.files[{index}]")
        for side, content, revision in (
            ("old", old_content, base_sha),
            ("new", new_content, head_sha),
        ):
            if content is None:
                continue
            if len(content.encode("utf-8")) > MAX_FILE_BYTES:
                omitted.append({"path": path, "side": side, "reason": "file_too_large"})
                continue
            cleaned, changed = redact_value(content, f"bundle.files[{index}].{side}_content")
            if changed:
                redactions.append({"path": f"bundle.files[{index}].{side}_content", "reason": "credential_pattern"})
            file_contents[(path, side)] = cleaned
            objects.append(
                ObjectRef(
                    object_id=f"file:{path}:{side}",
                    kind="file",
                    revision=revision,
                    locator=path,
                    digest=_digest(cleaned),
                    extension={
                        "path": path,
                        "side": side,
                        "content": cleaned,
                        "dependencies": _parse_python_imports_only(cleaned),
                    },
                )
            )
            objects.extend(
                _python_objects(path=path, content=cleaned, side=side, revision=revision)
            )
    # Hunk objects from changed lines (new side).
    for path, line_numbers in sorted(changed_lines.items()):
        new_content = file_contents.get((path, "new"))
        if new_content is None:
            omitted.append({"path": path, "reason": "changed_file_content_missing"})
            continue
        for span_index, (start, end) in enumerate(_changed_ranges(line_numbers)):
            snippet = "\n".join(_lines(new_content)[start - 1:end])
            objects.append(
                ObjectRef(
                    object_id=f"hunk:{path}:new:{start}-{end}",
                    kind="hunk",
                    revision=head_sha,
                    locator=path,
                    span={"start": start, "end": end, "side": "new"},
                    digest=_digest(snippet),
                    extension={
                        "path": path,
                        "side": "new",
                        "hunk_id": f"{path}:{span_index}",
                        "changed_lines": [line for line in line_numbers if start <= line <= end],
                        "content": snippet,
                    },
                )
            )

    criteria = parse_criteria(redacted_bundle.get("criteria"), "bundle.criteria")
    # Register criteria as versioned objects too so criterion-based assertions
    # can reference them through the normal object-subset gate.
    for index, criterion in enumerate(criteria):
        revision = criterion.revision or "criterion-r1"
        objects.append(
            ObjectRef(
                object_id=f"criterion:{criterion.id}",
                kind="criterion",
                revision=revision,
                locator=criterion.id,
                digest=_digest(criterion.text),
                extension={
                    "criterion_id": criterion.id,
                    "text": criterion.text,
                    "priority": criterion.priority,
                    "check_id": criterion.check_id,
                },
            )
        )

    test_reports = redacted_bundle.get("test_reports", [])
    ci_records = redacted_bundle.get("ci_records", [])
    if not isinstance(test_reports, list):
        raise InputAdapterError("invalid_bundle", "test_reports must be a list")
    if not isinstance(ci_records, list):
        raise InputAdapterError("invalid_bundle", "ci_records must be a list")
    for record in [*test_reports, *ci_records]:
        if isinstance(record, Mapping):
            sha = record.get("head_sha")
            if isinstance(sha, str) and sha and sha != head_sha:
                omitted.append(
                    {
                        "kind": "evidence_record",
                        "record_id": record.get("id"),
                        "reason": "head_sha_mismatch",
                        "record_head": sha,
                        "head": head_sha,
                    }
                )
    evidence_scope = redacted_bundle.get("evidence_scope")
    if evidence_scope is None:
        evidence_scope = (
            "snapshot_plus_existing_ci"
            if test_reports or ci_records
            else "snapshot_plus_zero_exec_checks"
        )
    if not isinstance(evidence_scope, str) or evidence_scope not in ALLOWED_EVIDENCE_SCOPES:
        raise InputAdapterError(
            "unsupported_evidence_scope",
            f"evidence_scope must be one of {ALLOWED_EVIDENCE_SCOPES}",
        )
    paths = bundle.get("paths")
    scope: list[Any] = [
        "snapshot",
        "base",
        "head",
        base_sha,
        head_sha,
    ]
    if isinstance(paths, list):
        for item in paths:
            if isinstance(item, str) and item not in scope:
                scope.append(item)
    for path in sorted({obj.locator for obj in objects if isinstance(obj.locator, str)}):
        if path not in scope:
            scope.append(path)
    questions = tuple(redacted_bundle.get("questions", []) or [])
    constraints = tuple(redacted_bundle.get("constraints", []) or [])
    assumptions = tuple(redacted_bundle.get("assumptions", []) or [])
    extension = {
        "source_kind": source_kind,
        "repository": repository,
        "number": number,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "diff": diff_text,
        "changed_lines": changed_lines,
        "diff_paths": sorted(diff_files),
        "removed_lines": {
            path: list(info.get("removed_old", []))
            for path, info in diff_files.items()
        },
        "deleted_paths": sorted(
            path for path, info in diff_files.items() if info.get("deleted")
        ),
        "test_reports": test_reports,
        "ci_records": ci_records,
        "dependencies": redacted_bundle.get("dependencies", []),
        "files": sorted(
            {
                str(item.get("path"))
                for item in files_info
                if isinstance(item, Mapping) and isinstance(item.get("path"), str)
            }
        ),
    }
    snapshot = build_snapshot(
        subject_id=subject_id,
        revision=head_sha,
        scope=scope,
        objects=objects,
        criteria=criteria,
        constraints=constraints,
        assumptions=assumptions,
        redactions=redactions,
        omitted=omitted,
        evidence_scope=evidence_scope,
        questions=questions,
        extension=extension,
        created_at=created_at or redacted_bundle.get("created_at"),
    )
    return snapshot


def _run_git(workspace: Path, args: list[str], *, max_output: int = 8 * 1024 * 1024) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), *args],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except FileNotFoundError as exc:
        raise InputAdapterError("git_unavailable", "git executable not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise InputAdapterError("git_timeout", "git command timed out") from exc
    if proc.returncode != 0:
        raise InputAdapterError(
            "git_command_failed",
            proc.stderr.decode("utf-8", errors="replace").strip()[:500],
        )
    if len(proc.stdout) > max_output:
        raise InputAdapterError("input_too_large", "git output exceeds limit")
    return proc.stdout.decode("utf-8", errors="replace")


_REF_RE = re.compile(r"^[A-Za-z0-9._/~^@{}-]+$")


def _validate_ref(ref: Any, label: str) -> str:
    if not isinstance(ref, str) or not ref or ref.startswith("-") or not _REF_RE.fullmatch(ref):
        raise InputAdapterError("invalid_ref", f"invalid git ref for {label}: {ref!r}")
    return ref


def _freeze_git_range(config: Mapping[str, Any], workspace: Path, *, created_at: str | None = None):
    base_ref = _validate_ref(config.get("base"), "base")
    head_ref = _validate_ref(config.get("head"), "head")
    paths = config.get("paths", [])
    if not isinstance(paths, list):
        raise InputAdapterError("invalid_input", "paths must be a list")
    clean_paths: list[str] = []
    for item in paths:
        if not isinstance(item, str) or not item or item.startswith("/") or ".." in Path(item).parts:
            raise InputAdapterError("invalid_input", f"invalid paths entry: {item!r}")
        clean_paths.append(item)
    base_sha = _run_git(workspace, ["rev-parse", "--verify", f"{base_ref}^{{commit}}"]).strip()
    head_sha = _run_git(workspace, ["rev-parse", "--verify", f"{head_ref}^{{commit}}"]).strip()
    if not re.fullmatch(r"[0-9a-f]{7,64}", base_sha) or not re.fullmatch(r"[0-9a-f]{7,64}", head_sha):
        raise InputAdapterError("invalid_ref", "git rev-parse returned non-sha output")
    diff_args = ["diff", "--no-ext-diff", "--unified=3", base_sha, head_sha]
    if clean_paths:
        diff_args.extend(["--", *clean_paths])
    diff_text = _run_git(workspace, diff_args)
    name_args = ["diff", "--no-ext-diff", "--name-only", base_sha, head_sha]
    if clean_paths:
        name_args.extend(["--", *clean_paths])
    names = [line.strip() for line in _run_git(workspace, name_args).splitlines() if line.strip()]
    omitted: list[Any] = []
    files: list[dict[str, Any]] = []
    for path in names[:MAX_GIT_FILES]:
        if path.startswith("/") or ".." in Path(path).parts:
            continue
        old_content = None
        new_content = None
        try:
            old_content = _run_git(workspace, ["show", f"{base_sha}:{path}"])
        except InputAdapterError:
            old_content = None
        try:
            new_content = _run_git(workspace, ["show", f"{head_sha}:{path}"])
        except InputAdapterError:
            new_content = None
        if "\x00" in (old_content or "") or "\x00" in (new_content or ""):
            omitted.append({"path": path, "reason": "binary_file"})
            continue
        files.append(
            {
                "path": path,
                "old_content": old_content,
                "new_content": new_content,
            }
        )
    if len(names) > MAX_GIT_FILES:
        omitted.extend(
            {"path": path, "reason": "file_limit_exceeded"} for path in names[MAX_GIT_FILES:]
        )
    bundle = {
        "schema_version": "pr_snapshot_bundle.v1",
        "repository": workspace.name,
        "subject": f"{workspace.name}:{base_sha[:8]}..{head_sha[:8]}",
        "base_sha": base_sha,
        "head_sha": head_sha,
        "diff": diff_text,
        "files": files,
        "paths": clean_paths,
        "omitted": omitted,
    }
    return _build_snapshot_from_bundle(bundle, source_kind="git_range", created_at=created_at)


class CodeReviewInputAdapter:
    """Trusted input adapter for the ``code_review`` profile."""

    adapter_id = "pr_snapshot_v1"

    def freeze(self, request: Any, scope: Any) -> "Snapshot":  # noqa: F821
        input_cfg = (
            request.get("input", request)
            if isinstance(request, Mapping)
            else getattr(request, "input", {})
        )
        if not isinstance(input_cfg, Mapping):
            raise InputAdapterError("invalid_input", "input must be an object")
        kind = input_cfg.get("kind")
        created_at = input_cfg.get("created_at") if isinstance(input_cfg.get("created_at"), str) else None
        if kind in ("pr_snapshot", "bundle", None):
            bundle_path = getattr(request, "bundle_path", None)
            if bundle_path is None:
                raw_bundle = input_cfg.get("bundle")
                if isinstance(raw_bundle, Mapping):
                    bundle = raw_bundle
                elif isinstance(raw_bundle, str):
                    workspace = getattr(scope, "workspace", None)
                    base = Path(workspace) if workspace is not None else Path.cwd()
                    candidate = (base / raw_bundle).resolve()
                    bundle = load_json_file(candidate)
                else:
                    raise InputAdapterError("missing_input_bundle", "bundle is required")
            else:
                bundle = load_json_file(Path(bundle_path))
            return _build_snapshot_from_bundle(
                bundle, source_kind="offline_bundle", created_at=created_at
            )
        if kind in ("git_range", "range"):
            workspace = getattr(scope, "workspace", None)
            if workspace is None:
                raise InputAdapterError("workspace_unavailable", "git_range requires a workspace")
            return _freeze_git_range(input_cfg, Path(workspace), created_at=created_at)
        raise InputAdapterError("unsupported_input_kind", f"unknown input kind {kind!r}")


class CodeSpanReader:
    """``code_span_reader_v1``: render snapshot objects as canonical line text."""

    reader_id = "code_span_reader_v1"

    def render_text(self, snapshot, ref: ObjectRef) -> str:
        if isinstance(ref.extension, Mapping) and isinstance(ref.extension.get("content"), str):
            return str(ref.extension["content"])
        if isinstance(ref.extension, Mapping) and isinstance(ref.extension.get("lines"), list):
            return "\n".join(str(item) for item in ref.extension["lines"])
        candidate: ObjectRef | None = None
        for obj in snapshot.objects:
            if obj.object_id != ref.object_id:
                continue
            if ref.revision is not None and obj.revision != ref.revision:
                continue
            if ref.kind is not None and obj.kind != ref.kind:
                continue
            candidate = obj
            break
        if candidate is None:
            for obj in snapshot.objects:
                if obj.object_id == ref.object_id and (
                    ref.revision is None or obj.revision == ref.revision
                ):
                    candidate = obj
                    break
        view_obj = candidate or ref
        ext = view_obj.extension if isinstance(view_obj.extension, Mapping) else {}
        if isinstance(ext.get("content"), str):
            return str(ext["content"])
        if isinstance(ext.get("lines"), list):
            return "\n".join(str(item) for item in ext["lines"])
        path = None
        if isinstance(view_obj.locator, str):
            path = view_obj.locator
        elif isinstance(view_obj.locator, Mapping):
            path = view_obj.locator.get("path")
        if path is None:
            for key in ("path", "file"):
                if isinstance(ext.get(key), str):
                    path = ext[key]
                    break
        span = view_obj.span if isinstance(view_obj.span, Mapping) else None
        if span is None and isinstance(ref.span, Mapping):
            span = ref.span
        side = None
        if isinstance(span, Mapping) and isinstance(span.get("side"), str):
            side = span["side"]
        if side is None and isinstance(ext.get("side"), str):
            side = ext["side"]
        if path is None:
            return ""
        file_obj: ObjectRef | None = None
        for obj in snapshot.objects:
            if obj.kind != "file":
                continue
            obj_ext = obj.extension if isinstance(obj.extension, Mapping) else {}
            obj_path = obj_ext.get("path") if isinstance(obj_ext.get("path"), str) else (
                obj.locator if isinstance(obj.locator, str) else None
            )
            if obj_path != path:
                continue
            if view_obj.revision is not None and obj.revision != view_obj.revision:
                continue
            obj_side = obj_ext.get("side")
            if side is not None and isinstance(obj_side, str) and obj_side != side:
                continue
            file_obj = obj
            break
        if file_obj is None:
            return ""
        file_ext = file_obj.extension if isinstance(file_obj.extension, Mapping) else {}
        content = file_ext.get("content")
        if not isinstance(content, str):
            return ""
        if span is not None:
            return _span_content(content, span)
        return content


class CodeSnapshotSearchScope:
    """``code_snapshot_search_v1``: declare complete search scope coverage."""

    scope_id = "code_snapshot_search_v1"

    def check(self, snapshot, scope: Any) -> dict[str, Any]:
        blocking = [
            item
            for item in snapshot.omitted
            if isinstance(item, Mapping)
            and item.get("reason") in ("binary_file", "file_too_large", "file_limit_exceeded", "changed_file_content_missing")
        ]
        covered_files = sorted(
            {
                str(obj.locator)
                for obj in snapshot.objects
                if obj.kind == "file" and isinstance(obj.locator, str)
            }
        )
        return {
            "complete": len(blocking) == 0,
            "blocking_omissions": blocking,
            "covered_files": covered_files,
            "scope": scope,
        }


__all__ = [
    "ALLOWED_EVIDENCE_SCOPES",
    "CodeReviewInputAdapter",
    "CodeSpanReader",
    "CodeSnapshotSearchScope",
    "InputAdapterError",
    "_build_snapshot_from_bundle",
]
