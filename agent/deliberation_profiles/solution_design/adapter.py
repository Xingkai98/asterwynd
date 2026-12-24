"""Solution-design input adapter: requirements bundle -> frozen Snapshot."""
from __future__ import annotations

import hashlib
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

ALLOWED_EVIDENCE_SCOPES = ("requirements_only", "requirements_plus_snapshot_checks")


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _text_of(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        for key in ("text", "statement", "description", "title"):
            value = item.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _interface_signature(raw: Mapping[str, Any]) -> str:
    signature = raw.get("signature")
    if isinstance(signature, str) and signature:
        return signature
    parts = {
        key: raw.get(key)
        for key in ("input", "output", "errors")
        if key in raw
    }
    if parts:
        import json

        return json.dumps(parts, ensure_ascii=False, sort_keys=True)
    return str(raw.get("name") or "")


class SolutionDesignInputAdapter:
    adapter_id = "requirements_bundle_v1"

    def freeze(self, request: Any, scope: Any):
        input_cfg = (
            request.get("input", request)
            if isinstance(request, Mapping)
            else getattr(request, "input", {})
        )
        if not isinstance(input_cfg, Mapping):
            raise InputAdapterError("invalid_input", "input must be an object")
        kind = input_cfg.get("kind")
        if kind not in ("requirements_bundle", "bundle", None):
            raise InputAdapterError("unsupported_input_kind", f"unknown input kind {kind!r}")
        bundle_path = getattr(request, "bundle_path", None)
        if bundle_path is None:
            raw_bundle = input_cfg.get("bundle")
            if isinstance(raw_bundle, Mapping):
                bundle = raw_bundle
            elif isinstance(raw_bundle, str):
                workspace = getattr(scope, "workspace", None)
                base = Path(workspace) if workspace is not None else Path.cwd()
                bundle = load_json_file((base / raw_bundle).resolve())
            else:
                raise InputAdapterError("missing_input_bundle", "bundle is required")
        else:
            bundle = load_json_file(Path(bundle_path))
        return self._build(bundle, created_at=input_cfg.get("created_at") if isinstance(input_cfg.get("created_at"), str) else None)

    def _build(self, bundle: Any, *, created_at: str | None = None):
        if not isinstance(bundle, Mapping):
            raise InputAdapterError("invalid_bundle", "requirements bundle must be an object")
        allowed = {
            "schema_version", "id", "subject", "title", "issue", "description",
            "revision", "requirements", "constraints", "acceptance", "criteria",
            "interfaces", "dependencies", "assumptions", "omitted",
            "questions", "evidence_scope", "context", "created_at", "redactions",
        }
        unknown = sorted(set(bundle) - allowed)
        if unknown:
            raise InputAdapterError(
                "invalid_bundle", f"unknown field(s): {', '.join(unknown)}"
            )
        if bundle.get("schema_version") not in (None, "requirements_bundle.v1"):
            raise InputAdapterError(
                "unsupported_bundle_version",
                f"unsupported schema_version {bundle.get('schema_version')!r}",
            )
        redacted, redaction_records = redact_value(dict(bundle), "bundle")
        subject_id = str(
            redacted.get("subject")
            or redacted.get("title")
            or redacted.get("id")
            or "requirements"
        )
        description = _text_of(redacted.get("description") or redacted.get("issue") or "")
        requirements_raw = redacted.get("requirements", [])
        if not isinstance(requirements_raw, list):
            raise InputAdapterError("invalid_bundle", "requirements must be a list")

        objects: list[ObjectRef] = []
        for index, raw in enumerate(requirements_raw):
            text = _text_of(raw)
            if not text:
                raise InputAdapterError(
                    "invalid_bundle", "requirement entry needs text", path=f"requirements[{index}]"
                )
            item_id = raw.get("id") if isinstance(raw, Mapping) and isinstance(raw.get("id"), str) else f"R{index + 1}"
            objects.append(
                ObjectRef(
                    object_id=f"requirement:{item_id}",
                    kind="requirement",
                    revision=(raw.get("revision") if isinstance(raw, Mapping) and isinstance(raw.get("revision"), str) else "r1"),
                    locator=item_id,
                    digest=_digest(text),
                    extension={"text": text, "id": item_id, "priority": raw.get("priority") if isinstance(raw, Mapping) else None},
                )
            )

        criteria: list[Criterion] = parse_criteria(redacted.get("criteria"), "criteria")
        # Combine explicit criteria with acceptance/constraints when provided.
        existing_ids = {item.id for item in criteria}
        for key_name in ("acceptance", "constraints"):
            raw_list = redacted.get(key_name, [])
            if not isinstance(raw_list, list):
                raise InputAdapterError("invalid_bundle", f"{key_name} must be a list")
            for index, raw in enumerate(raw_list):
                if not isinstance(raw, Mapping):
                    if key_name == "constraints" and isinstance(raw, str):
                        raw = {"text": raw, "priority": "hard"}
                    else:
                        continue
                text = _text_of(raw)
                if not text:
                    continue
                ident = raw.get("id")
                if not isinstance(ident, str) or not ident:
                    base = len(criteria) + len(existing_ids) + 1
                    candidate = f"C{base}"
                    while candidate in existing_ids:
                        base += 1
                        candidate = f"C{base}"
                    ident = candidate
                elif ident in existing_ids:
                    raise InputAdapterError(
                        "duplicate_criterion_id",
                        f"duplicate criterion id {ident!r}",
                        path=f"{key_name}[{index}]",
                    )
                existing_ids.add(ident)
                priority = raw.get("priority", "hard" if key_name == "constraints" else "soft")
                if priority not in ("hard", "soft"):
                    priority = "soft"
                revision = raw.get("revision") if isinstance(raw.get("revision"), str) else "criterion-r1"
                criteria.append(
                    Criterion(
                        id=ident,
                        text=text,
                        priority=priority,
                        check_id=raw.get("check_id") if isinstance(raw.get("check_id"), str) else None,
                        revision=revision,
                        extension=raw.get("extension") if isinstance(raw.get("extension"), Mapping) else None,
                    )
                )
        for criterion in criteria:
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

        interfaces_raw = redacted.get("interfaces", [])
        if not isinstance(interfaces_raw, list):
            raise InputAdapterError("invalid_bundle", "interfaces must be a list")
        interfaces: list[dict[str, Any]] = []
        for index, raw in enumerate(interfaces_raw):
            if isinstance(raw, str):
                raw = {"name": raw}
            if not isinstance(raw, Mapping):
                raise InputAdapterError("invalid_bundle", "interface must be an object")
            name = raw.get("name")
            if not isinstance(name, str) or not name:
                raise InputAdapterError(
                    "invalid_bundle", "interface needs name", path=f"interfaces[{index}]"
                )
            revision = str(raw.get("revision") or "r1")
            record = {
                "name": name,
                "signature": _interface_signature(raw),
                "input": raw.get("input"),
                "output": raw.get("output"),
                "errors": raw.get("errors"),
                "revision": revision,
            }
            interfaces.append(record)
            objects.append(
                ObjectRef(
                    object_id=f"interface:{name}",
                    kind="interface",
                    revision=revision,
                    locator=name,
                    digest=_digest(record["signature"]),
                    extension=record,
                )
            )
        dependencies_raw = redacted.get("dependencies", [])
        if not isinstance(dependencies_raw, list):
            raise InputAdapterError("invalid_bundle", "dependencies must be a list")
        for index, raw in enumerate(dependencies_raw):
            if isinstance(raw, str):
                raw = {"name": raw}
            if not isinstance(raw, Mapping):
                raise InputAdapterError("invalid_bundle", "dependency must be an object")
            name = raw.get("name")
            if not isinstance(name, str) or not name:
                raise InputAdapterError(
                    "invalid_bundle", "dependency needs name", path=f"dependencies[{index}]"
                )
            revision = str(raw.get("version") or raw.get("revision") or "r1")
            record = {
                "name": name,
                "version": raw.get("version"),
                "revision": revision,
                "present": bool(raw.get("present", True)),
            }
            objects.append(
                ObjectRef(
                    object_id=f"dependency:{name}",
                    kind="dependency",
                    revision=revision,
                    locator=name,
                    digest=_digest(str(record)),
                    extension=record,
                )
            )

        omitted = list(redacted.get("omitted", []) or [])
        redactions = list(redacted.get("redactions", []) or []) + redaction_records
        evidence_scope = redacted.get("evidence_scope")
        if evidence_scope is None:
            evidence_scope = (
                "requirements_plus_snapshot_checks"
                if interfaces or dependencies_raw
                else "requirements_only"
            )
        if evidence_scope not in ALLOWED_EVIDENCE_SCOPES:
            raise InputAdapterError(
                "unsupported_evidence_scope",
                f"evidence_scope must be one of {ALLOWED_EVIDENCE_SCOPES}",
            )
        scope: list[Any] = ["snapshot", "requirements", "design"]
        scope.extend(criterion.id for criterion in criteria)
        scope.extend(record["name"] for record in interfaces)
        scope.extend(
            obj.locator for obj in objects if obj.kind == "dependency" and isinstance(obj.locator, str)
        )
        extension = {
            "source_kind": "requirements_bundle",
            "subject": subject_id,
            "description": description,
            "issue": redacted.get("issue"),
            "context": redacted.get("context"),
            "requirements": requirements_raw,
            "constraints": redacted.get("constraints", []),
            "acceptance": redacted.get("acceptance", []),
            "interfaces": interfaces,
            "dependencies": dependencies_raw,
            "interfaces_inventory": "provided" if "interfaces" in redacted else "missing",
            "dependencies_inventory": "provided" if "dependencies" in redacted else "missing",
            "criteria": [criterion.to_dict() for criterion in criteria],
        }
        return build_snapshot(
            subject_id=subject_id,
            revision=redacted.get("revision") if isinstance(redacted.get("revision"), str) else None,
            scope=scope,
            objects=objects,
            criteria=criteria,
            constraints=redacted.get("constraints", []) if isinstance(redacted.get("constraints"), list) else (),
            assumptions=redacted.get("assumptions", []) if isinstance(redacted.get("assumptions"), list) else (),
            redactions=redactions,
            omitted=omitted,
            evidence_scope=evidence_scope,
            questions=redacted.get("questions", []) or (),
            extension=extension,
            created_at=created_at or redacted.get("created_at"),
        )


class RequirementReader:
    reader_id = "requirement_reader_v1"

    @staticmethod
    def _render_extension(extension: Mapping[str, Any]) -> str:
        for key in ("text", "content", "description", "title"):
            value = extension.get(key)
            if isinstance(value, str):
                return value
        # Interfaces/dependencies carry structured metadata rather than text;
        # render deterministically so restricted read tools are not empty.
        if "signature" in extension or "input" in extension or "output" in extension or "errors" in extension:
            lines = []
            for key in ("name", "signature", "input", "output", "errors", "revision"):
                if key not in extension:
                    continue
                value = extension.get(key)
                if value is None:
                    continue
                if isinstance(value, str):
                    lines.append(f"{key}: {value}")
                else:
                    import json

                    lines.append(f"{key}: " + json.dumps(value, ensure_ascii=False, sort_keys=True))
            return "\n".join(lines)
        if "name" in extension or "version" in extension or "present" in extension:
            lines = []
            for key in ("name", "version", "revision", "present"):
                if key in extension and extension.get(key) is not None:
                    lines.append(f"{key}: {extension.get(key)}")
            return "\n".join(lines)
        return ""

    def render_text(self, snapshot, ref: ObjectRef) -> str:
        for obj in snapshot.objects:
            if obj.object_id != ref.object_id:
                continue
            if ref.revision is not None and obj.revision != ref.revision:
                continue
            if isinstance(obj.extension, Mapping):
                rendered = self._render_extension(obj.extension)
                if rendered:
                    return rendered
            criterion_id = obj.locator
            for criterion in snapshot.criteria:
                if criterion.id == criterion_id:
                    return criterion.text
        if isinstance(ref.extension, Mapping):
            rendered = self._render_extension(ref.extension)
            if rendered:
                return rendered
        return ""


class RequirementSearchScope:
    scope_id = "requirement_search_scope_v1"

    def check(self, snapshot, scope: Any) -> dict[str, Any]:
        blocking = [
            item
            for item in snapshot.omitted
            if isinstance(item, Mapping) and item.get("blocking", True)
        ]
        return {
            "complete": len(blocking) == 0,
            "blocking_omissions": blocking,
            "scope": scope,
            "criteria": [item.id for item in snapshot.criteria],
        }


__all__ = [
    "ALLOWED_EVIDENCE_SCOPES",
    "RequirementReader",
    "RequirementSearchScope",
    "SolutionDesignInputAdapter",
]
