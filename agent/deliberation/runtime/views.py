"""Shared read-side projections for CLI, Agent tools and Web API.

All three product entries consume these bounded, redacted views.  Protected
original artifacts (participant raw output, transcripts, full traces) are never
served through this module; only ``delib.report`` / ``delib.decisions`` /
``delib.cost`` / ``delib.trace`` and redacted evidence excerpts are projected.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Mapping

from agent.deliberation.canonical import canonical_json
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.handles import DeliberationHandle, ReportHandle
from agent.redaction import redact_text, redact_value
from agent.state_store import StateStoreFactory

DEFAULT_VIEW_LIMIT = 4000
MAX_VIEW_LIMIT = 20000
MAX_EXCERPT_CHARS = 2000
MAX_TEXT_FIELD_CHARS = 4000
_PROTECTED_RE = re.compile(r"protected://[^\s\"'`<>]+")
_UNSAFE_REF_KEYS = {
    "raw_ref",
    "raw_refs",
    "raw_ref_uris",
    "excerpt_ref",
    "result_ref",
    "transcript_ref",
    "trace_ref",
    "protected_ref",
    "transcript_protected_ref",
    "trace_protected_ref",
    "raw_pointer",
    "source_ref",
    "messages",
    "transcript",
    "raw_output",
    "raw_text",
    "full_trace",
}


def _now(now: datetime | float | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(float(now), tz=timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _pid_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _scrub_ref_value(value: Any) -> Any:
    """Redact only true protected refs; preserve non-protected fixture refs."""
    if isinstance(value, str):
        if "protected://" in value:
            return _PROTECTED_RE.sub("[protected-ref]", value)
        return value
    if isinstance(value, Mapping):
        return {key: _scrub_ref_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_ref_value(item) for item in value]
    return value


def _strip_protected_refs(value: Any) -> Any:
    if isinstance(value, str):
        if "protected://" in value:
            return _PROTECTED_RE.sub("[protected-ref]", value)
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if name in _UNSAFE_REF_KEYS:
                if name in ("messages", "transcript", "raw_output", "raw_text", "full_trace"):
                    out[name] = "[protected-ref]" if item else None
                else:
                    out[name] = _scrub_ref_value(item) if item else item
                continue
            out[name] = _strip_protected_refs(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_strip_protected_refs(item) for item in value]
    return value


def _bounded_text(text: Any, limit: int = MAX_TEXT_FIELD_CHARS) -> str:
    if not isinstance(text, str):
        text = str(text)
    cleaned, _ = redact_text(text)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def sanitize_external(value: Any, *, deep_redact: bool = True) -> Any:
    """Convert internal report/decision data into a safe external projection."""
    cleaned = _strip_protected_refs(value)
    if deep_redact:
        cleaned, _ = redact_value(cleaned)
    return cleaned


def sanitize_external_with_redactions(value: Any) -> tuple[Any, list[dict[str, Any]]]:
    cleaned = sanitize_external(value, deep_redact=False)
    cleaned, redactions = redact_value(cleaned)
    # Redactions on already-protected-ref placeholders are not interesting.
    return cleaned, redactions


def _three_denominators(report: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(report, Mapping):
        return {
            "expected_participants": None,
            "valid_originals": 0,
            "checks_covered": "0/0",
        }
    coverage = report.get("coverage") or {}
    checks = coverage.get("required_checks") or {}
    return {
        "expected_participants": coverage.get("expected_participants"),
        "valid_originals": coverage.get("valid_originals", 0),
        "checks_covered": checks.get("checks_covered", "0/0"),
    }


def _accounting_summary(accounting: Any) -> dict[str, Any]:
    if not isinstance(accounting, Mapping):
        return {
            "accounting_incomplete": True,
            "usage_unknown": True,
            "estimated": True,
            "aggregation_llm_calls": None,
            "phase_workflow_aggregation_count": None,
            "workflow_id_null_count": None,
            "reason": "accounting_unavailable",
        }
    keys = (
        "aggregation_llm_calls",
        "phase_workflow_aggregation_count",
        "workflow_id_null_count",
        "accounting_incomplete",
        "usage_unknown",
        "estimated",
        "cost_known",
        "entries_count",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cost_usd",
        "root_missing",
        "route_label_collision",
        "index_missing",
    )
    return {key: accounting.get(key) for key in keys if key in accounting}


def _report_counts(report: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(report, Mapping):
        return {}
    coverage = report.get("coverage") or {}
    required = coverage.get("required_checks") or {}
    return {
        "expected_participants": coverage.get("expected_participants"),
        "valid_originals": coverage.get("valid_originals", 0),
        "checks_covered": required.get("checks_covered", "0/0"),
        "checks_satisfied": required.get("satisfied", 0),
        "checks_total": required.get("required_total", 0),
        "checks_failed": required.get("failed", 0),
        "conclusions": len(report.get("conclusions") or []),
        "conflicts": len(report.get("conflicts") or []),
        "groups": len(report.get("groups") or []),
        "pending": len(report.get("pending") or []),
        "questions": len(report.get("questions") or []),
        "dissent": len(report.get("dissent") or []),
        "unassigned": len(report.get("unassigned") or []),
        "unmentioned_by_analyst": len(report.get("unmentioned_by_analyst") or []),
        "missing_count": len(report.get("missing") or []),
    }


def _read_ledger_entries(store: StateStoreFactory, workflow_id: str) -> list[dict[str, Any]]:
    path = store.ledger_path()
    if not path.is_file():
        return []
    try:
        if path.stat().st_size > 32 * 1024 * 1024:
            return []
        entries: list[dict[str, Any]] = []
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and item.get("workflow_id") == workflow_id:
                    entries.append(item)
        return entries
    except OSError:
        return []


def _lease_live(
    lease: Mapping[str, Any] | None,
    *,
    now: datetime,
    process_alive: Any = None,
) -> tuple[bool, str]:
    if not isinstance(lease, Mapping):
        return False, "missing_lease"
    lease_status = str(lease.get("status") or "").strip().lower()
    if lease_status in (
        "released", "cancelled", "terminal", "failed", "complete", "completed",
        "published", "orphaned", "partial", "insufficient",
    ):
        return False, f"lease_{lease_status}"
    pid = lease.get("owner_pid")
    alive = _pid_alive(pid)
    if callable(process_alive):
        try:
            alive = bool(process_alive(pid))
        except Exception:  # noqa: BLE001
            alive = False
    if not alive:
        return False, "owner_process_exited"
    expires = _parse_ts(lease.get("lease_expires_at"))
    if expires is None:
        return False, "lease_expiry_missing"
    if now > expires:
        return False, "lease_expired"
    return True, "active"


def _effective_participants_from_plan(
    plan: Mapping[str, Any] | None,
    input_doc: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    source = plan if isinstance(plan, Mapping) else {}
    roster = source.get("roster")
    if not isinstance(roster, list) and isinstance(input_doc, Mapping):
        roster = input_doc.get("expected_participants")
    out: list[dict[str, Any]] = []
    if isinstance(roster, list):
        for item in roster:
            if isinstance(item, Mapping):
                out.append(
                    {
                        "participant_id": item.get("id") or item.get("participant_id"),
                        "role": item.get("role"),
                        "model_key": item.get("model_key"),
                        "provider": item.get("provider"),
                        "model": item.get("model"),
                        "family": item.get("family"),
                        "stage": item.get("stage"),
                        "limits": item.get("limits"),
                    }
                )
    analyst = source.get("analyst")
    if isinstance(analyst, Mapping):
        out.append(
            {
                "participant_id": analyst.get("id") or analyst.get("participant_id"),
                "role": analyst.get("role"),
                "model_key": analyst.get("model_key"),
                "provider": analyst.get("provider"),
                "model": analyst.get("model"),
                "family": analyst.get("family"),
                "stage": analyst.get("stage") or "analyst",
                "limits": analyst.get("limits"),
            }
        )
    return out


def read_deliberation_state(
    store: StateStoreFactory,
    workflow_id: str,
    *,
    now: datetime | float | None = None,
    process_alive: Any = None,
) -> dict[str, Any]:
    """Read persisted state and classify running / terminal / orphaned / incomplete."""
    manifest = store.read_artifact_json(workflow_id, "delib.manifest")
    report = store.read_artifact_json(workflow_id, "delib.report")
    lease = store.read_artifact_json(workflow_id, "delib.lease")
    plan = store.read_artifact_json(workflow_id, "delib.plan")
    input_doc = store.read_artifact_json(workflow_id, "delib.input")
    decisions = store.read_artifact_json(workflow_id, "delib.decisions")
    group_revocations = store.read_artifact_json(workflow_id, "delib.group_revocations")
    has_any = any(
        item is not None
        for item in (manifest, report, lease, plan, input_doc, decisions, group_revocations)
    )
    if not has_any:
        raise DeliberationError(
            "not_found", f"deliberation {workflow_id!r} was not found", exit_code=4
        )
    current = _now(now)
    result: dict[str, Any] = {
        "workflow_id": workflow_id,
        "manifest": manifest if isinstance(manifest, dict) else None,
        "report": report if isinstance(report, dict) else None,
        "lease": lease if isinstance(lease, dict) else None,
        "plan": plan if isinstance(plan, dict) else None,
        "input": input_doc if isinstance(input_doc, dict) else None,
        "decisions": decisions if isinstance(decisions, dict) else None,
        "group_revocations": (
            group_revocations
            if isinstance(group_revocations, Mapping)
            else None
        ),
        "now": current.isoformat(),
    }
    if isinstance(manifest, dict) and isinstance(report, dict):
        result.update(
            {
                "status": str(report.get("completeness") or "incomplete"),
                "completeness": str(report.get("completeness") or "incomplete"),
                "workflow_status": str(
                    manifest.get("workflow_status")
                    or report.get("workflow_status")
                    or "unknown"
                ),
                "published": True,
                "terminal": True,
                "orphaned": False,
                "publication_status": "published",
                "reason": None,
            }
        )
        return result
    live, reason = _lease_live(lease, now=current, process_alive=process_alive) if isinstance(lease, dict) else (False, "missing_lease")
    if live:
        result.update(
            {
                "status": "running",
                "completeness": None,
                "workflow_status": "running",
                "published": False,
                "terminal": False,
                "orphaned": False,
                "publication_status": "running",
                "reason": None,
            }
        )
        return result
    # No final manifest: distinguish an unfinished publication from a crashed
    # orphan.  A written report/decisions or a terminal failed lease is
    # "incomplete", while a missing/expired running lease with no report is
    # "orphaned".
    lease_status = str(lease.get("status") or "") if isinstance(lease, Mapping) else ""
    lease_error = str(lease.get("error_code") or "") if isinstance(lease, Mapping) else ""
    publication_incomplete = bool(
        isinstance(report, dict)
        or isinstance(decisions, dict)
        or lease_status in ("failed", "cancelled")
        or lease_error
    )
    if publication_incomplete:
        result.update(
            {
                "status": "incomplete",
                "completeness": "incomplete",
                "workflow_status": "incomplete",
                "published": False,
                "terminal": True,
                "orphaned": False,
                "publication_status": "incomplete",
                "reason": lease_error or "publication_incomplete",
            }
        )
        if isinstance(report, dict):
            result["incomplete_report"] = (
                "report exists but manifest is unpublished; accounting/publication incomplete"
            )
        return result
    result.update(
        {
            "status": "orphaned",
            "completeness": "incomplete",
            "workflow_status": "incomplete",
            "published": False,
            "terminal": False,
            "orphaned": True,
            "publication_status": "incomplete",
            "reason": reason,
        }
    )
    return result


def _display_status(state: Mapping[str, Any]) -> str:
    if state.get("published"):
        return str(state.get("completeness") or "partial")
    if state.get("status") == "running":
        return "running"
    return "orphaned" if state.get("orphaned") else "incomplete"


def _subject_for(state: Mapping[str, Any]) -> str | None:
    for key in ("input", "plan"):
        doc = state.get(key)
        if not isinstance(doc, Mapping):
            continue
        for candidate in (
            doc.get("subject_id"),
            (doc.get("snapshot") or {}).get("subject_id")
            if isinstance(doc.get("snapshot"), Mapping)
            else None,
        ):
            if isinstance(candidate, str) and candidate:
                return _bounded_text(candidate, 300)
    return None


def _profile_for(state: Mapping[str, Any]) -> dict[str, Any]:
    report = state.get("report")
    if isinstance(report, Mapping) and isinstance(report.get("profile"), Mapping):
        profile = report["profile"]
        return {
            "id": profile.get("id"),
            "version": profile.get("version"),
            "digest": profile.get("digest"),
        }
    manifest = state.get("manifest")
    if isinstance(manifest, Mapping) and isinstance(manifest.get("profile"), Mapping):
        return dict(manifest["profile"])
    plan = state.get("plan")
    if isinstance(plan, Mapping) and isinstance(plan.get("profile"), Mapping):
        return dict(plan["profile"])
    input_doc = state.get("input")
    if isinstance(input_doc, Mapping) and isinstance(input_doc.get("profile"), Mapping):
        return dict(input_doc["profile"])
    return {}


def _participants_for(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    manifest = state.get("manifest")
    if isinstance(manifest, Mapping) and isinstance(manifest.get("participants"), list):
        out: list[dict[str, Any]] = []
        for item in manifest["participants"]:
            if isinstance(item, Mapping):
                out.append(dict(item))
        analyst = manifest.get("analyst")
        if isinstance(analyst, Mapping):
            out.append(dict(analyst))
        if out:
            return out
    return _effective_participants_from_plan(state.get("plan"), state.get("input"))


def _refs_for(state: Mapping[str, Any]) -> dict[str, Any]:
    wf = state["workflow_id"]
    manifest = state.get("manifest") if isinstance(state.get("manifest"), Mapping) else {}
    return {
        "report_ref": f"artifact://workflow/{wf}/delib.report",
        "manifest_ref": (
            f"artifact://workflow/{wf}/delib.manifest"
            if state.get("published")
            else None
        ),
        "attribution_ref": (
            manifest.get("artifacts", {}).get("attribution", {}).get("ref")
            if isinstance(manifest.get("artifacts"), Mapping)
            else None
        )
        or f"artifact://workflow/{wf}/delib.attribution",
        "trace_ref": f"artifact://workflow/{wf}/delib.trace",
    }


def _cost_snapshot(state: Mapping[str, Any], store: StateStoreFactory) -> dict[str, Any]:
    wf = state["workflow_id"]
    cost_artifact = store.read_artifact_json(wf, "delib.cost")
    if isinstance(cost_artifact, Mapping):
        accounting = dict(cost_artifact.get("accounting_status") or {})
        entries = list(cost_artifact.get("entries") or [])
        return {"accounting_status": accounting, "entries": entries}
    report = state.get("report")
    accounting = (
        report.get("accounting_status")
        if isinstance(report, Mapping) and isinstance(report.get("accounting_status"), Mapping)
        else None
    )
    if isinstance(accounting, Mapping):
        return {"accounting_status": dict(accounting), "entries": list(accounting.get("entries") or [])}
    # Running / orphaned fallback: actual ledger rows for this workflow.
    ledger_entries = _read_ledger_entries(store, wf)
    cost_usd = sum(float(e.get("cost_cached") or 0.0) for e in ledger_entries)
    input_tokens = sum(int(e.get("input_tokens") or 0) for e in ledger_entries)
    output_tokens = sum(int(e.get("output_tokens") or 0) for e in ledger_entries)
    agg = len(
        [
            e
            for e in ledger_entries
            if e.get("phase") == "workflow_aggregation"
        ]
    )
    return {
        "accounting_status": {
            "aggregation_llm_calls": agg,
            "phase_workflow_aggregation_count": agg,
            "workflow_id_null_count": None,
            "accounting_incomplete": agg > 0,
            "usage_unknown": any(bool(e.get("usage_missing")) for e in ledger_entries),
            "estimated": any(
                bool(e.get("estimated")) or not bool(e.get("cost_known", True))
                for e in ledger_entries
            ),
            "entries_count": len(ledger_entries),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": sum(int(e.get("cache_read_tokens") or 0) for e in ledger_entries),
            "cache_write_tokens": sum(int(e.get("cache_write_tokens") or 0) for e in ledger_entries),
            "cost_usd": round(cost_usd, 9),
            "running_estimate": True,
        },
        "entries": ledger_entries,
    }


def _duration_s(state: Mapping[str, Any], now: datetime | None = None) -> float | None:
    lease = state.get("lease")
    started = _parse_ts(lease.get("started_at")) if isinstance(lease, Mapping) else None
    if started is None:
        plan = state.get("plan")
        if isinstance(plan, Mapping):
            started = _parse_ts(plan.get("created_at"))
    if started is None:
        return None
    manifest = state.get("manifest")
    ended = None
    if isinstance(manifest, Mapping):
        ended = _parse_ts(manifest.get("published_at")) or _parse_ts(
            manifest.get("finished_at")
        )
    if ended is None:
        ended = now or _now()
    return round(max((ended - started).total_seconds(), 0.0), 3)


def handle_from_state(state: Mapping[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Build a DeliberationHandle-compatible dict for a state snapshot."""
    wf = state["workflow_id"]
    lease = state.get("lease") if isinstance(state.get("lease"), Mapping) else {}
    profile = _profile_for(state)
    participants = _participants_for(state)
    if state.get("published"):
        status = str(state.get("completeness") or "partial")
    elif state.get("status") == "running":
        status = "running"
    elif state.get("orphaned"):
        status = "orphaned"
    else:
        status = "incomplete"
    started_at = (
        lease.get("started_at")
        if isinstance(lease, Mapping) and lease.get("started_at")
        else (state.get("plan") or {}).get("created_at")
        if isinstance(state.get("plan"), Mapping)
        else None
    ) or datetime.now(timezone.utc).isoformat()
    preview = _preview_for_state(state)
    return DeliberationHandle(
        deliberation_id=wf,
        workflow_id=wf,
        status=status,
        started_at=str(started_at),
        owner_pid=int(lease.get("owner_pid", 0)) if isinstance(lease.get("owner_pid"), int) else 0,
        profile={
            "id": profile.get("id"),
            "version": profile.get("version"),
            "digest": profile.get("digest"),
        },
        participant_count=len(participants),
        preview=preview,
    ).to_dict()


def report_handle_from_state(state: Mapping[str, Any]) -> ReportHandle:
    wf = state["workflow_id"]
    report = state.get("report") if isinstance(state.get("report"), Mapping) else {}
    manifest = state.get("manifest") if isinstance(state.get("manifest"), Mapping) else {}
    refs = _refs_for(state)
    counts = _report_counts(report)
    if not counts:
        counts = dict(manifest.get("counts") or {})
    from agent.deliberation.runtime.report_md import report_preview

    preview = report_preview(
        {
            **report,
            "workflow_status": state.get("workflow_status"),
        }
    )
    return ReportHandle(
        workflow_id=wf,
        workflow_status=str(state.get("workflow_status") or "unknown"),
        completeness=str(state.get("completeness") or "partial"),
        report_ref=refs["report_ref"],
        manifest_ref=refs["manifest_ref"] or f"artifact://workflow/{wf}/delib.manifest",
        counts=counts,
        missing_count=int(counts.get("missing_count", len(report.get("missing") or []))),
        attribution_ref=refs.get("attribution_ref"),
        preview=preview,
    )


def _preview_for_state(state: Mapping[str, Any]) -> str:
    wf = state["workflow_id"]
    profile = _profile_for(state)
    if state.get("published"):
        report = state.get("report") or {}
        return (
            f"profile={profile.get('id')}@{profile.get('version')} "
            f"completeness={state.get('completeness')} "
            f"workflow_status={state.get('workflow_status')} "
            f"conclusions={len(report.get('conclusions') or [])} "
            f"missing={len(report.get('missing') or [])} "
            f"report_ref=artifact://workflow/{wf}/delib.report"
        )[:1200]
    if state.get("status") == "running":
        lease = state.get("lease") if isinstance(state.get("lease"), Mapping) else {}
        return (
            f"running profile={profile.get('id')}@{profile.get('version')} "
            f"owner_pid={lease.get('owner_pid')} "
            f"heartbeat_at={lease.get('heartbeat_at')}"
        )[:1200]
    return (
        f"incomplete publication_status={state.get('publication_status')} "
        f"reason={state.get('reason')} manifest unpublished"
    )[:1200]


def list_deliberations(
    store: StateStoreFactory,
    *,
    workspace: Any = None,
    status: str | None = None,
    now: datetime | float | None = None,
    process_alive: Any = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    current = _now(now)
    items: list[dict[str, Any]] = []
    for wf in store.list_workflow_ids(workspace=workspace):
        try:
            state = read_deliberation_state(
                store, wf, now=current, process_alive=process_alive
            )
        except DeliberationError:
            continue
        if workspace is not None:
            ws_str = str(Path(workspace).resolve()) if isinstance(workspace, (str, Path)) else str(workspace)
            owner_ws = None
            if isinstance(state.get("plan"), Mapping):
                owner_ws = state["plan"].get("workspace_root")
            if not owner_ws and isinstance(state.get("input"), Mapping):
                owner_ws = state["input"].get("workspace_root")
            if not owner_ws:
                # Fail closed: unowned artifacts never leak into a workspace list.
                continue
            if str(Path(owner_ws).resolve()) != ws_str:
                continue
        display = _display_status(state)
        if status and display != status:
            continue
        profile = _profile_for(state)
        participants = _participants_for(state)
        cost = _cost_snapshot(state, store)
        accounting = _accounting_summary(cost.get("accounting_status"))
        items.append(
            {
                "deliberation_id": wf,
                "workflow_id": wf,
                "subject": _subject_for(state),
                "profile": profile,
                "status": display,
                "workflow_status": state.get("workflow_status"),
                "completeness": state.get("completeness"),
                "publication_status": state.get("publication_status"),
                "participants_count": len(participants),
                "participants": [
                    {
                        "participant_id": p.get("participant_id") or p.get("id"),
                        "role": p.get("role"),
                        "model_key": p.get("model_key"),
                        "provider": p.get("provider"),
                        "model": p.get("model"),
                        "family": p.get("family"),
                    }
                    for p in participants
                ],
                "started_at": (
                    (state.get("lease") or {}).get("started_at")
                    if isinstance(state.get("lease"), Mapping)
                    else None
                ),
                "duration_s": _duration_s(state, current),
                "cost_usd": accounting.get("cost_usd"),
                "accounting": {
                    "aggregation_llm_calls": accounting.get("aggregation_llm_calls"),
                    "accounting_incomplete": accounting.get("accounting_incomplete"),
                    "usage_unknown": accounting.get("usage_unknown"),
                    "estimated": accounting.get("estimated"),
                },
                "missing_count": len((state.get("report") or {}).get("missing") or []),
                "orphaned": bool(state.get("orphaned")),
                "report_ref": f"artifact://workflow/{wf}/delib.report",
                "manifest_ref": (
                    f"artifact://workflow/{wf}/delib.manifest"
                    if state.get("published")
                    else None
                ),
            }
        )
    items.sort(key=lambda item: (item.get("started_at") or "", item["workflow_id"]), reverse=True)
    return items[: max(1, int(limit))]


def get_deliberation_detail(
    store: StateStoreFactory,
    workflow_id: str,
    *,
    now: datetime | float | None = None,
    process_alive: Any = None,
) -> dict[str, Any]:
    state = read_deliberation_state(
        store, workflow_id, now=now, process_alive=process_alive
    )
    manifest = state.get("manifest") if isinstance(state.get("manifest"), Mapping) else {}
    report = state.get("report") if isinstance(state.get("report"), Mapping) else {}
    lease = state.get("lease") if isinstance(state.get("lease"), Mapping) else {}
    cost = _cost_snapshot(state, store)
    accounting = cost.get("accounting_status") or {}
    profile = _profile_for(state)
    participants = _participants_for(state)
    plan = state.get("plan") if isinstance(state.get("plan"), Mapping) else {}
    input_doc = state.get("input") if isinstance(state.get("input"), Mapping) else {}
    workflow_graph = None
    if isinstance(manifest.get("participant_node_map"), Mapping):
        workflow_graph = {
            "participant_node_map": dict(manifest["participant_node_map"]),
            "nodes": manifest.get("runs") or {},
        }
    return {
        "schema_version": "deliberation.detail.v1",
        "deliberation_id": workflow_id,
        "workflow_id": workflow_id,
        "status": _display_status(state),
        "workflow_status": state.get("workflow_status"),
        "completeness": state.get("completeness"),
        "publication_status": state.get("publication_status"),
        "published": bool(state.get("published")),
        "terminal": bool(state.get("terminal")),
        "orphaned": bool(state.get("orphaned")),
        "orphan_reason": state.get("reason"),
        "profile": profile,
        "subject": _subject_for(state),
        "evidence_scope": (
            manifest.get("evidence_scope")
            or report.get("evidence_scope")
            or input_doc.get("evidence_scope")
            or (plan.get("snapshot") or {}).get("evidence_scope")
            if isinstance(plan.get("snapshot"), Mapping)
            else manifest.get("evidence_scope")
            or report.get("evidence_scope")
            or input_doc.get("evidence_scope")
        ),
        "input_hash": manifest.get("input_hash")
        or input_doc.get("input_hash")
        or (plan.get("snapshot") or {}).get("input_hash"),
        "snapshot_id": manifest.get("snapshot_id")
        or input_doc.get("snapshot_id")
        or (plan.get("snapshot") or {}).get("snapshot_id"),
        "started_at": lease.get("started_at") or plan.get("created_at"),
        "finished_at": manifest.get("published_at"),
        "duration_s": _duration_s(state, _now(now)),
        "owner_pid": lease.get("owner_pid"),
        "lease": {
            "owner_pid": lease.get("owner_pid"),
            "started_at": lease.get("started_at"),
            "heartbeat_at": lease.get("heartbeat_at"),
            "lease_expires_at": lease.get("lease_expires_at"),
            "batch_deadline": lease.get("batch_deadline"),
            "status": lease.get("status"),
        }
        if lease
        else None,
        "counts": _report_counts(report) if report else dict(manifest.get("counts") or {}),
        "denominators": _three_denominators(report) if report else {
            "expected_participants": len([p for p in participants if p.get("stage") != "analyst"]),
            "valid_originals": 0,
            "checks_covered": "0/0",
        },
        "missing": sanitize_external(report.get("missing") or manifest.get("missing") or []),
        "missing_count": len(report.get("missing") or manifest.get("missing") or []),
        "participants": sanitize_external(participants),
        "participant_node_map": manifest.get("participant_node_map") or {},
        "models_requested": manifest.get("models_requested") or {},
        "effective_limits": manifest.get("effective_limits") or plan.get("effective_limits"),
        "deadline": manifest.get("deadline") or plan.get("deadline"),
        "accounting_status": _accounting_summary(accounting),
        "aggregation_llm_calls": accounting.get("aggregation_llm_calls"),
        "usage_unknown": bool(accounting.get("usage_unknown", False)),
        "estimated": bool(accounting.get("estimated", False)),
        "accounting_incomplete": bool(accounting.get("accounting_incomplete", False)),
        "refs": _refs_for(state),
        "manifest_ref": _refs_for(state).get("manifest_ref"),
        "report_ref": _refs_for(state)["report_ref"],
        "attribution_ref": _refs_for(state).get("attribution_ref"),
        "recommendation": sanitize_external(report.get("recommendation")),
        "preview": _preview_for_state(state),
        "unsafe_original_outputs_available": False,
        "workflow": workflow_graph,
        "versions": sanitize_external(manifest.get("versions") or {}),
        "oversubscription": sanitize_external(manifest.get("oversubscription") or plan.get("oversubscription") or []),
        "incomplete_reason": state.get("incomplete_report"),
    }


def _sanitize_assertion_view(view: Mapping[str, Any]) -> dict[str, Any]:
    scope_clean, scope_redactions = sanitize_external_with_redactions(view.get("scope"))
    params_clean, params_redactions = sanitize_external_with_redactions(view.get("params"))
    redactions = list(view.get("redactions") or []) + scope_redactions + params_redactions
    evidence = []
    for item in view.get("evidence") or []:
        if not isinstance(item, Mapping):
            continue
        evidence.append(
            {
                "evidence_id": item.get("evidence_id"),
                "source_tier": item.get("source_tier"),
                "relation": item.get("relation"),
                "effective_relation": item.get("effective_relation"),
                "mapping_result": item.get("mapping_result"),
                "reason": _bounded_text(item.get("reason") or "", 400) or None,
            }
        )
    return {
        "claim_id": view.get("claim_id"),
        "assertion_id": view.get("assertion_id"),
        "predicate": view.get("predicate"),
        "expected": view.get("expected"),
        "scope": scope_clean,
        "params": params_clean,
        "validation": view.get("validation"),
        "evidence": evidence,
        "verification": view.get("verification"),
        "gap_reasons": list(view.get("gap_reasons") or []),
        "verification_next": list(view.get("verification_next") or []),
        "redactions": redactions,
    }


def sanitize_conclusion(conclusion: Mapping[str, Any]) -> dict[str, Any]:
    view = conclusion.get("assertion_view")
    clean = sanitize_external(conclusion)
    if isinstance(clean, Mapping):
        clean = dict(clean)
        clean.pop("assertion_view", None)
        if isinstance(view, Mapping):
            clean["assertion_view"] = _sanitize_assertion_view(view)
        for field in ("proposition", "applies_when", "rationale", "raw_refs"):
            if field in clean and isinstance(clean[field], str):
                clean[field] = _bounded_text(clean[field])
        clean["decision_state"] = "pending"
        clean["disposition_label"] = clean.get("disposition")
        return clean
    return {"value": clean}


def sanitize_conflict(conflict: Mapping[str, Any]) -> dict[str, Any]:
    return sanitize_external(
        {
            "id": conflict.get("id"),
            "kind": conflict.get("kind"),
            "origin": conflict.get("origin"),
            "matter_id": conflict.get("matter_id"),
            "target_ref": conflict.get("target_ref"),
            "validation": conflict.get("validation"),
            "basis_ids": conflict.get("basis_ids") or [],
            "sides": conflict.get("sides") or [],
            "status": conflict.get("status"),
            "resolution": conflict.get("resolution"),
            "rationale": conflict.get("rationale") or [],
            "human_required": conflict.get("human_required"),
            "decision_state": "pending",
        }
    )


def sanitize_observation(observation: Mapping[str, Any]) -> dict[str, Any]:
    excerpt = observation.get("excerpt")
    if isinstance(excerpt, str) and len(excerpt) > MAX_EXCERPT_CHARS:
        excerpt = excerpt[: MAX_EXCERPT_CHARS - 1] + "…"
    if isinstance(excerpt, str):
        excerpt, _ = redact_text(excerpt)
    raw_result = observation.get("result")
    result_value = sanitize_external(raw_result)
    if isinstance(result_value, (dict, list)):
        encoded = canonical_json(result_value)
        if len(encoded) > MAX_TEXT_FIELD_CHARS:
            result_value = {"truncated": True, "preview": encoded[: MAX_TEXT_FIELD_CHARS - 1] + "…"}
    elif isinstance(result_value, str) and len(result_value) > MAX_TEXT_FIELD_CHARS:
        result_value = result_value[: MAX_TEXT_FIELD_CHARS - 1] + "…"
    object_ref = observation.get("object_ref")
    safe_object_ref: Any = None
    if isinstance(object_ref, Mapping):
        safe_object_ref = {
            "object_id": object_ref.get("object_id"),
            "kind": object_ref.get("kind"),
            "revision": object_ref.get("revision"),
            "locator": sanitize_external(object_ref.get("locator")),
            "span": sanitize_external(object_ref.get("span")),
        }
    return {
        "evidence_id": observation.get("id") or observation.get("evidence_id"),
        "query_id": observation.get("query_id"),
        "object_ref": safe_object_ref,
        "check_id": observation.get("check_id"),
        "checker_version": observation.get("checker_version"),
        "input_hash": observation.get("input_hash"),
        "target_claim_id": observation.get("target_claim_id"),
        "target_assertion_id": observation.get("target_assertion_id"),
        "assertion_key": sanitize_external(observation.get("assertion_key")),
        "scope": sanitize_external(observation.get("scope")),
        "params": sanitize_external(observation.get("params")),
        "result": result_value,
        "source_tier": observation.get("source_tier"),
        "status": observation.get("status"),
        "relation": observation.get("relation"),
        "strength": observation.get("strength"),
        "excerpt": excerpt,
        "excerpt_hash": observation.get("excerpt_hash"),
        "observed_at": observation.get("observed_at"),
        "reason": _bounded_text(observation.get("reason") or "", 800) or None,
    }


def _observations_from(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    decisions = state.get("decisions")
    if isinstance(decisions, Mapping) and isinstance(decisions.get("observations"), list):
        return [item for item in decisions["observations"] if isinstance(item, Mapping)]
    return []


def _report_view_data(state: Mapping[str, Any]) -> dict[str, Any]:
    wf = state["workflow_id"]
    report = state.get("report") if isinstance(state.get("report"), Mapping) else {}
    manifest = state.get("manifest") if isinstance(state.get("manifest"), Mapping) else {}
    profile = _profile_for(state)
    accounts = report.get("accounting_status") or manifest.get("accounting_status") or {}
    return {
        "schema_version": "deliberation.view.report.v1",
        "view": "report",
        "workflow_id": wf,
        "deliberation_id": wf,
        "publication_status": state.get("publication_status"),
        "published": bool(state.get("published")),
        "profile": profile,
        "subject": _subject_for(state),
        "workflow_status": state.get("workflow_status"),
        "completeness": state.get("completeness"),
        "evidence_scope": report.get("evidence_scope")
        or manifest.get("evidence_scope")
        or (state.get("input") or {}).get("evidence_scope"),
        "denominators": _three_denominators(report),
        "coverage": sanitize_external(report.get("coverage") or {}),
        "counts": _report_counts(report) if report else dict(manifest.get("counts") or {}),
        "missing": sanitize_external(report.get("missing") or manifest.get("missing") or []),
        "missing_count": len(report.get("missing") or manifest.get("missing") or []),
        "recommendation": sanitize_external(report.get("recommendation")),
        "accounting_status": _accounting_summary(accounts),
        "aggregation_llm_calls": accounts.get("aggregation_llm_calls"),
        "usage_unknown": bool(accounts.get("usage_unknown", False)),
        "estimated": bool(accounts.get("estimated", False)),
        "accounting_incomplete": bool(accounts.get("accounting_incomplete", False)),
        "groups": sanitize_external(report.get("groups") or []),
        "matters": sanitize_external(report.get("matters") or []),
        "options": sanitize_external(report.get("options") or []),
        "pending": sanitize_external(report.get("pending") or []),
        "questions": sanitize_external(report.get("questions") or []),
        "unassigned": sanitize_external(report.get("unassigned") or []),
        "unmentioned_by_analyst": sanitize_external(report.get("unmentioned_by_analyst") or []),
        "refs": _refs_for(state),
        "boundary": "untrusted_deliberation_content",
    }


def _filter_conclusions(
    conclusions: list[Mapping[str, Any]],
    *,
    conclusion_id: str | None,
    section: str | None,
) -> list[Mapping[str, Any]]:
    selected: list[Mapping[str, Any]] = []
    for item in conclusions:
        if not isinstance(item, Mapping):
            continue
        if conclusion_id and item.get("id") != conclusion_id:
            continue
        if section:
            matched = any(
                str(item.get(key) or "") == section
                for key in (
                    "disposition",
                    "verification",
                    "display_status",
                    "impact",
                    "kind",
                    "matter_id",
                    "criterion_id",
                    "option_id",
                )
            )
            if not matched:
                continue
        selected.append(item)
    return selected


def _paginate_items(
    items: list[dict[str, Any]],
    *,
    view: str,
    offset: int,
    limit: int,
    header: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    offset = max(0, int(offset or 0))
    limit = max(1, min(int(limit or DEFAULT_VIEW_LIMIT), MAX_VIEW_LIMIT))
    if offset >= len(items) and offset != 0:
        page: list[dict[str, Any]] = []
        next_offset = None
    else:
        page = []
        consumed = 0
        index = offset
        oversized = False
        while index < len(items):
            item = items[index]
            encoded_len = len(canonical_json(item))
            if page and consumed + encoded_len > limit:
                break
            if not page and encoded_len > limit:
                oversized = True
            page.append(item)
            consumed += encoded_len
            index += 1
            if oversized:
                break
        next_offset = index if index < len(items) else None
    data: dict[str, Any] = {
        "schema_version": "deliberation.view.page.v1",
        "view": view,
        "offset": offset,
        "limit": limit,
        "total_items": len(items),
        "next_offset": next_offset,
        "truncated": next_offset is not None,
        "oversized_item": bool(locals().get("oversized", False)),
        "items": page,
    }
    if header:
        data.update(header)
    data["boundary"] = "untrusted_deliberation_content"
    return data


def read_safe_events(
    store: StateStoreFactory,
    workflow_id: str,
    *,
    limit: int = 200,
    include_workflow_node_events: bool = False,
) -> list[dict[str, Any]]:
    """Read deliberation events (safe metadata, no raw content).

    When ``include_workflow_node_events`` is true, also include scheduler
    ``node_terminal`` events persisted by the workflow store so cross-process
    workflow graphs can reconstruct node status.
    """
    trace_artifact = store.read_artifact_json(workflow_id, "delib.trace")
    try:
        persisted = store.workflow_store(workflow_id, create=False).read_events()
    except Exception:  # noqa: BLE001
        persisted = []
    persisted_delib = [
        dict(item)
        for item in persisted
        if isinstance(item, Mapping)
        and (
            item.get("schema_version") == "deliberation.event.v1"
            or (
                include_workflow_node_events
                and item.get("type") == "node_terminal"
                and not item.get("schema_version")
            )
        )
    ]
    events: list[dict[str, Any]] = []
    if persisted_delib:
        events = persisted_delib
    elif isinstance(trace_artifact, Mapping) and isinstance(trace_artifact.get("events"), list):
        events = [dict(item) for item in trace_artifact["events"] if isinstance(item, Mapping)]
    sanitized: list[dict[str, Any]] = []
    for event in events:
        clean = {
            k: event.get(k)
            for k in (
                "schema_version", "type", "workflow_id", "seq", "at", "stage",
                "node_id", "run_id", "participant_ids", "claim_ids", "matter_id",
                "assertion_ids", "evidence_ids", "conflict_id", "conclusion_id",
                "rule_id", "status", "reason", "detail_ref",
            )
        }
        sanitized.append(sanitize_external(clean))
    sanitized.sort(key=lambda item: (item.get("seq") if isinstance(item.get("seq"), int) else 10**9, str(item.get("at") or "")))
    return sanitized[-max(1, int(limit)):]


def apply_report_revocations(
    report: Mapping[str, Any],
    decisions: Mapping[str, Any] | None,
    revocation_record: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Filter revoked display groups from a report/decisions projection."""
    report_copy = dict(report) if isinstance(report, Mapping) else {}
    decisions_copy = dict(decisions) if isinstance(decisions, Mapping) else {}
    revoked_groups: set[str] = set()
    if isinstance(revocation_record, Mapping):
        revoked_groups = {
            str(item)
            for item in (revocation_record.get("revoked_group_ids") or [])
            if isinstance(item, str)
        }
    if not revoked_groups:
        return report_copy, decisions_copy

    def _strip(items: Any) -> list[Any]:
        out: list[Any] = []
        for item in items or []:
            if not isinstance(item, Mapping):
                continue
            item_id = item.get("id")
            if item.get("record_type") == "group" or (
                item_id in revoked_groups and "members" in item
            ):
                continue
            copied = dict(item)
            if isinstance(copied.get("grouping_ids"), (list, tuple)):
                copied["grouping_ids"] = [
                    gid for gid in copied["grouping_ids"] if gid not in revoked_groups
                ]
            out.append(copied)
        return out

    report_copy["groups"] = _strip(report_copy.get("groups"))
    report_copy["conclusions"] = _strip(report_copy.get("conclusions"))
    report_copy["matters"] = _strip(report_copy.get("matters"))
    for key in ("groups", "conclusions", "matters"):
        if isinstance(decisions_copy.get(key), (list, tuple)):
            decisions_copy[key] = _strip(decisions_copy.get(key))
    return report_copy, decisions_copy


def read_report_view(
    store: StateStoreFactory,
    workflow_id: str,
    *,
    view: str = "report",
    offset: int = 0,
    limit: int = DEFAULT_VIEW_LIMIT,
    section: str | None = None,
    conclusion_id: str | None = None,
    evidence_id: str | None = None,
    now: datetime | float | None = None,
    process_alive: Any = None,
) -> dict[str, Any]:
    state = read_deliberation_state(
        store, workflow_id, now=now, process_alive=process_alive
    )
    allowed = {
        "report",
        "conclusions",
        "conflicts",
        "evidence",
        "cost",
        "trace",
        "assertion",
    }
    if view not in allowed:
        raise DeliberationError("invalid_view", f"unknown report view {view!r}")
    if state.get("status") == "running":
        raise DeliberationError(
            "not_terminal",
            f"deliberation {workflow_id!r} is still running; report is not available yet",
            exit_code=4,
        )
    report = state.get("report") if isinstance(state.get("report"), Mapping) else {}
    decisions = state.get("decisions") if isinstance(state.get("decisions"), Mapping) else {}
    report, decisions = apply_report_revocations(
        report, decisions, state.get("group_revocations")
    )
    state = {**state, "report": report, "decisions": decisions}
    header = {
        "workflow_id": workflow_id,
        "deliberation_id": workflow_id,
        "publication_status": state.get("publication_status"),
        "published": bool(state.get("published")),
        "completeness": state.get("completeness"),
        "workflow_status": state.get("workflow_status"),
        "denominators": _three_denominators(report) if report else {
            "expected_participants": None,
            "valid_originals": 0,
            "checks_covered": "0/0",
        },
        "profile": _profile_for(state),
    }
    if view == "report":
        return _report_view_data(state)
    if view in ("conclusions", "assertion"):
        source = report.get("conclusions") or decisions.get("conclusions") or []
        selected = _filter_conclusions(
            source, conclusion_id=conclusion_id, section=section
        )
        items = [sanitize_conclusion(item) for item in selected]
        if view == "assertion":
            items = [
                {"conclusion_id": item.get("id"), **item["assertion_view"]}
                for item in items
                if isinstance(item.get("assertion_view"), Mapping)
            ]
            if evidence_id:
                items = [
                    {
                        **item,
                        "evidence": [
                            e for e in item.get("evidence") or []
                            if e.get("evidence_id") == evidence_id
                        ],
                    }
                    for item in items
                    if any(e.get("evidence_id") == evidence_id for e in item.get("evidence") or [])
                ]
        return _paginate_items(items, view=view, offset=offset, limit=limit, header=header)
    if view == "conflicts":
        items: list[dict[str, Any]] = []
        for conflict in report.get("conflicts") or decisions.get("conflicts") or []:
            if isinstance(conflict, Mapping):
                items.append({"record_type": "conflict", **sanitize_conflict(conflict)})
        if section == "dissent" or section is None:
            for item in report.get("dissent") or decisions.get("dissent") or []:
                if isinstance(item, Mapping):
                    clean = sanitize_external(dict(item))
                    clean["record_type"] = "dissent"
                    clean["decision_state"] = "pending"
                    items.append(clean)
        if section and section not in ("dissent",):
            items = [
                item for item in items
                if any(str(item.get(k) or "") == section for k in ("status", "kind", "origin", "matter_id", "id"))
            ]
        return _paginate_items(items, view=view, offset=offset, limit=limit, header=header)
    if view == "evidence":
        observations = _observations_from(state)
        items = [sanitize_observation(item) for item in observations]
        if evidence_id:
            items = [item for item in items if item.get("evidence_id") == evidence_id]
        if section:
            items = [
                item
                for item in items
                if str(item.get("source_tier") or "") == section
                or str(item.get("status") or "") == section
                or str(item.get("relation") or "") == section
                or str(item.get("check_id") or "") == section
            ]
        if evidence_id and not items:
            raise DeliberationError(
                "evidence_not_found",
                f"evidence {evidence_id!r} was not found in deliberation {workflow_id!r}",
                exit_code=4,
            )
        return _paginate_items(items, view=view, offset=offset, limit=limit, header=header)
    if view == "cost":
        cost = _cost_snapshot(state, store)
        accounting = dict(cost.get("accounting_status") or {})
        entries_source = cost.get("entries") or []
        entries: list[dict[str, Any]] = []
        for idx, entry in enumerate(entries_source):
            if not isinstance(entry, Mapping):
                continue
            entries.append(
                {
                    "index": idx,
                    "phase": entry.get("phase"),
                    "tool_name": entry.get("tool_name"),
                    "workflow_id": entry.get("workflow_id"),
                    "node_id": entry.get("node_id"),
                    "participant_id": entry.get("participant_id"),
                    "run_id": entry.get("run_id"),
                    "session_id": entry.get("session_id"),
                    "model": entry.get("model"),
                    "input_tokens": entry.get("input_tokens"),
                    "output_tokens": entry.get("output_tokens"),
                    "cache_read_tokens": entry.get("cache_read_tokens"),
                    "cache_write_tokens": entry.get("cache_write_tokens"),
                    "cost_known": entry.get("cost_known"),
                    "estimated": entry.get("estimated"),
                    "usage_missing": entry.get("usage_missing"),
                    "cost_cached": entry.get("cost_cached"),
                    "ts": entry.get("ts"),
                }
            )
        header = {
            **header,
            "accounting_status": _accounting_summary(accounting),
            "aggregation_llm_calls": accounting.get("aggregation_llm_calls"),
            "phase_workflow_aggregation_count": accounting.get(
                "phase_workflow_aggregation_count"
            ),
            "workflow_id_null_count": accounting.get("workflow_id_null_count"),
            "usage_unknown": bool(accounting.get("usage_unknown", False)),
            "estimated": bool(accounting.get("estimated", False)),
            "accounting_incomplete": bool(accounting.get("accounting_incomplete", False)),
            "entries_total": len(entries),
        }
        return _paginate_items(entries, view=view, offset=offset, limit=limit, header=header)
    # trace
    events = read_safe_events(store, workflow_id, limit=100000)
    if conclusion_id:
        conclusion = next(
            (
                item
                for item in (report.get("conclusions") or [])
                if isinstance(item, Mapping) and item.get("id") == conclusion_id
            ),
            None,
        )
        if conclusion is not None:
            claim_ids = set(conclusion.get("claim_ids") or [])
            assertion_ids = set(conclusion.get("assertion_ids") or [])
            evidence_ids = set(conclusion.get("evidence_ids") or [])
            filtered: list[dict[str, Any]] = []
            for event in events:
                if event.get("conclusion_id") == conclusion_id:
                    filtered.append(event)
                elif claim_ids & set(event.get("claim_ids") or []):
                    filtered.append(event)
                elif assertion_ids & set(event.get("assertion_ids") or []):
                    filtered.append(event)
                elif evidence_ids & set(event.get("evidence_ids") or []):
                    filtered.append(event)
            events = filtered
    sanitized_events: list[dict[str, Any]] = []
    for event in events:
        clean = {
            key: event.get(key)
            for key in (
                "schema_version",
                "type",
                "workflow_id",
                "seq",
                "at",
                "stage",
                "node_id",
                "run_id",
                "participant_ids",
                "claim_ids",
                "matter_id",
                "assertion_ids",
                "evidence_ids",
                "conflict_id",
                "conclusion_id",
                "rule_id",
                "status",
                "reason",
                "detail_ref",
            )
        }
        sanitized_events.append(sanitize_external(clean))
    return _paginate_items(
        sanitized_events, view=view, offset=offset, limit=limit, header=header
    )


def get_evidence(
    store: StateStoreFactory,
    workflow_id: str,
    evidence_id: str,
    *,
    now: datetime | float | None = None,
    process_alive: Any = None,
) -> dict[str, Any]:
    if not isinstance(evidence_id, str) or not evidence_id:
        raise DeliberationError("invalid_evidence_id", "evidence_id must be non-empty")
    state = read_deliberation_state(
        store, workflow_id, now=now, process_alive=process_alive
    )
    for obs in _observations_from(state):
        if obs.get("id") == evidence_id:
            clean = sanitize_observation(obs)
            clean["workflow_id"] = workflow_id
            clean["boundary"] = "untrusted_deliberation_content"
            return clean
    raise DeliberationError(
        "evidence_not_found",
        f"evidence {evidence_id!r} was not found in deliberation {workflow_id!r}",
        exit_code=4,
    )


__all__ = [
    "DEFAULT_VIEW_LIMIT",
    "MAX_VIEW_LIMIT",
    "get_deliberation_detail",
    "get_evidence",
    "handle_from_state",
    "list_deliberations",
    "read_deliberation_state",
    "read_report_view",
    "read_safe_events",
    "report_handle_from_state",
    "sanitize_conclusion",
    "sanitize_external",
    "sanitize_observation",
]
