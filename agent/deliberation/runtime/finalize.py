"""RunIndex reconciliation, no-model finalize, accounting and manifest publishing."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from agent.deliberation.canonical import (
    canonical_digest,
    canonical_json,
    digest_value,
    stable_id,
    strict_json_loads,
)
from agent.deliberation.models import (
    AnalystPlan,
    Observation,
    Participant,
    RawOpinion,
    ReplayBundle,
    Report,
    RequiredCheck,
    Source,
)
from agent.deliberation.parse import (
    parse_analysis_output,
    parse_observation,
    parse_replay_bundle,
)
from agent.deliberation.replay import replay
from agent.deliberation.render import render
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.handles import ReportHandle
from agent.deliberation.runtime.report_md import render_report_markdown, report_preview
from agent.state_store import PersistenceError, StateStoreFactory
from agent.subagent.binding import ExpectedNode

DELIBERATION_RESOLVER_VERSION = "deliberation.runtime.v1"


class FinalizeError(DeliberationError):
    pass


@dataclass
class RunIndex:
    workflow_id: str
    expected_nodes: tuple[ExpectedNode, ...]
    plan: Any = None
    workflow_status: str | None = None
    records: dict[str, dict[str, Any]] = None  # type: ignore[assignment]
    node_states: dict[str, dict[str, Any]] = None  # type: ignore[assignment]
    stored_artifacts: list[str] = None  # type: ignore[assignment]
    reconciled: bool = False

    def __post_init__(self) -> None:
        if self.records is None:
            self.records = {}
        if self.node_states is None:
            self.node_states = {}
        if self.stored_artifacts is None:
            self.stored_artifacts = []

    def observe(self, session: Any, run: Any) -> None:
        """Synchronous listener: pure in-memory registration, no IO/await."""
        if getattr(run, "workflow_id", None) != self.workflow_id:
            return
        self.records[run.run_id] = _run_snapshot(run)

    def absorb_run(self, run: Any) -> None:
        if getattr(run, "workflow_id", None) != self.workflow_id:
            return
        self.records[run.run_id] = _run_snapshot(run)

    def reconcile(
        self,
        terminal_envelope: Mapping[str, Any] | None,
        *,
        listener_records: Mapping[str, dict[str, Any]] | None = None,
        stored_artifacts: list[str] | None = None,
        expected: tuple[ExpectedNode, ...] | None = None,
        run_lookup: Any = None,
    ) -> "RunIndex":
        """Three-way reconciliation: expected roster + terminal states + stored refs."""
        if listener_records:
            for run_id, record in listener_records.items():
                self.records.setdefault(run_id, dict(record))
        self.stored_artifacts = list(stored_artifacts or [])
        envelope = terminal_envelope or {}
        self.workflow_status = envelope.get("status")
        nodes = envelope.get("nodes") or []
        node_map = {
            item.get("id"): dict(item)
            for item in nodes
            if isinstance(item, Mapping) and item.get("id")
        }
        self.node_states = node_map
        # Fill listener gaps from the scheduler node states / manager lookup.
        for node in expected or self.expected_nodes:
            state = node_map.get(node.node_id) or {}
            run_id = state.get("run_id")
            subagent_id = state.get("subagent_id")
            if not run_id:
                # foreach/legacy envelopes may expose run_ids; bound graphs use run_id.
                continue
            if run_id not in self.records or run_lookup is not None:
                found = None
                if callable(run_lookup) and subagent_id and run_id:
                    try:
                        found = run_lookup(subagent_id, run_id)
                    except Exception:  # noqa: BLE001
                        found = None
                if found is not None:
                    self.records[run_id] = _run_snapshot(found)
                elif run_id not in self.records:
                    self.records[run_id] = {
                        "run_id": run_id,
                        "node_id": node.node_id,
                        "participant_id": node.participant_id,
                        "status": state.get("status"),
                        "reason": state.get("reason"),
                        "protected_ref": None,
                        "result_ref": None,
                        "model_key": None,
                        "resolved_model": None,
                        "provider": None,
                        "family": None,
                        "usage": {},
                    }
        self.reconciled = True
        return self

    def record_for_node(self, node_id: str) -> dict[str, Any] | None:
        state = self.node_states.get(node_id) or {}
        run_id = state.get("run_id")
        if run_id and run_id in self.records:
            return self.records[run_id]
        for record in self.records.values():
            if record.get("node_id") == node_id:
                return record
        return None


def _run_snapshot(run: Any) -> dict[str, Any]:
    usage = getattr(run, "usage", None)
    return {
        "run_id": getattr(run, "run_id", None),
        "node_id": getattr(run, "node_id", None),
        "participant_id": getattr(run, "participant_id", None),
        "status": getattr(run, "status", None),
        "reason": getattr(run, "reason", None),
        "protected_ref": getattr(run, "protected_ref", None),
        "result_ref": getattr(run, "result_ref", None),
        "model_key": getattr(run, "model_key", None),
        "resolved_model": getattr(run, "resolved_model", None),
        "provider": getattr(run, "resolved_provider", None),
        "family": None,
        "binding_id": getattr(run, "binding_id", None),
        "restricted": bool(getattr(run, "restricted", False)),
        "usage": {
            "total_tokens": getattr(usage, "total_tokens", 0) if usage is not None else 0,
            "input_tokens": getattr(usage, "input_tokens", 0) if usage is not None else 0,
            "output_tokens": getattr(usage, "output_tokens", 0) if usage is not None else 0,
            "tool_calls": getattr(usage, "tool_calls", 0) if usage is not None else 0,
        },
    }


def _read_json_artifact(store: StateStoreFactory, workflow_id: str, key: str) -> Any:
    return store.read_artifact_json(workflow_id, key)


def _parse_observer_dict(raw: Any, diagnostics: dict[str, Any]) -> Observation | None:
    try:
        return parse_observation(raw)
    except Exception as exc:  # noqa: BLE001
        diagnostics.setdefault("corrupt_observations", []).append(
            {"error": type(exc).__name__, "detail": str(exc)[:200]}
        )
        return None


def _map_runtime_status(status: str | None) -> str:
    mapping = {
        "completed": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
        "budget_exceeded": "budget_exceeded",
        "timeout": "timeout",
        "skipped": "skipped",
        "not_run": "not_run",
        "omitted": "omitted",
        "queue_full": "queue_full",
        "blocked": "not_run",
        "pending": "not_run",
        "started": "not_run",
        "queued": "not_run",
    }
    return mapping.get(str(status or "not_run"), "failed")


def _protected_record_for(
    store: StateStoreFactory,
    workflow_id: str,
    record: dict[str, Any] | None,
) -> dict[str, Any] | None:
    ref = record.get("protected_ref") if isinstance(record, Mapping) else None
    if not ref:
        return None
    try:
        value = store.protected_store(workflow_id).read_json_ref(ref)
        return value if isinstance(value, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _build_bundle(
    run_index: RunIndex,
    plan: Any,
    store: StateStoreFactory,
    *,
    stop_reason: str | None,
    diagnostics: dict[str, Any],
) -> tuple[ReplayBundle, dict[str, Any]]:
    workflow_id = run_index.workflow_id
    snapshot = plan.snapshot
    profile = plan.resolved_profile
    policy = profile.policy
    index_data = _read_json_artifact(store, workflow_id, "delib.index")
    if not isinstance(index_data, dict):
        index_data = {}
        diagnostics["index_missing"] = True
    after_data = _read_json_artifact(store, workflow_id, "delib.index.after")
    if not isinstance(after_data, dict):
        after_data = {}

    route_label = index_data.get("route_label")
    route_reason = index_data.get("route_reason")
    route_collision = bool(index_data.get("route_label_collision", False))
    skip_allowed = bool(index_data.get("skip_allowed", False))
    packet_meta = index_data.get("packet_meta") or {}
    omitted_claim_ids = list(packet_meta.get("omitted_ids") or [])
    index_passes = {
        item.get("node_id"): item
        for item in index_data.get("pass_records", [])
        if isinstance(item, Mapping)
    }

    passes: list[RawOpinion] = []
    pass_diagnostics: list[dict[str, Any]] = []
    for lane in plan.lanes:
        node_id = lane.node_id
        state = (run_index.node_states or {}).get(node_id) or {}
        record = run_index.record_for_node(node_id)
        index_pass = index_passes.get(node_id)
        node_status = state.get("status") or (record or {}).get("status")
        if index_pass is not None and index_pass.get("status"):
            status = _map_runtime_status(index_pass.get("status"))
        else:
            status = _map_runtime_status(node_status)
        reason = (
            (index_pass or {}).get("reason")
            or state.get("reason")
            or (record or {}).get("reason")
        )
        output_text = None
        output_hash = None
        provider = lane.provider
        model = lane.model
        family = lane.family
        run_id = (index_pass or {}).get("run_id") or state.get("run_id") or (record or {}).get("run_id")
        raw_ref = (index_pass or {}).get("raw_ref") or (record or {}).get("protected_ref")
        if status == "completed":
            protected = _protected_record_for(store, workflow_id, {"protected_ref": raw_ref})
            if protected is None:
                status = "failed"
                reason = "missing_protected_pass_record"
                raw_ref = None
            elif not isinstance(protected.get("raw_output"), str):
                status = "failed"
                reason = "protected_pass_record_invalid"
                raw_ref = None
            else:
                output_text = protected["raw_output"]
                output_hash = protected.get("output_hash")
                provider = protected.get("provider") or provider
                model = protected.get("model") or model
                family = protected.get("family") or family
                run_id = protected.get("run_id") or run_id
                if protected.get("status") not in (None, "completed"):
                    status = _map_runtime_status(protected.get("status"))
                    reason = protected.get("reason") or reason
                    output_text = None
        source = Source(
            participant_id=lane.participant_id,
            node_id=node_id,
            run_id=run_id,
            provider=provider,
            model=model,
            family=family,
            raw_ref=raw_ref,
            pointer=None,
        )
        passes.append(
            RawOpinion(
                source=source,
                status=status,
                stop_reason=reason,
                output=output_text,
                output_hash=output_hash,
                schema_id=profile.spec.output_schema,
                raw_ref=raw_ref,
            )
        )
        pass_diagnostics.append(
            {
                "participant_id": lane.participant_id,
                "node_id": node_id,
                "status": status,
                "reason": reason,
                "raw_ref": raw_ref,
            }
        )

    # Analyst status and output.
    analyst_planned = bool(plan.analyst_enabled and plan.analyst_lane is not None)
    analyst_state = (run_index.node_states or {}).get("analyst") or {}
    analyst_record = run_index.record_for_node("analyst")
    analyst_node_status = analyst_state.get("status") or (analyst_record or {}).get("status")
    analyst_status = "not_run"
    analyst_reason = None
    analysis_output = None
    analyst_coverage: dict[str, Any] = {
        "packet_pages": int(packet_meta.get("total_pages", 0) or 0),
        "omitted_claim_ids": omitted_claim_ids,
        "truncated": bool(omitted_claim_ids),
        "route_label_collision": route_collision,
    }
    if analyst_planned:
        if analyst_node_status == "completed":
            protected = _protected_record_for(store, workflow_id, analyst_record)
            if protected is None:
                # Try listener record lookup by node.
                analyst_status = "failed"
                analyst_reason = "missing_protected_analysis_record"
            elif not isinstance(protected.get("raw_output"), str):
                analyst_status = "failed"
                analyst_reason = "invalid_protected_analysis_record"
            else:
                try:
                    raw_value = strict_json_loads(protected["raw_output"])
                    analysis_output = parse_analysis_output(raw_value)
                    analyst_status = "completed"
                except Exception as exc:  # noqa: BLE001
                    analyst_status = "failed"
                    analyst_reason = f"analysis_parse_error: {type(exc).__name__}"
        elif analyst_node_status == "skipped":
            analyst_status = "skipped"
            if route_collision:
                analyst_reason = "route_label_collision"
                skip_allowed = False
            else:
                analyst_reason = route_reason or analyst_state.get("reason") or "route_stop"
            if route_reason == "analyst_disabled":
                analyst_planned = False
                analyst_status = "not_run"
        elif analyst_node_status in ("failed", "cancelled", "budget_exceeded", "timeout"):
            mapped_analyst = _map_runtime_status(analyst_node_status)
            # AnalystPlan's schema has no cancelled/budget_exceeded status; map
            # to failed while preserving the original reason/cause.
            analyst_status = (
                "failed"
                if mapped_analyst in ("cancelled", "budget_exceeded")
                else mapped_analyst
            )
            analyst_reason = (
                analyst_state.get("reason")
                or ((analyst_record or {}).get("reason"))
                or mapped_analyst
            )
        elif analyst_node_status in ("pending", "blocked", "not_run", None):
            if index_data.get("route_label") == "__DELIB_STOP__":
                analyst_status = "skipped"
                analyst_reason = route_reason or "route_stop"
            else:
                analyst_status = "not_run"
                analyst_reason = "analyst_did_not_run"
        else:
            analyst_status = _map_runtime_status(analyst_node_status)
            analyst_reason = analyst_state.get("reason")
    analyst_plan = AnalystPlan(
        planned=analyst_planned,
        status=analyst_status,
        reason=analyst_reason,
        coverage=analyst_coverage,
        skip_allowed=bool(skip_allowed),
    )

    # Observations from index + after artifacts.
    obs_ids: list[str] = list(index_data.get("observation_ids") or [])
    obs_ids.extend(after_data.get("observation_ids") or [])
    observations: list[Observation] = []
    seen_obs: set[str] = set()
    for obs_id in obs_ids:
        if obs_id in seen_obs:
            continue
        seen_obs.add(obs_id)
        raw = _read_json_artifact(store, workflow_id, f"evidence.{obs_id}")
        if not isinstance(raw, dict):
            diagnostics.setdefault("missing_evidence_artifacts", []).append(obs_id)
            continue
        parsed = _parse_observer_dict(raw, diagnostics)
        if parsed is not None:
            observations.append(parsed)
    rejected_requests = list(index_data.get("rejected_requests") or []) + list(
        after_data.get("rejected_requests") or []
    )
    diagnostics["rejected_requests"] = rejected_requests
    diagnostics["index_diagnostics"] = {
        "route_reason": route_reason,
        "route_label_collision": route_collision,
        "pass_errors": index_data.get("pass_errors", {}),
        "invalid_assertions": index_data.get("invalid_assertions", []),
        "duplicate_source_id_conflicts": index_data.get(
            "duplicate_source_id_conflicts", []
        ),
        "omitted": index_data.get("omitted", []),
        "packet_meta": packet_meta,
    }
    diagnostics["passes"] = pass_diagnostics
    diagnostics["new_references"] = after_data

    # Plan oversubscription + index omitted are carried as bundle omissions.
    omissions: list[Any] = []
    for item in plan.oversubscription:
        omissions.append({"kind": "oversubscription", **item})
    for node_id, item in index_passes.items():
        pass
    if route_collision:
        omissions.append({"kind": "route_label_collision"})
    if after_data.get("skipped_due_budget"):
        omissions.append({"kind": "new_references_skipped_budget"})

    expected_participants = tuple(plan.roster)
    resolved_stop = stop_reason
    if resolved_stop is None:
        if run_index.workflow_status == "budget_exceeded":
            resolved_stop = "budget_exceeded"
        elif run_index.workflow_status == "cancelled":
            resolved_stop = "cancelled"
    versions = {
        "bundle": "deliberation.bundle.v1",
        "pass": "deliberation.pass.v1",
        "analysis": "deliberation.analysis.v1",
        "report": "deliberation.report.v1",
        "decisions": "deliberation.decisions.v1",
        "profile": profile.spec.version,
        "resolver": DELIBERATION_RESOLVER_VERSION,
    }
    bundle_dict = {
        "schema_version": "deliberation.bundle.v1",
        "snapshot": snapshot.to_dict(),
        "expected_participants": [item.to_dict() for item in expected_participants],
        "required_checks": [item.to_dict() for item in plan.required_checks],
        "analyst": analyst_plan.to_dict(),
        "passes": [item.to_dict() for item in passes],
        "observations": [item.to_dict() for item in observations],
        "analysis": analysis_output.to_dict() if analysis_output is not None else None,
        "policy": policy.to_dict(),
        "stop_reason": resolved_stop,
        "omissions": omissions,
        "versions": versions,
    }
    bundle = parse_replay_bundle(bundle_dict)
    meta = {
        "index_data": index_data,
        "after_data": after_data,
        "route_label": route_label,
        "route_reason": route_reason,
        "route_collision": route_collision,
        "analyst_status": analyst_status,
        "analyst_reason": analyst_reason,
        "passes_meta": pass_diagnostics,
        "observations": observations,
        "analysis_output": analysis_output,
    }
    return bundle, meta


def _entry_in_window(entry: Mapping[str, Any], window: tuple[str, str] | None) -> bool:
    if window is None:
        return False
    ts = entry.get("ts")
    if not isinstance(ts, str) or not ts:
        return False
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        start = datetime.fromisoformat(window[0].replace("Z", "+00:00"))
        end = datetime.fromisoformat(window[1].replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return start <= parsed <= end


def compute_accounting(
    ledger: Any,
    *,
    workflow_id: str,
    run_window: tuple[str, str] | None,
) -> dict[str, Any]:
    entries_for_wf: list[dict[str, Any]] = []
    all_entries: list[dict[str, Any]] = []
    if ledger is not None:
        entries_fn = getattr(ledger, "entries", None)
        if callable(entries_fn):
            try:
                all_entries = list(entries_fn())
            except TypeError:
                all_entries = []
            try:
                entries_for_wf = list(entries_fn(workflow_id=workflow_id))
            except Exception:  # noqa: BLE001
                entries_for_wf = [
                    e for e in all_entries if e.get("workflow_id") == workflow_id
                ]
        elif isinstance(ledger, list):
            all_entries = list(ledger)
            entries_for_wf = [
                e for e in all_entries if e.get("workflow_id") == workflow_id
            ]
    session_prefix = f"workflow:{workflow_id}"
    aggregation_entries: list[dict[str, Any]] = []
    for entry in all_entries:
        if entry.get("phase") != "workflow_aggregation":
            continue
        if (
            entry.get("workflow_id") == workflow_id
            or str(entry.get("session_id") or "").startswith(session_prefix)
            or entry.get("workflow_id") is None
            and _entry_in_window(entry, run_window)
        ):
            aggregation_entries.append(entry)
    null_entries: list[dict[str, Any]] = []
    for entry in all_entries:
        if entry.get("workflow_id") is not None:
            continue
        if (
            str(entry.get("session_id") or "").startswith(session_prefix)
            or (
                entry.get("phase") == "workflow_aggregation"
                and _entry_in_window(entry, run_window)
            )
            or _entry_in_window(entry, run_window)
        ):
            null_entries.append(entry)
    input_tokens = sum(int(e.get("input_tokens") or 0) for e in entries_for_wf)
    output_tokens = sum(int(e.get("output_tokens") or 0) for e in entries_for_wf)
    cache_read = sum(int(e.get("cache_read_tokens") or 0) for e in entries_for_wf)
    cache_write = sum(int(e.get("cache_write_tokens") or 0) for e in entries_for_wf)
    cost_usd = sum(float(e.get("cost_cached") or 0.0) for e in entries_for_wf)
    usage_unknown = any(
        bool(e.get("usage_missing"))
        or e.get("input_tokens") is None
        or e.get("output_tokens") is None
        for e in entries_for_wf
    )
    estimated = any(
        bool(e.get("estimated")) or not bool(e.get("cost_known", True))
        for e in entries_for_wf
    )
    aggregation_llm_calls = len(aggregation_entries)
    accounting_incomplete = aggregation_llm_calls > 0 or bool(null_entries)
    return {
        "aggregation_llm_calls": aggregation_llm_calls,
        "phase_workflow_aggregation_count": len(
            [e for e in entries_for_wf if e.get("phase") == "workflow_aggregation"]
        ),
        "workflow_id_null_count": len(null_entries),
        "workflow_id_null_entry_ids": [
            e.get("seq") or e.get("ts") for e in null_entries[:10]
        ],
        "accounting_incomplete": accounting_incomplete,
        "usage_unknown": usage_unknown,
        "estimated": estimated,
        "cost_known": not estimated,
        "entries_count": len(entries_for_wf),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "cost_usd": round(cost_usd, 9),
        "entries": [
            {
                "phase": e.get("phase"),
                "tool_name": e.get("tool_name"),
                "workflow_id": e.get("workflow_id"),
                "node_id": e.get("node_id"),
                "participant_id": e.get("participant_id"),
                "run_id": e.get("run_id"),
                "model": e.get("model"),
                "input_tokens": e.get("input_tokens"),
                "output_tokens": e.get("output_tokens"),
                "cache_read_tokens": e.get("cache_read_tokens", 0),
                "cache_write_tokens": e.get("cache_write_tokens", 0),
                "cost_known": e.get("cost_known"),
                "estimated": e.get("estimated"),
                "usage_missing": e.get("usage_missing"),
                "cost_cached": e.get("cost_cached"),
                "ts": e.get("ts"),
            }
            for e in entries_for_wf
        ],
    }


def _commit_sha(workspace: Path | None) -> str | None:
    if os.environ.get("ASTERWYND_COMMIT_SHA"):
        return os.environ["ASTERWYND_COMMIT_SHA"]
    if workspace is None:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "HEAD"],
            capture_output=True,
            timeout=2,
            check=False,
        )
    except Exception:  # noqa: BLE001
        return None
    if proc.returncode == 0:
        text = proc.stdout.decode("utf-8", errors="replace").strip()
        if text:
            return text
    return None


def _append_deliberation_events(
    store: StateStoreFactory,
    workflow_id: str,
    *,
    bundle: ReplayBundle,
    decisions: Any,
    report: Report,
    meta: Mapping[str, Any],
    accounting: Mapping[str, Any],
) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc).isoformat()
    events: list[dict[str, Any]] = []

    def make(
        event_type: str,
        *,
        stage: str,
        node_id: str | None = None,
        run_id: str | None = None,
        participant_ids: list[str] | None = None,
        claim_ids: list[str] | None = None,
        matter_id: str | None = None,
        assertion_ids: list[str] | None = None,
        evidence_ids: list[str] | None = None,
        conflict_id: str | None = None,
        conclusion_id: str | None = None,
        rule_id: str | None = None,
        status: str = "",
        detail_ref: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        event = {
            "type": event_type,
            "schema_version": "deliberation.event.v1",
            "workflow_id": workflow_id,
            "at": now,
            "stage": stage,
            "node_id": node_id,
            "run_id": run_id,
            "participant_ids": participant_ids or [],
            "claim_ids": claim_ids or [],
            "matter_id": matter_id,
            "assertion_ids": assertion_ids or [],
            "evidence_ids": evidence_ids or [],
            "conflict_id": conflict_id,
            "conclusion_id": conclusion_id,
            "rule_id": rule_id,
            "status": status,
            "detail_ref": detail_ref,
        }
        if reason is not None:
            event["reason"] = reason
        return event

    passes_meta = meta.get("passes_meta") or []
    completed = {item["participant_id"] for item in passes_meta if item.get("status") == "completed"}
    for item in passes_meta:
        if item.get("status") == "completed":
            events.append(
                make(
                    "pass_validated",
                    stage="validate",
                    node_id=item.get("node_id"),
                    run_id=None,
                    participant_ids=[item["participant_id"]],
                    status="valid",
                    detail_ref=item.get("raw_ref"),
                )
            )
        else:
            events.append(
                make(
                    "pass_rejected",
                    stage="validate",
                    node_id=item.get("node_id"),
                    participant_ids=[item["participant_id"]],
                    status=item.get("status") or "invalid",
                    reason=item.get("reason"),
                )
            )
    for group in decisions.groups:
        events.append(
            make(
                "display_group_proposed",
                stage="resolve",
                claim_ids=list(group.members),
                rule_id=group.grouping_policy or group.origin,
                status=group.validation,
                detail_ref="artifact://workflow/" + workflow_id + "/delib.decisions",
            )
        )
    if decisions.observations:
        events.append(
            make(
                "evidence_checked",
                stage="evidence",
                evidence_ids=[obs.id for obs in decisions.observations],
                claim_ids=sorted(
                    {
                        obs.target_claim_id
                        for obs in decisions.observations
                        if obs.target_claim_id
                    }
                ),
                status="checked",
                detail_ref="artifact://workflow/" + workflow_id + "/delib.decisions",
            )
        )
    for conflict in decisions.conflicts:
        events.append(
            make(
                "conflict",
                stage="resolve",
                matter_id=conflict.matter_id,
                conflict_id=conflict.id,
                claim_ids=sorted(
                    {cid for side in conflict.sides for cid in side.claim_ids}
                ),
                assertion_ids=sorted(
                    {aid for side in conflict.sides for aid in side.assertion_ids}
                ),
                evidence_ids=sorted(
                    {eid for side in conflict.sides for eid in side.evidence_ids}
                ),
                rule_id=conflict.rationale[0] if conflict.rationale else None,
                status=conflict.status,
                detail_ref="artifact://workflow/" + workflow_id + "/delib.decisions",
            )
        )
    for conclusion in decisions.conclusions:
        events.append(
            make(
                "decision",
                stage="resolve",
                matter_id=conclusion.matter_id,
                claim_ids=list(conclusion.claim_ids),
                assertion_ids=list(conclusion.assertion_ids),
                evidence_ids=list(conclusion.evidence_ids),
                conflict_id=conclusion.conflict_ids[0] if conclusion.conflict_ids else None,
                conclusion_id=conclusion.id,
                rule_id=conclusion.rule_ids[0] if conclusion.rule_ids else None,
                status=conclusion.disposition or conclusion.verification or conclusion.kind,
                detail_ref="artifact://workflow/" + workflow_id + "/delib.decisions",
            )
        )
    events.append(
        make(
            "debate_skipped",
            stage="resolve",
            status="skipped",
            reason="debate_disabled_phase1",
        )
    )
    store_obj = store.workflow_store(workflow_id)
    for event in events:
        try:
            store_obj.append_event(event)
        except Exception as exc:  # noqa: BLE001
            raise PersistenceError(f"failed to append deliberation event: {exc}") from exc
    return events


def compute_terminal_digest(
    run_index: RunIndex,
    plan: Any,
    stop_reason: str | None = None,
) -> str:
    """Deterministic terminal-state digest used for idempotent finalize."""
    nodes: list[dict[str, Any]] = []
    for expected in run_index.expected_nodes:
        state = (run_index.node_states or {}).get(expected.node_id) or {}
        record = run_index.record_for_node(expected.node_id) or {}
        nodes.append(
            {
                "node_id": expected.node_id,
                "participant_id": expected.participant_id,
                "status": state.get("status") or record.get("status") or "not_run",
                "reason": state.get("reason") or record.get("reason"),
                "run_id": state.get("run_id") or record.get("run_id"),
            }
        )
    nodes.sort(key=lambda item: item["node_id"])
    graph_nodes = sorted(
        (
            str(node_id),
            str((state or {}).get("status") or "not_run"),
            str((state or {}).get("reason") or ""),
        )
        for node_id, state in (run_index.node_states or {}).items()
    )
    return canonical_digest(
        {
            "input_hash": plan.snapshot.input_hash,
            "plan_hash": plan.manifest_hash,
            "stop_reason": stop_reason,
            "workflow_status": run_index.workflow_status,
            "expected": nodes,
            "graph": graph_nodes,
        }
    )


def finalize(
    run_index: RunIndex,
    *,
    plan: Any = None,
    store: StateStoreFactory,
    ledger: Any = None,
    bill: Any = None,
    policy: Any = None,
    scheduler_envelope: Mapping[str, Any] | None = None,
    stop_reason: str | None = None,
    run_window: tuple[str, str] | None = None,
    workflow_status: str | None = None,
) -> dict[str, Any]:
    """No-model finalize: replay -> render -> required artifacts -> manifest last."""
    if plan is None:
        plan = getattr(run_index, "plan", None)
    if plan is None:
        raise FinalizeError(
            "missing_plan",
            "finalize requires a BoundPlan (or RunIndex.plan)",
            exit_code=4,
        )
    workflow_id = run_index.workflow_id
    effective_policy = policy or plan.resolved_profile.policy
    if run_index.workflow_status is None and scheduler_envelope is not None:
        run_index.workflow_status = scheduler_envelope.get("status")
    envelope = scheduler_envelope
    terminal_digest = compute_terminal_digest(run_index, plan, stop_reason)
    existing_manifest = store.read_artifact_json(workflow_id, "delib.manifest")
    if isinstance(existing_manifest, dict) and existing_manifest.get("schema_version") == "deliberation.manifest.v1":
        if (
            existing_manifest.get("terminal_digest") == terminal_digest
            and existing_manifest.get("input_hash") == plan.snapshot.input_hash
            and existing_manifest.get("plan_hash") == plan.manifest_hash
        ):
            existing_report = store.read_artifact_json(workflow_id, "delib.report") or {}
            existing_decisions = store.read_artifact_json(workflow_id, "delib.decisions") or {}
            existing_manifest_obj = existing_manifest
            accounting_existing = existing_manifest_obj.get("accounting_status") or {}
            handle = ReportHandle(
                workflow_id=workflow_id,
                workflow_status=str(
                    existing_manifest_obj.get("workflow_status")
                    or existing_report.get("workflow_status")
                    or "unknown"
                ),
                completeness=str(
                    existing_manifest_obj.get("completeness")
                    or existing_report.get("completeness")
                    or "partial"
                ),
                report_ref=f"artifact://workflow/{workflow_id}/delib.report",
                manifest_ref=f"artifact://workflow/{workflow_id}/delib.manifest",
                counts=dict(
                    existing_manifest_obj.get("counts")
                    or _report_counts_from_dict(existing_report)
                ),
                missing_count=int(
                    existing_manifest_obj.get("missing_count")
                    or len(existing_report.get("missing") or [])
                ),
                attribution_ref=f"artifact://workflow/{workflow_id}/delib.attribution",
                preview=report_preview(existing_report),
            )
            return {
                "handle": handle,
                "report": existing_report,
                "decisions": existing_decisions,
                "manifest": existing_manifest_obj,
                "accounting": accounting_existing,
                "idempotent": True,
            }
        raise FinalizeError(
            "finalize_conflict",
            "an already published manifest has a different terminal digest/input/plan",
            detail={
                "existing_terminal_digest": existing_manifest.get("terminal_digest"),
                "terminal_digest": terminal_digest,
            },
            exit_code=4,
        )
    diagnostics: dict[str, Any] = {}
    bundle, meta = _build_bundle(
        run_index,
        plan,
        store,
        stop_reason=stop_reason,
        diagnostics=diagnostics,
    )
    decisions = replay(
        bundle,
        profile_spec=plan.resolved_profile.spec,
    )
    report = render(decisions, effective_policy)
    accounting = compute_accounting(
        ledger if ledger is not None else bill,
        workflow_id=workflow_id,
        run_window=run_window,
    )
    root_missing = False
    if isinstance(envelope, Mapping):
        diag = envelope.get("diagnostics") or {}
        root_missing = bool(diag.get("root_missing"))
    accounting["root_missing"] = root_missing
    account_status = dict(accounting)
    if decisions.diagnostics.get("route_label_collision") or meta.get("route_collision"):
        account_status["route_label_collision"] = True
    if diagnostics.get("index_missing"):
        account_status["index_missing"] = True
    wf_status = (
        workflow_status
        or run_index.workflow_status
        or (envelope or {}).get("status")
        or "unknown"
    )
    report_ref = f"artifact://workflow/{workflow_id}/delib.report"
    manifest_ref = f"artifact://workflow/{workflow_id}/delib.manifest"
    attribution_ref = f"artifact://workflow/{workflow_id}/delib.attribution"
    trace_ref = f"artifact://workflow/{workflow_id}/delib.trace"
    report = replace(
        report,
        workflow_id=workflow_id,
        workflow_status=str(wf_status),
        manifest_ref=manifest_ref,
        trace_ref=trace_ref,
        attribution_ref=attribution_ref,
        accounting_status=account_status,
        recommendation=(
            None
            if accounting["accounting_incomplete"] or report.completeness in ("cancelled", "insufficient")
            else report.recommendation
        ),
    )
    # Include root_missing in coverage copy for transparent diagnostics.
    coverage = dict(report.coverage)
    coverage["root_missing"] = root_missing
    report = replace(report, coverage=coverage)

    # Resolve model/participant mappings for manifest.
    participant_node_map = {
        lane.participant_id: lane.node_id for lane in plan.lanes
    }
    if plan.analyst_lane is not None:
        participant_node_map[plan.analyst_lane.participant_id] = "analyst"
    models_requested = {}
    for binding in plan.bindings.values():
        if binding.llm is not None:
            models_requested[binding.node_id] = binding.llm.to_dict()
    active_runs = {
        record.get("node_id"): {
            "run_id": record.get("run_id"),
            "status": record.get("status"),
            "model_key": record.get("model_key"),
            "resolved_model": record.get("resolved_model"),
            "provider": record.get("provider"),
        }
        for record in run_index.records.values()
    }

    # Write decisions/report/cost/attribution/trace/events through required writers.
    decisions_dict = decisions.to_dict()
    decisions_dict["runtime"] = {
        "diagnostics": diagnostics,
        "index_diagnostics": meta.get("index_data", {}),
        "accounting_status": account_status,
    }
    report_dict = report.to_dict()
    store.write_required_json(workflow_id, "delib.decisions", decisions_dict)
    store.write_required_json(workflow_id, "delib.report", report_dict)
    markdown = render_report_markdown(
        report_dict,
        decisions=decisions_dict,
        accounting=account_status,
        workflow_status=str(wf_status),
    )
    import re as _re

    markdown = _re.sub(r"protected://[^\s\"'`<>]+", "[protected-ref]", markdown)
    store.write_required(workflow_id, "delib.report.md", markdown)
    store.write_required_json(
        workflow_id,
        "delib.cost",
        {
            "schema_version": "deliberation.cost.v1",
            "workflow_id": workflow_id,
            "accounting_status": account_status,
            "entries": accounting["entries"],
        },
    )
    store.write_required_json(
        workflow_id,
        "delib.attribution",
        {
            "schema_version": "deliberation.attribution.v1",
            "workflow_id": workflow_id,
            "accounting_status": account_status,
            "participant_node_map": participant_node_map,
            "entries": accounting["entries"],
        },
    )
    events = _append_deliberation_events(
        store,
        workflow_id,
        bundle=bundle,
        decisions=decisions,
        report=report,
        meta=meta,
        accounting=account_status,
    )
    store.write_required_json(
        workflow_id,
        "delib.trace",
        {
            "schema_version": "deliberation.trace.v1",
            "workflow_id": workflow_id,
            "events": events,
            "summary": {
                "analyst_status": meta.get("analyst_status"),
                "route_reason": meta.get("route_reason"),
                "passes": meta.get("passes_meta"),
            },
        },
    )
    if account_status.get("root_missing"):
        # Non-essential audit diagnostic; recorded, does not block publication.
        pass
    if accounting["accounting_incomplete"]:
        # Block manifest publication; write report_failed event and surface.
        try:
            store.workflow_store(workflow_id).append_event(
                {
                    "type": "report_failed",
                    "schema_version": "deliberation.event.v1",
                    "workflow_id": workflow_id,
                    "stage": "publish",
                    "status": "accounting_incomplete",
                    "at": datetime.now(timezone.utc).isoformat(),
                    "detail_ref": report_ref,
                    "reason": "accounting_incomplete",
                }
            )
        except Exception:  # noqa: BLE001
            pass
        raise FinalizeError(
            "accounting_incomplete",
            "aggregation_llm_calls != 0 or unattributed entries detected; manifest publication blocked",
            detail={
                "report_ref": report_ref,
                "accounting_status": account_status,
            },
            exit_code=4,
        )

    # Manifest last (atomic required write).
    manifest_summary_refs = {
        "report": {
            "ref": report_ref,
            "digest": digest_value(report_dict),
        },
        "decisions": {
            "ref": f"artifact://workflow/{workflow_id}/delib.decisions",
            "digest": digest_value(decisions_dict),
        },
        "report_markdown": {
            "ref": f"artifact://workflow/{workflow_id}/delib.report.md",
            "digest": digest_value(markdown),
        },
        "cost": {
            "ref": f"artifact://workflow/{workflow_id}/delib.cost",
            "digest": digest_value(accounting),
        },
        "attribution": {
            "ref": attribution_ref,
            "digest": digest_value(accounting),
        },
    }
    manifest = {
        "schema_version": "deliberation.manifest.v1",
        "workflow_id": workflow_id,
        "status": "terminal",
        "workflow_status": str(wf_status),
        "completeness": report.completeness,
        "profile": {
            "id": plan.resolved_profile.spec.id,
            "version": plan.resolved_profile.spec.version,
            "digest": plan.resolved_profile.spec.digest,
        },
        "evidence_scope": bundle.snapshot.evidence_scope,
        "input_hash": bundle.snapshot.input_hash,
        "snapshot_id": bundle.snapshot.snapshot_id,
        "snapshot_handle": plan.snapshot_handle,
        "spec_hash": plan.spec_hash,
        "bindings_hash": plan.bindings_hash,
        "plan_hash": plan.manifest_hash,
        "terminal_digest": terminal_digest,
        "required_checks": [item.to_dict() for item in plan.required_checks],
        "counts": _report_counts(report),
        "missing": [canonical_json(item) for item in report.missing],
        "missing_count": len(report.missing),
        "participant_node_map": participant_node_map,
        "participants": [
            {
                "participant_id": lane.participant_id,
                "node_id": lane.node_id,
                "role": lane.role,
                "model_key": lane.model_key,
                "provider": lane.provider,
                "model": lane.model,
                "family": lane.family,
                "limits": lane.binding_limits.to_dict(),
            }
            for lane in plan.lanes
        ],
        "analyst": (
            {
                "participant_id": plan.analyst_lane.participant_id,
                "node_id": "analyst",
                "role": plan.analyst_lane.role,
                "model_key": plan.analyst_lane.model_key,
                "provider": plan.analyst_lane.provider,
                "model": plan.analyst_lane.model,
                "family": plan.analyst_lane.family,
                "limits": plan.analyst_lane.binding_limits.to_dict(),
            }
            if plan.analyst_lane is not None
            else None
        ),
        "models_requested": models_requested,
        "runs": active_runs,
        "effective_limits": plan.effective_limits.to_dict(),
        "deadline": plan.deadline.to_dict(),
        "aggregation_llm_calls": accounting["aggregation_llm_calls"],
        "accounting_status": account_status,
        "oversubscription": list(plan.oversubscription),
        "versions": {
            "asterwynd_version": "0.1.0",
            "commit_sha": _commit_sha(getattr(plan, "workspace", None)),
            "price_table_version": "table_v1",
            "tool_implementation": "deliberation.restricted_v1",
            "resolver": DELIBERATION_RESOLVER_VERSION,
            "bundle": bundle.schema_version,
            "profile": plan.resolved_profile.spec.version,
            "pass": "deliberation.pass.v1",
            "analysis": "deliberation.analysis.v1",
            "report": report.schema_version,
        },
        "provider_fields_unavailable": {
            "model_version": None,
            "temperature": None,
            "seed": None,
            "reason": "provider does not report model revision/temperature/seed in Phase 1",
        },
        "artifacts": manifest_summary_refs,
        "published_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        store.write_required_json(workflow_id, "delib.manifest", manifest)
    except PersistenceError:
        try:
            store.workflow_store(workflow_id).append_event(
                {
                    "type": "report_failed",
                    "schema_version": "deliberation.event.v1",
                    "workflow_id": workflow_id,
                    "stage": "publish",
                    "status": "persistence_error",
                    "at": datetime.now(timezone.utc).isoformat(),
                }
            )
        except Exception:  # noqa: BLE001
            pass
        raise
    try:
        store.workflow_store(workflow_id).append_event(
            {
                "type": "report_ready",
                "schema_version": "deliberation.event.v1",
                "workflow_id": workflow_id,
                "stage": "publish",
                "status": report.completeness,
                "at": datetime.now(timezone.utc).isoformat(),
                "detail_ref": manifest_ref,
            }
        )
    except Exception:  # noqa: BLE001
        pass
    handle = ReportHandle(
        workflow_id=workflow_id,
        workflow_status=str(wf_status),
        completeness=report.completeness,
        counts=_report_counts(report),
        missing_count=len(report.missing),
        report_ref=report_ref,
        manifest_ref=manifest_ref,
        attribution_ref=attribution_ref,
        preview=report_preview(report_dict),
    )
    return {
        "handle": handle,
        "report": report_dict,
        "decisions": decisions_dict,
        "manifest": manifest,
        "accounting": account_status,
        "bundle": bundle,
        "events": events,
    }


def _report_counts(report: Report) -> dict[str, Any]:
    coverage = report.coverage or {}
    required = coverage.get("required_checks") or {}
    return {
        "expected_participants": coverage.get("expected_participants"),
        "valid_originals": coverage.get("valid_originals", 0),
        "checks_covered": required.get("checks_covered", "0/0"),
        "checks_satisfied": required.get("satisfied", 0),
        "checks_total": required.get("required_total", 0),
        "checks_failed": required.get("failed", 0),
        "conclusions": len(report.conclusions),
        "conflicts": len(report.conflicts),
        "groups": len(report.groups),
        "pending": len(report.pending),
        "questions": len(report.questions),
        "dissent": len(report.dissent),
        "unassigned": len(report.unassigned),
        "unmentioned_by_analyst": len(report.unmentioned_by_analyst),
        "missing_count": len(report.missing),
    }


def _report_counts_from_dict(report: Mapping[str, Any]) -> dict[str, Any]:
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


__all__ = [
    "FinalizeError",
    "RunIndex",
    "compute_accounting",
    "compute_terminal_digest",
    "finalize",
]
