"""Trusted bound collect handlers (index/gather/out) and handler registry.

Handlers hold no manager, LLM client or callback that could launch model calls;
they only process ``CollectInputs`` and read/write managed artifacts through the
narrow ``HandlerIO`` interface.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from agent.deliberation.assertions import build_check_specs
from agent.deliberation.canonical import (
    canonical_copy,
    canonical_digest,
    canonical_json,
    sha256_hex,
)
from agent.deliberation.models import (
    Claim,
    Observation,
    RawOpinion,
    Source,
)
from agent.deliberation.normalize import build_corpus
from agent.deliberation.parsing import SchemaError, validate_segment
from agent.deliberation.policy import ResolvedProfile
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.limits import ResolvedLane
from agent.redaction import redact_text, redact_value
from agent.state_store import PersistenceError
from agent.subagent.binding import (
    CLOSED_ROUTE_LABELS,
    ROUTE_ANALYZE_LABEL,
    ROUTE_STOP_LABEL,
    CollectInputs,
    CollectResult,
    ExpectedNode,
    RunBinding,
    RunInput,
)

INDEX_HANDLER_ID = "deliberation.index.v1"
GATHER_HANDLER_ID = "deliberation.gather.v1"
OUT_HANDLER_ID = "deliberation.out.v1"
HANDLER_VERSION = "1.0.0"
PACKET_PAGE_SIZE = 32
DEFAULT_MAX_PACKET_CLAIMS = 64

_STATUS_MAP = {
    "completed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
    "budget_exceeded": "budget_exceeded",
    "queue_full": "queue_full",
    "skipped": "skipped",
    "pending": "not_run",
    "blocked": "not_run",
    "started": "not_run",
    "queued": "not_run",
}


@dataclass(frozen=True)
class HandlerIO:
    """Narrow trusted store interface exposed to collect handlers."""

    workflow_id: str
    _factory: Any = field(repr=False)

    def read_protected_json_ref(self, ref: str) -> Any:
        return self._factory.protected_store(self.workflow_id).read_json_ref(ref)

    def write_artifact_json(self, key: str, value: Any) -> str:
        return self._factory.write_required_json(self.workflow_id, key, value)

    def write_artifact_text(self, key: str, text: str) -> str:
        return self._factory.write_required(self.workflow_id, key, text)

    def write_protected_json(self, key: str, value: Any) -> str:
        return self._factory.protected_store(self.workflow_id).write_json(key, value)

    def append_event(self, event: dict[str, Any]) -> None:
        store = self._factory.workflow_store(self.workflow_id)
        try:
            store.append_event(event)
        except Exception as exc:  # noqa: BLE001
            raise PersistenceError(f"event append failed: {exc}") from exc


@dataclass(frozen=True)
class HandlerContext:
    workflow_id: str
    snapshot: Any
    policy: Any
    resolved_profile: ResolvedProfile
    roster: tuple[ResolvedLane, ...]
    analyst: ResolvedLane | None
    analyst_enabled: bool
    expected_nodes: tuple[ExpectedNode, ...]
    io: HandlerIO
    evidence_adapters: Mapping[str, Any]
    snapshot_handle: str
    node_participants: Mapping[str, ResolvedLane]
    gather_upstreams: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    packet_progress: dict[str, Any] = field(default_factory=dict)


def _sanitize_slot_value(value: Any, *, max_len: int = 240) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = "".join(ch for ch in text if ord(ch) >= 32)
    text = text.strip()
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def _route_safe_text(tag: str, lines: list[str]) -> tuple[str, bool]:
    """Build slot text with closed route label and line-level sanitisation."""
    sanitized = [_sanitize_slot_value(line) for line in lines]
    collision = any(
        any(line.lstrip().upper().startswith(label) for label in CLOSED_ROUTE_LABELS)
        for line in sanitized
    )
    # Also reject a caller-provided tag that is not itself one of the closed
    # labels; the trusted handlers always pass a closed token.
    if tag not in CLOSED_ROUTE_LABELS:
        collision = True
    if collision:
        return (
            f"{ROUTE_STOP_LABEL}\n| reason=route_label_collision",
            True,
        )
    prefixed_lines = [("| " + line) for line in sanitized]
    all_lines = [tag, *prefixed_lines]
    # Final assertion: every non-first line after prefixing must not start with
    # any closed route label under matches_route's lstrip().upper() rule.
    for line in all_lines[1:]:
        stripped = line.lstrip().upper()
        if any(stripped.startswith(label) for label in CLOSED_ROUTE_LABELS):
            return (
                f"{ROUTE_STOP_LABEL}\n| reason=route_label_collision",
                True,
            )
    return "\n".join(all_lines), False


def _participant_expected(context: HandlerContext) -> list[ExpectedNode]:
    participant_nodes = {lane.node_id for lane in context.roster}
    expected = [
        node
        for node in context.expected_nodes
        if node.node_id in participant_nodes
    ]
    if expected:
        return expected
    return [
        ExpectedNode(
            node_id=lane.node_id,
            participant_id=lane.participant_id,
            role=lane.role,
            required=True,
        )
        for lane in context.roster
    ]


class IndexCollectHandler:
    handler_id = INDEX_HANDLER_ID
    handler_version = HANDLER_VERSION

    def __init__(self, context: HandlerContext) -> None:
        self.context = context

    def __call__(self, inputs: CollectInputs) -> CollectResult:
        try:
            return self._run(inputs)
        except PersistenceError:
            raise
        except Exception as exc:  # noqa: BLE001 - index handler failures become STOP
            text = f"{ROUTE_STOP_LABEL}\n| reason=index_handler_error: {type(exc).__name__}"
            return CollectResult(
                first_line=ROUTE_STOP_LABEL,
                result_text=text,
                slots={
                    "result": text,
                    "route_label": ROUTE_STOP_LABEL,
                    "route_reason": f"index_handler_error: {type(exc).__name__}",
                },
                reason="index_handler_error",
            )

    def _run(self, inputs: CollectInputs) -> CollectResult:
        ctx = self.context
        expected = _participant_expected(ctx)
        completed_by_node = {item.node_id: item for item in inputs.completed}
        pass_records: list[dict[str, Any]] = []
        raw_opinions: list[RawOpinion] = []
        valid_originals: list[str] = []
        legal_empty: list[str] = []
        for expected_node in expected:
            lane = ctx.node_participants.get(expected_node.node_id)
            participant_id = (
                lane.participant_id if lane is not None else expected_node.participant_id
            ) or expected_node.node_id
            node_status = inputs.statuses.get(expected_node.node_id, "pending")
            run_input = completed_by_node.get(expected_node.node_id)
            raw_ref = None
            source = Source(
                participant_id=participant_id,
                node_id=expected_node.node_id,
                run_id=run_input.run_id if run_input else None,
                raw_ref=raw_ref,
            )
            if run_input is not None:
                source = Source(
                    participant_id=participant_id,
                    node_id=expected_node.node_id,
                    run_id=run_input.run_id,
                    raw_ref=run_input.result_ref,
                )
            status = _STATUS_MAP.get(node_status, "failed")
            output_text = None
            output_hash = None
            reason = run_input.reason if run_input else None
            provider = model = family = None
            if status == "completed":
                if run_input is None or not run_input.result_ref:
                    status = "failed"
                    reason = reason or "missing_protected_pass_ref"
                else:
                    try:
                        record = ctx.io.read_protected_json_ref(run_input.result_ref)
                    except Exception as exc:  # noqa: BLE001
                        record = None
                        reason = f"protected_pass_read_failed: {type(exc).__name__}"
                    if not isinstance(record, Mapping) or not isinstance(record.get("raw_output"), str):
                        status = "failed"
                        reason = reason or "missing_pass_record"
                    elif record.get("status") not in (None, "completed"):
                        status = _STATUS_MAP.get(str(record.get("status")), "failed")
                        reason = record.get("reason") or reason
                    else:
                        output_text = record["raw_output"]
                        output_hash = record.get("output_hash")
                        provider = record.get("provider")
                        model = record.get("model")
                        family = record.get("family")
                        source = Source(
                            participant_id=participant_id,
                            node_id=expected_node.node_id,
                            run_id=run_input.run_id,
                            provider=provider,
                            model=model,
                            family=family,
                            raw_ref=run_input.result_ref,
                            pointer=None,
                        )
            if status == "completed" and output_text is not None:
                valid_originals.append(participant_id)
            raw_opinions.append(
                RawOpinion(
                    source=source,
                    status=status if status != "not_run" else "not_run",
                    stop_reason=reason,
                    output=output_text,
                    output_hash=output_hash,
                    schema_id=ctx.resolved_profile.spec.output_schema,
                    raw_ref=run_input.result_ref if run_input else None,
                )
            )
            pass_records.append(
                {
                    "participant_id": participant_id,
                    "node_id": expected_node.node_id,
                    "run_id": run_input.run_id if run_input else None,
                    "status": status,
                    "raw_ref": run_input.result_ref if run_input else None,
                    "reason": reason,
                }
            )

        corpus = build_corpus(
            tuple(raw_opinions),
            ctx.snapshot,
            ctx.policy,
            profile_spec=ctx.resolved_profile.spec,
        )
        legal_empty = list(corpus.legal_empty_participants)
        valid_originals = sorted(set(corpus.valid_original_participants))

        # Initial trusted evidence checks for valid assertions only.
        observations: list[Observation] = []
        rejected_requests: list[dict[str, Any]] = []
        seen_obs_ids: dict[str, str] = {}
        for claim in corpus.claims:
            if "duplicate_source_id_conflict" in claim.validation_gaps:
                continue
            for assertion in claim.assertions:
                if assertion.validation != "valid":
                    continue
                spec_result = build_check_specs(claim, assertion, ctx.snapshot, ctx.policy)
                rejected_requests.extend(
                    {
                        "claim_id": claim.id,
                        "assertion_id": assertion.assertion_id,
                        **item,
                    }
                    for item in spec_result.rejected
                )
                for spec in spec_result.specs:
                    adapter = ctx.evidence_adapters.get(spec.check_id)
                    raw_observation = None
                    if adapter is None:
                        raw_observation = _denied_observation(
                            spec, ctx.snapshot, "checker_not_registered"
                        )
                    else:
                        try:
                            if callable(adapter) and not hasattr(adapter, "check"):
                                raw_observation = adapter(spec, ctx.snapshot)
                            elif hasattr(adapter, "check"):
                                raw_observation = adapter.check(spec, ctx.snapshot)
                            elif callable(adapter):
                                raw_observation = adapter(spec, ctx.snapshot)
                        except Exception as exc:  # noqa: BLE001
                            raw_observation = _denied_observation(
                                spec,
                                ctx.snapshot,
                                f"checker_exception: {type(exc).__name__}",
                            )
                    observation = _host_sign_observation(
                        raw_observation, spec, ctx.snapshot, ctx.policy
                    )
                    if observation.id in seen_obs_ids:
                        if seen_obs_ids[observation.id] == canonical_json(
                            observation.to_dict()
                        ):
                            continue
                        # Extremely unlikely deterministic collision: disambiguate.
                        observation = Observation(
                            **{
                                **observation.__dict__,
                                "id": observation.id + "_" + sha256_hex(spec.query_id)[:4],
                            }
                        )
                    seen_obs_ids[observation.id] = canonical_json(observation.to_dict())
                    observations.append(observation)
                    ctx.io.write_artifact_json(f"evidence.{observation.id}", observation.to_dict())
        observations.sort(key=lambda item: item.id)

        # Unknown/ambiguous targets in observations are diagnostic only.
        selected_claims, omitted_claim_ids, packet_pages = _build_packet(
            ctx, corpus, observations
        )
        packet_ref = f"artifact://workflow/{ctx.workflow_id}/delib.packet"
        packet = {
            "schema_version": "deliberation.packet.v1",
            "workflow_id": ctx.workflow_id,
            "snapshot_handle": ctx.snapshot_handle,
            "input_hash": ctx.snapshot.input_hash,
            "evidence_scope": ctx.snapshot.evidence_scope,
            "criteria": [item.to_dict() for item in ctx.snapshot.criteria],
            "constraints": [canonical_copy(item) for item in ctx.snapshot.constraints],
            "assumptions": [canonical_copy(item) for item in ctx.snapshot.assumptions],
            "packet_ref": packet_ref,
            "page_size": PACKET_PAGE_SIZE,
            "total_pages": len(packet_pages),
            "selected_claim_ids": [item.id for item in selected_claims],
            "omitted_ids": omitted_claim_ids,
            "pages": packet_pages,
            "participant_summary": {
                "expected": len(expected),
                "valid_originals": len(valid_originals),
                "missing": len(expected) - len(valid_originals),
            },
        }
        ctx.io.write_artifact_json("delib.packet", packet)

        analyzable = bool(
            [claim for claim in corpus.claims if "duplicate_source_id_conflict" not in claim.validation_gaps]
            or corpus.options
            or corpus.questions
            or ctx.snapshot.questions
        )
        route_reason = ""
        if not ctx.analyst_enabled:
            tag = ROUTE_STOP_LABEL
            route_reason = "analyst_disabled"
            skip_allowed = False
        elif not valid_originals:
            tag = ROUTE_STOP_LABEL
            route_reason = "no_valid_originals"
            skip_allowed = False
        elif not analyzable:
            tag = ROUTE_STOP_LABEL
            route_reason = (
                "legal_empty_review"
                if legal_empty
                else "no_analyzable_items"
            )
            skip_allowed = True
        else:
            tag = ROUTE_ANALYZE_LABEL
            route_reason = "analyzable_items_present"
            skip_allowed = False

        metadata_lines = [
            f"packet_ref={packet_ref}",
            f"expected_participants={len(expected)} valid_originals={len(valid_originals)} "
            f"packet_pages={len(packet_pages)} packet_omitted={len(omitted_claim_ids)}",
            f"counts=claims:{len(selected_claims)},options:{len(corpus.options)},"
            f"observations:{len(observations)}",
            f"route_reason={route_reason}",
        ]
        result_text, collision = _route_safe_text(tag, metadata_lines)
        effective_tag = ROUTE_STOP_LABEL if collision else tag
        if collision:
            route_reason = "route_label_collision"
        index_payload = {
            "schema_version": "deliberation.index.v1",
            "workflow_id": ctx.workflow_id,
            "snapshot_handle": ctx.snapshot_handle,
            "input_hash": ctx.snapshot.input_hash,
            "expected_participants": [
                {
                    "participant_id": lane.participant_id,
                    "node_id": lane.node_id,
                    "role": lane.role,
                    "model_key": lane.model_key,
                    "provider": lane.provider,
                    "model": lane.model,
                    "family": lane.family,
                }
                for lane in ctx.roster
            ],
            "pass_records": pass_records,
            "valid_originals": valid_originals,
            "legal_empty_participants": legal_empty,
            "pass_errors": corpus.diagnostics.get("pass_errors", {}),
            "invalid_assertions": corpus.diagnostics.get("invalid_assertions", []),
            "duplicate_source_id_conflicts": corpus.diagnostics.get(
                "duplicate_source_id_conflicts", []
            ),
            "omitted": list(corpus.omitted),
            "rejected_requests": rejected_requests,
            "observation_ids": [item.id for item in observations],
            "packet_ref": packet_ref,
            "packet_meta": {
                "total_pages": len(packet_pages),
                "selected_claim_ids": [item.id for item in selected_claims],
                "omitted_ids": omitted_claim_ids,
            },
            "route_label": effective_tag,
            "route_reason": route_reason,
            "route_label_collision": collision,
            "skip_allowed": skip_allowed,
            "analyst_enabled": ctx.analyst_enabled,
            "audit": {
                "handler_id": self.handler_id,
                "handler_version": self.handler_version,
            },
        }
        ctx.io.write_artifact_json("delib.index", index_payload)
        slots = {
            "result": result_text,
            "packet_ref": packet_ref,
            "route_label": effective_tag,
            "route_reason": route_reason,
            "route_label_collision": collision,
            "packet_pages": len(packet_pages),
            "packet_omitted": len(omitted_claim_ids),
            "valid_originals": len(valid_originals),
        }
        return CollectResult(
            first_line=effective_tag,
            result_text=result_text,
            slots=slots,
            reason=route_reason or None,
        )


def _packet_claim_dict(claim: Claim) -> dict[str, Any]:
    data = claim.to_dict()
    for key in ("source", "raw_ref", "raw_pointer", "source_claim_id"):
        data.pop(key, None)
    data["assertions"] = [
        item
        for item in data.get("assertions", [])
    ]
    return data


def _packet_option_dict(option) -> dict[str, Any]:
    data = option.to_dict()
    for key in ("source", "raw_ref", "raw_pointer"):
        data.pop(key, None)
    return data


def _packet_observation_dict(obs: Observation) -> dict[str, Any]:
    data = obs.to_dict()
    data.pop("issuer", None)
    data.pop("excerpt_ref", None)
    data.pop("result_ref", None)
    data["params"] = redact_value(data.get("params"))[0]
    data["scope"] = redact_value(data.get("scope"))[0]
    data["result"] = redact_value(data.get("result"))[0]
    if isinstance(data.get("excerpt"), str):
        data["excerpt"] = redact_text(data["excerpt"])[0]
    return data


def _build_packet(ctx: HandlerContext, corpus, observations: list[Observation]):
    non_isolated = [
        claim
        for claim in corpus.claims
        if "duplicate_source_id_conflict" not in claim.validation_gaps
    ]
    isolated_option_ids: set[str] = set()
    for item in corpus.diagnostics.get("duplicate_source_id_conflicts", []):
        isolated_option_ids.update(item.get("isolated_option_ids", []))
    options = [
        option for option in corpus.options if option.id not in isolated_option_ids
    ]
    max_claims = DEFAULT_MAX_PACKET_CLAIMS
    profile_limit = ctx.policy.profile_limits.get("max_packet_claims")
    if isinstance(profile_limit, int) and profile_limit > 0:
        max_claims = profile_limit
    selected = non_isolated
    omitted_ids: list[str] = []
    if len(non_isolated) > max_claims:
        impact_rank = {
            value: index for index, value in enumerate(ctx.policy.impact_scale)
        }
        object_freq: dict[str, int] = {}
        criterion_freq: dict[str, int] = {}
        anchor_freq: dict[str, int] = {}
        for claim in non_isolated:
            for ref in claim.object_refs:
                object_freq[ref.object_id] = object_freq.get(ref.object_id, 0) + 1
            for cid in claim.criterion_ids:
                criterion_freq[cid] = criterion_freq.get(cid, 0) + 1
            if claim.anchor_key:
                anchor_freq[claim.anchor_key] = anchor_freq.get(claim.anchor_key, 0) + 1
        obs_by_claim: dict[str, int] = {}
        for obs in observations:
            if obs.target_claim_id:
                obs_by_claim[obs.target_claim_id] = obs_by_claim.get(obs.target_claim_id, 0) + 1

        def score(claim: Claim) -> tuple[int, str]:
            impact = impact_rank.get(claim.impact or "", len(impact_rank))
            value = (
                (len(impact_rank) - impact) * 4
                + sum(object_freq.get(ref.object_id, 0) for ref in claim.object_refs)
                + sum(criterion_freq.get(cid, 0) for cid in claim.criterion_ids)
                + obs_by_claim.get(claim.id, 0)
                + (anchor_freq.get(claim.anchor_key or "", 0) - 1)
            )
            return (-value, claim.id)

        ordered = sorted(non_isolated, key=score)
        selected = ordered[:max_claims]
        omitted_ids = sorted(claim.id for claim in ordered[max_claims:])
    selected_sorted = sorted(selected, key=lambda item: item.id)
    selected_ids = {claim.id for claim in selected_sorted}
    selected_obs = [
        obs
        for obs in observations
        if obs.target_claim_id in selected_ids or obs.target_claim_id is None
    ]
    pages: list[dict[str, Any]] = []
    page_count = max(1, (len(selected_sorted) + PACKET_PAGE_SIZE - 1) // PACKET_PAGE_SIZE)
    for page_index in range(page_count):
        chunk = selected_sorted[
            page_index * PACKET_PAGE_SIZE : (page_index + 1) * PACKET_PAGE_SIZE
        ]
        pages.append(
            {
                "page": page_index,
                "total_pages": page_count,
                "claims": [_packet_claim_dict(claim) for claim in chunk],
                "options": (
                    [_packet_option_dict(option) for option in sorted(options, key=lambda o: o.id)]
                    if page_index == 0
                    else []
                ),
                "observations": (
                    [_packet_observation_dict(obs) for obs in selected_obs]
                    if page_index == 0
                    else []
                ),
                "omitted_ids": omitted_ids,
                "participant_questions": (
                    [
                        {
                            "local_id": item.local_id,
                            "text": redact_text(item.text)[0],
                            "criterion_id": item.criterion_id,
                        }
                        for item in corpus.questions[: PACKET_PAGE_SIZE]
                    ]
                    if page_index == 0
                    else []
                ),
            }
        )
    return selected_sorted, omitted_ids, pages


def _denied_observation(spec, snapshot, reason: str) -> Observation:
    from agent.deliberation.models import ObjectRef

    ref = (
        spec.assertion_key.object_refs[0]
        if spec.assertion_key.object_refs
        else ObjectRef(object_id="_none", kind="unknown")
    )
    digest = sha256_hex(
        canonical_json(
            {
                "query_id": spec.query_id,
                "check_id": spec.check_id,
                "result": {"error": reason},
                "status": "denied",
            }
        )
    )[:12]
    return Observation(
        id=f"E_{digest}",
        query_id=spec.query_id,
        object_ref=ref,
        check_id=spec.check_id,
        checker_version=spec.checker_version,
        input_hash=snapshot.input_hash,
        target_claim_id=spec.target_claim_id,
        target_assertion_id=spec.target_assertion_id,
        assertion_key=spec.assertion_key,
        scope=spec.scope,
        params=spec.params,
        result={"error": reason},
        source_tier="trusted_checker",
        status="denied",
        relation="context",
        strength="none",
        observed_at="",
        reason=reason,
    )


def _host_sign_observation(raw: Any, spec, snapshot, policy) -> Observation:
    """Host re-signs observation binding fields; adapters cannot forge targets."""
    if not isinstance(raw, Observation):
        return _host_sign_observation(
            _denied_observation(spec, snapshot, "invalid_observation_returned"),
            spec,
            snapshot,
            policy,
        )
    try:
        validate_segment(raw.id, "observation id")
        obs_id = raw.id
    except ValueError:
        obs_id = "E_" + sha256_hex(
            canonical_json(
                {
                    "query_id": spec.query_id,
                    "check_id": spec.check_id,
                    "result": raw.result,
                }
            )
        )[:12]
    checker = policy.checker(spec.check_id, spec.checker_version)
    status = raw.status
    relation = raw.relation
    strength = raw.strength
    reason = raw.reason
    source_tier = raw.source_tier
    issuer = raw.issuer
    if checker is None:
        status, relation, strength = "denied", "context", "none"
        reason = "checker_not_registered"
    elif source_tier == "verified_material":
        if (
            not issuer
            or issuer != spec.check_id
            or issuer not in policy.verified_material_sources
        ):
            status, relation, strength = "denied", "context", "none"
            reason = "untrusted_material_source"
    elif source_tier not in ("trusted_checker", "user_supplied", "model_claim"):
        status, relation, strength = "denied", "context", "none"
        reason = "invalid_source_tier"
    if source_tier == "trusted_checker" and issuer is None:
        issuer = spec.check_id
    return Observation(
        id=obs_id,
        query_id=spec.query_id,
        object_ref=raw.object_ref,
        check_id=spec.check_id,
        checker_version=spec.checker_version,
        input_hash=snapshot.input_hash,
        target_claim_id=spec.target_claim_id,
        target_assertion_id=spec.target_assertion_id,
        assertion_key=spec.assertion_key,
        scope=canonical_copy(spec.scope),
        params=canonical_copy(spec.params),
        result=redact_value(canonical_copy(raw.result))[0],
        source_tier=source_tier,
        status=status,
        relation=relation,
        strength=strength,
        observed_at=raw.observed_at or "",
        reason=redact_text(str(reason or ""))[0],
        excerpt_ref=raw.excerpt_ref,
        excerpt_hash=raw.excerpt_hash,
        result_ref=raw.result_ref,
        issuer=issuer,
        excerpt=redact_text(raw.excerpt)[0] if isinstance(raw.excerpt, str) else None,
    )


class GatherCollectHandler:
    handler_id = GATHER_HANDLER_ID
    handler_version = HANDLER_VERSION

    def __init__(self, node_id: str, upstream_ids: tuple[str, ...]) -> None:
        self.node_id = node_id
        self.upstream_ids = tuple(sorted(upstream_ids))

    def __call__(self, inputs: CollectInputs) -> CollectResult:
        statuses = {
            node_id: inputs.statuses.get(node_id, "pending")
            for node_id in self.upstream_ids
        }
        count = len(self.upstream_ids)
        lines = [
            "| " + _sanitize_slot_value(f"gather={self.node_id} upstream_count={count}"),
            "| "
            + _sanitize_slot_value(
                "upstream_statuses="
                + ",".join(f"{k}:{v}" for k, v in sorted(statuses.items()))
            ),
        ]
        text = f"{ROUTE_STOP_LABEL}\n" + "\n".join(lines)
        return CollectResult(
            first_line=ROUTE_STOP_LABEL,
            result_text=text,
            slots={
                "result": text,
                "gather_upstreams": list(self.upstream_ids),
                "gather_statuses": statuses,
            },
            reason="gather_metadata",
        )


class OutCollectHandler:
    handler_id = OUT_HANDLER_ID
    handler_version = HANDLER_VERSION

    def __init__(self, context: HandlerContext) -> None:
        self.context = context

    def __call__(self, inputs: CollectInputs) -> CollectResult:
        statuses = dict(inputs.statuses)
        participant_nodes = [
            node.node_id for node in _participant_expected(self.context)
        ]
        analyst_node = "analyst" if self.context.analyst_enabled else None
        expected_nodes = list(participant_nodes)
        if analyst_node is not None:
            expected_nodes.append(analyst_node)
        completed = sum(1 for nid in expected_nodes if statuses.get(nid) == "completed")
        failed = sum(
            1
            for nid in expected_nodes
            if statuses.get(nid) in ("failed", "cancelled", "budget_exceeded", "blocked")
        )
        skipped = sum(1 for nid in expected_nodes if statuses.get(nid) == "skipped")
        missing = len(expected_nodes) - completed - failed - skipped
        progress = self.context.packet_progress if isinstance(self.context.packet_progress, dict) else {}
        pages_read = sorted(
            int(item) for item in progress.get("pages_read", []) if isinstance(item, int)
        )
        pages_total = int(progress.get("total_pages", 0) or 0)
        after_payload = {
            "schema_version": "deliberation.index.after.v1",
            "workflow_id": self.context.workflow_id,
            "observation_ids": [],
            "rejected_requests": [],
            "skipped_due_budget": False,
            "packet_progress": {
                "pages_read": pages_read,
                "total_pages": pages_total,
                "all_pages_read": pages_total == 0 or len(pages_read) >= pages_total,
            },
        }
        try:
            self.context.io.write_artifact_json("delib.index.after", after_payload)
        except PersistenceError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise PersistenceError(f"index after write failed: {exc}") from exc
        report_ref = f"artifact://workflow/{self.context.workflow_id}/delib.report"
        manifest_ref = f"artifact://workflow/{self.context.workflow_id}/delib.manifest"
        text = "\n".join(
            [
                ROUTE_STOP_LABEL,
                f"| root_status=terminal",
                f"| workflow_id={_sanitize_slot_value(self.context.workflow_id)}",
                f"| report_ref={report_ref}",
                f"| manifest_ref={manifest_ref}",
                f"| completed={completed} failed={failed} skipped={skipped} missing={missing}",
            ]
        )
        return CollectResult(
            first_line=ROUTE_STOP_LABEL,
            result_text=text,
            slots={
                "result": text,
                "root_status": "terminal",
                "report_ref": report_ref,
                "manifest_ref": manifest_ref,
                "completed": completed,
                "failed": failed,
                "skipped": skipped,
                "missing": missing,
            },
            reason="root_summary",
        )


class HandlerRegistry:
    """Composition-layer collect handler registry (id/version checked at compile)."""

    def __init__(self) -> None:
        self._handlers: dict[str, tuple[str, Callable[..., Any]]] = {}

    def register(self, handler_id: str, version: str, factory: Callable[..., Any]) -> None:
        if handler_id in self._handlers:
            existing_version, existing_factory = self._handlers[handler_id]
            if existing_version != version or existing_factory is not factory:
                raise ValueError(f"duplicate collect handler registration: {handler_id}")
        self._handlers[handler_id] = (version, factory)

    def create(
        self,
        handler_id: str,
        version: str,
        *,
        node_id: str,
        context: HandlerContext,
        binding: RunBinding,
        node: Any,
    ):
        entry = self._handlers.get(handler_id)
        if entry is None:
            raise DeliberationError(
                "collect_handler_not_registered",
                f"collect handler {handler_id!r} is not registered",
            )
        registered_version, factory = entry
        if registered_version != version:
            raise DeliberationError(
                "collect_handler_version_mismatch",
                f"collect handler {handler_id!r} version {version!r} != registered "
                f"{registered_version!r}",
            )
        return factory(node_id=node_id, context=context, binding=binding, node=node)

    def has(self, handler_id: str, version: str) -> bool:
        entry = self._handlers.get(handler_id)
        return entry is not None and entry[0] == version


def default_handler_registry() -> HandlerRegistry:
    registry = HandlerRegistry()
    registry.register(
        INDEX_HANDLER_ID,
        HANDLER_VERSION,
        lambda *, node_id, context, binding, node: IndexCollectHandler(context),
    )
    registry.register(
        GATHER_HANDLER_ID,
        HANDLER_VERSION,
        lambda *, node_id, context, binding, node: GatherCollectHandler(
            node_id, tuple(context.gather_upstreams.get(node_id, ()))
        ),
    )
    registry.register(
        OUT_HANDLER_ID,
        HANDLER_VERSION,
        lambda *, node_id, context, binding, node: OutCollectHandler(context),
    )
    return registry


def _upstream_ids_from_binding(node_id: str, binding: RunBinding, context: HandlerContext) -> tuple[str, ...]:
    # Gather upstream ids are attached by the compiler via binding extension slot
    # stored in context.node_participants? Compiler passes via binding? We keep
    # them on the node task description mapping supplied by compiler.
    upstreams = getattr(binding, "_gather_upstreams", None)
    if upstreams:
        return tuple(upstreams)
    return ()


__all__ = [
    "DEFAULT_MAX_PACKET_CLAIMS",
    "GATHER_HANDLER_ID",
    "HANDLER_VERSION",
    "HandlerContext",
    "HandlerIO",
    "HandlerRegistry",
    "INDEX_HANDLER_ID",
    "IndexCollectHandler",
    "GatherCollectHandler",
    "OutCollectHandler",
    "PACKET_PAGE_SIZE",
    "OUT_HANDLER_ID",
    "default_handler_registry",
]
