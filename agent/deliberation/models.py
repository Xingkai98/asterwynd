"""Core data contracts for the deliberation synthesis layer (v8 design §3.3).

All records are frozen dataclasses with explicit ``to_dict`` serialization.
The pure core only manipulates values passed in; these models never perform
I/O, call clocks or invoke models.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from agent.deliberation.canonical import canonical_copy, json_ready
from agent.deliberation.policy import (
    ASSERTION_EXPECTATIONS,
    ASSERTION_ROLES,
    VERIFICATION_VALUES,
    ResolvedPolicy,
)

DELIBERATION_BUNDLE_VERSION = "deliberation.bundle.v1"
DELIBERATION_PASS_VERSION = "deliberation.pass.v1"
DELIBERATION_ANALYSIS_VERSION = "deliberation.analysis.v1"
DELIBERATION_DECISIONS_VERSION = "deliberation.decisions.v1"
DELIBERATION_REPORT_VERSION = "deliberation.report.v1"
DELIBERATION_EVENT_VERSION = "deliberation.event.v1"

PASS_STATUSES = (
    "completed", "failed", "timeout", "skipped", "not_run", "omitted",
    "cancelled", "budget_exceeded", "queue_full", "error",
)
SOURCE_TIERS = ("trusted_checker", "verified_material", "user_supplied", "model_claim")
OBSERVATION_STATUSES = ("ok", "missing", "denied", "timeout", "stale", "error")
OBSERVATION_RELATIONS = ("supports", "refutes", "context", "inconclusive")
OBSERVATION_STRENGTHS = ("direct", "indirect", "none")
CLAIM_TYPES = ("fact", "risk", "preference", "assumption")
STANCES = ("affirm", "deny", "uncertain", "not_applicable")
DISPLAY_STATUSES = ("confirmed", "likely", "disputed", "unsubstantiated")
MATTER_KINDS = ("proposition", "criterion", "option_group", "question", "decision")
CONFLICT_KINDS = ("fact", "scope", "impact", "tradeoff", "incompatible", "evidence")
CONFLICT_ORIGINS = ("host_formal", "analyst_candidate", "human")
CONFLICT_VALIDATIONS = ("formal", "proposed", "rejected")
CONFLICT_STATUSES = ("open", "resolved", "escalated")
QUESTION_ORIGINS = ("input", "participant", "analyst", "host", "human")
PARTICIPANT_STAGES = ("independent", "analyst", "pro", "con", "judge")
ANALYST_STATUSES = ("completed", "failed", "timeout", "skipped", "not_run", "omitted")


def _d(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return json_ready(value)


@dataclass(frozen=True)
class Limits:
    max_tokens: int | None = None
    max_time_s: float | None = None
    max_calls: int | None = None
    per_call_output_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_tokens": self.max_tokens,
            "max_time_s": self.max_time_s,
            "max_calls": self.max_calls,
            "per_call_output_tokens": self.per_call_output_tokens,
        }


@dataclass(frozen=True)
class Participant:
    id: str
    role: str = ""
    stage: str = "independent"
    model_key: str = ""
    provider: str = ""
    model: str = ""
    family: str | None = None
    focus: tuple[str, ...] = ()
    prompt_id: str | None = None
    prompt_version: str | None = None
    schema_id: str | None = None
    capabilities: tuple[str, ...] = ()
    weight: float | None = None
    limits: Limits = field(default_factory=Limits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "stage": self.stage,
            "model_key": self.model_key,
            "provider": self.provider,
            "model": self.model,
            "family": self.family,
            "focus": list(self.focus),
            "prompt_id": self.prompt_id,
            "prompt_version": self.prompt_version,
            "schema_id": self.schema_id,
            "capabilities": list(self.capabilities),
            "weight": self.weight,
            "limits": self.limits.to_dict(),
        }


@dataclass(frozen=True)
class ObjectRef:
    object_id: str
    kind: str
    revision: str | None = None
    locator: Any = None
    span: Any = None
    digest: str | None = None
    extension: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "object_id": self.object_id,
            "kind": self.kind,
            "revision": self.revision,
            "locator": self.locator,
            "span": self.span,
            "digest": self.digest,
            "extension": self.extension,
        }

    @property
    def identity(self) -> tuple[str, str, str | None]:
        return (self.object_id, self.kind, self.revision)


@dataclass(frozen=True)
class Criterion:
    id: str
    text: str
    priority: str = "soft"
    check_id: str | None = None
    revision: str | None = None
    extension: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "priority": self.priority,
            "check_id": self.check_id,
            "revision": self.revision,
            "extension": self.extension,
        }


@dataclass(frozen=True)
class Snapshot:
    snapshot_id: str
    input_hash: str
    subject_id: str
    scope: tuple[Any, ...]
    objects: tuple[ObjectRef, ...]
    criteria: tuple[Criterion, ...]
    constraints: tuple[Any, ...] = ()
    assumptions: tuple[Any, ...] = ()
    redactions: tuple[Any, ...] = ()
    omitted: tuple[Any, ...] = ()
    evidence_scope: str = ""
    created_at: str = ""
    revision: str | None = None
    questions: tuple[Any, ...] = ()
    extension: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "input_hash": self.input_hash,
            "subject_id": self.subject_id,
            "revision": self.revision,
            "scope": list(self.scope),
            "objects": [item.to_dict() for item in self.objects],
            "criteria": [item.to_dict() for item in self.criteria],
            "constraints": list(self.constraints),
            "assumptions": list(self.assumptions),
            "redactions": list(self.redactions),
            "omitted": list(self.omitted),
            "evidence_scope": self.evidence_scope,
            "created_at": self.created_at,
            "questions": list(self.questions),
            "extension": self.extension,
        }

    def object_by_id(self, object_id: str) -> ObjectRef | None:
        for item in self.objects:
            if item.object_id == object_id:
                return item
        return None

    def criterion_by_id(self, criterion_id: str) -> Criterion | None:
        for item in self.criteria:
            if item.id == criterion_id:
                return item
        return None


@dataclass(frozen=True)
class Source:
    participant_id: str
    node_id: str | None = None
    run_id: str | None = None
    provider: str | None = None
    model: str | None = None
    family: str | None = None
    raw_ref: str | None = None
    pointer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "participant_id": self.participant_id,
            "node_id": self.node_id,
            "run_id": self.run_id,
            "provider": self.provider,
            "model": self.model,
            "family": self.family,
            "raw_ref": self.raw_ref,
            "pointer": self.pointer,
        }


@dataclass(frozen=True)
class RawOpinion:
    source: Source
    status: str = "completed"
    stop_reason: str | None = None
    output: Any = None
    output_hash: str | None = None
    schema_id: str | None = None
    received_at: str = ""
    raw_ref: str | None = None
    transcript_ref: str | None = None
    trace_ref: str | None = None
    parse_errors: tuple[Any, ...] = ()
    omissions: tuple[Any, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source.to_dict(),
            "status": self.status,
            "stop_reason": self.stop_reason,
            "output": self.output,
            "output_hash": self.output_hash,
            "schema_id": self.schema_id,
            "received_at": self.received_at,
            "raw_ref": self.raw_ref,
            "transcript_ref": self.transcript_ref,
            "trace_ref": self.trace_ref,
            "parse_errors": list(self.parse_errors),
            "omissions": list(self.omissions),
        }


@dataclass(frozen=True)
class AssertionKey:
    object_refs: tuple[ObjectRef, ...]
    predicate: str
    params: Any = field(default_factory=dict)
    scope: Any = None
    condition: str = "always"
    criterion_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "criterion_id": self.criterion_id,
            "object_refs": [item.to_dict() for item in self.object_refs],
            "condition": self.condition,
            "params": self.params,
            "scope": self.scope,
            "predicate": self.predicate,
        }


@dataclass(frozen=True)
class Assertion:
    assertion_id: str
    assertion_key: AssertionKey
    expected: str = "holds"
    role: str = "finding"
    raw_span: Any = None
    validation: str = "valid"
    gap_reasons: tuple[str, ...] = ()
    extension: Any = None
    # Host-computed admission metadata (never trusted from model output):
    admitted_check_id: str | None = None
    admitted_checker_version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "assertion_id": self.assertion_id,
            "assertion_key": self.assertion_key.to_dict(),
            "expected": self.expected,
            "role": self.role,
            "raw_span": self.raw_span,
            "validation": self.validation,
            "gap_reasons": list(self.gap_reasons),
            "extension": self.extension,
            "admitted_check_id": self.admitted_check_id,
            "admitted_checker_version": self.admitted_checker_version,
        }


@dataclass(frozen=True)
class Claim:
    id: str
    identifier: str  # local id (design's Claim.id before host assigns stable id)
    object_refs: tuple[ObjectRef, ...]
    claim_type: str = "fact"
    category: str = ""
    criterion_ids: tuple[str, ...] = ()
    condition: str = "always"
    mechanism: Any = None
    effect: Any = None
    statement: str = ""
    target_id: str | None = None
    stance: str = "affirm"
    assertions: tuple[Assertion, ...] = ()
    source_claim_id: str = ""
    anchor_key: str | None = None
    rationale: tuple[Any, ...] = ()
    impact: str | None = None
    confidence: float | None = None
    evidence_requests: tuple[Any, ...] = ()
    reproduction: Any = None
    suggested_checks: tuple[Any, ...] = ()
    suggestion: Any = None
    source: Source = field(default_factory=lambda: Source(participant_id=""))
    extension: Any = field(default_factory=dict)
    validation_gaps: tuple[str, ...] = ()
    raw_ref: str | None = None
    raw_pointer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "local_id": self.identifier,
            "object_refs": [item.to_dict() for item in self.object_refs],
            "claim_type": self.claim_type,
            "category": self.category,
            "criterion_ids": list(self.criterion_ids),
            "condition": self.condition,
            "mechanism": self.mechanism,
            "effect": self.effect,
            "statement": self.statement,
            "target_id": self.target_id,
            "stance": self.stance,
            "assertions": [item.to_dict() for item in self.assertions],
            "source_claim_id": self.source_claim_id,
            "anchor_key": self.anchor_key,
            "rationale": list(self.rationale),
            "impact": self.impact,
            "confidence": self.confidence,
            "evidence_requests": list(self.evidence_requests),
            "reproduction": self.reproduction,
            "suggested_checks": list(self.suggested_checks),
            "suggestion": self.suggestion,
            "source": self.source.to_dict(),
            "extension": self.extension,
            "validation_gaps": list(self.validation_gaps),
            "raw_ref": self.raw_ref,
            "raw_pointer": self.raw_pointer,
        }


@dataclass(frozen=True)
class Option:
    id: str
    identifier: str
    title: str
    assumptions: tuple[Any, ...] = ()
    decisions: tuple[Any, ...] = ()
    criterion_claims: tuple[Any, ...] = ()
    risks: tuple[Any, ...] = ()
    alternatives: tuple[Any, ...] = ()
    source: Source = field(default_factory=lambda: Source(participant_id=""))
    extension: Any = field(default_factory=dict)
    raw_ref: str | None = None
    raw_pointer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "local_id": self.identifier,
            "title": self.title,
            "assumptions": list(self.assumptions),
            "decisions": list(self.decisions),
            "criterion_claims": list(self.criterion_claims),
            "risks": list(self.risks),
            "alternatives": list(self.alternatives),
            "source": self.source.to_dict(),
            "extension": self.extension,
            "raw_ref": self.raw_ref,
            "raw_pointer": self.raw_pointer,
        }


@dataclass(frozen=True)
class CheckSpec:
    query_id: str
    target_claim_id: str
    target_assertion_id: str
    assertion_key: AssertionKey
    check_id: str
    checker_version: str
    input_hash: str
    params: Any
    scope: Any

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "target_claim_id": self.target_claim_id,
            "target_assertion_id": self.target_assertion_id,
            "assertion_key": self.assertion_key.to_dict(),
            "check_id": self.check_id,
            "checker_version": self.checker_version,
            "input_hash": self.input_hash,
            "params": self.params,
            "scope": self.scope,
        }


@dataclass(frozen=True)
class Observation:
    id: str
    query_id: str
    object_ref: ObjectRef
    check_id: str
    checker_version: str
    input_hash: str
    assertion_key: AssertionKey | None
    scope: Any
    params: Any
    result: Any
    source_tier: str
    status: str
    relation: str
    strength: str
    observed_at: str = ""
    reason: str = ""
    target_claim_id: str | None = None
    target_assertion_id: str | None = None
    excerpt_ref: str | None = None
    excerpt_hash: str | None = None
    result_ref: str | None = None
    issuer: str | None = None
    excerpt: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "query_id": self.query_id,
            "object_ref": self.object_ref.to_dict(),
            "check_id": self.check_id,
            "checker_version": self.checker_version,
            "input_hash": self.input_hash,
            "target_claim_id": self.target_claim_id,
            "target_assertion_id": self.target_assertion_id,
            "assertion_key": (
                self.assertion_key.to_dict() if self.assertion_key is not None else None
            ),
            "scope": self.scope,
            "params": self.params,
            "result": self.result,
            "source_tier": self.source_tier,
            "status": self.status,
            "relation": self.relation,
            "strength": self.strength,
            "excerpt_ref": self.excerpt_ref,
            "excerpt_hash": self.excerpt_hash,
            "result_ref": self.result_ref,
            "observed_at": self.observed_at,
            "reason": self.reason,
            "issuer": self.issuer,
            "excerpt": self.excerpt,
        }


@dataclass(frozen=True)
class AnalysisGroup:
    members: tuple[str, ...]
    relation: str = "related"
    basis_ids: tuple[str, ...] = ()
    rationale: str = ""
    display_only: bool = True
    origin: str = "analyst"


@dataclass(frozen=True)
class AnalysisLink:
    left: str
    right: str
    relation: str
    basis_ids: tuple[str, ...] = ()
    reason: str = ""
    common_mechanism: str | None = None


@dataclass(frozen=True)
class AnalysisConflict:
    kind: str
    sides: tuple[Any, ...]
    basis_ids: tuple[str, ...] = ()
    rationale: str = ""
    target_ref: str | None = None


@dataclass(frozen=True)
class AnalysisChallenge:
    target_id: str
    condition: str
    statement: str
    evidence_requests: tuple[Any, ...] = ()
    test: Any = None


@dataclass(frozen=True)
class AnalysisComparison:
    option_id: str
    criterion_id: str
    claim_ids: tuple[str, ...] = ()
    assessment: str = ""
    assumptions: tuple[Any, ...] = ()


@dataclass(frozen=True)
class AnalysisOutput:
    groups: tuple[AnalysisGroup, ...] = ()
    links: tuple[AnalysisLink, ...] = ()
    conflicts: tuple[AnalysisConflict, ...] = ()
    challenges: tuple[AnalysisChallenge, ...] = ()
    comparisons: tuple[AnalysisComparison, ...] = ()
    proposed_choice: Any = None
    open_questions: tuple[Any, ...] = ()
    omitted_ids: tuple[str, ...] = ()
    schema_version: str = DELIBERATION_ANALYSIS_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "groups": [
                {
                    "members": list(item.members),
                    "relation": item.relation,
                    "basis_ids": list(item.basis_ids),
                    "rationale": item.rationale,
                    "display_only": item.display_only,
                    **({"origin": item.origin} if item.origin != "analyst" else {}),
                }
                for item in self.groups
            ],
            "links": [
                {
                    "left": item.left,
                    "right": item.right,
                    "relation": item.relation,
                    "common_mechanism": item.common_mechanism,
                    "basis_ids": list(item.basis_ids),
                    "reason": item.reason,
                }
                for item in self.links
            ],
            "conflicts": [
                {
                    "kind": item.kind,
                    "sides": list(item.sides),
                    "basis_ids": list(item.basis_ids),
                    "rationale": item.rationale,
                    **({"target_ref": item.target_ref} if item.target_ref else {}),
                }
                for item in self.conflicts
            ],
            "challenges": [
                {
                    "target_id": item.target_id,
                    "condition": item.condition,
                    "statement": item.statement,
                    "evidence_requests": list(item.evidence_requests),
                    "test": item.test,
                }
                for item in self.challenges
            ],
            "comparisons": [
                {
                    "option_id": item.option_id,
                    "criterion_id": item.criterion_id,
                    "claim_ids": list(item.claim_ids),
                    "assessment": item.assessment,
                    "assumptions": list(item.assumptions),
                }
                for item in self.comparisons
            ],
            "proposed_choice": self.proposed_choice,
            "open_questions": list(self.open_questions),
            "omitted_ids": list(self.omitted_ids),
        }


@dataclass(frozen=True)
class MatterPosition:
    claim_ids: tuple[str, ...] = ()
    option_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_ids": list(self.claim_ids),
            "option_ids": list(self.option_ids),
        }


@dataclass(frozen=True)
class Matter:
    id: str
    kind: str
    statement: str | None = None
    ref: str | None = None
    positions: tuple[MatterPosition, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    conflict_ids: tuple[str, ...] = ()
    open_question_ids: tuple[str, ...] = ()
    pending_ids: tuple[str, ...] = ()
    grouping_ids: tuple[str, ...] = ()
    human_required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "statement": self.statement,
            "ref": self.ref,
            "positions": [item.to_dict() for item in self.positions],
            "evidence_ids": list(self.evidence_ids),
            "conflict_ids": list(self.conflict_ids),
            "open_question_ids": list(self.open_question_ids),
            "pending_ids": list(self.pending_ids),
            "grouping_ids": list(self.grouping_ids),
            "human_required": self.human_required,
        }


@dataclass(frozen=True)
class ConflictSide:
    claim_ids: tuple[str, ...] = ()
    assertion_ids: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    assumptions: tuple[Any, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_ids": list(self.claim_ids),
            "assertion_ids": list(self.assertion_ids),
            "evidence_ids": list(self.evidence_ids),
            "assumptions": list(self.assumptions),
        }

    @property
    def identity(self) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        return (
            self.claim_ids,
            self.assertion_ids,
            self.evidence_ids,
            tuple(str(item) for item in self.assumptions),
        )


@dataclass(frozen=True)
class Conflict:
    id: str
    kind: str
    origin: str
    matter_id: str
    target_ref: str
    validation: str
    basis_ids: tuple[str, ...] = ()
    sides: tuple[ConflictSide, ...] = ()
    status: str = "open"
    resolution: Any = None
    rationale: tuple[Any, ...] = ()
    history: tuple[Any, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "origin": self.origin,
            "matter_id": self.matter_id,
            "target_ref": self.target_ref,
            "validation": self.validation,
            "basis_ids": list(self.basis_ids),
            "sides": [item.to_dict() for item in self.sides],
            "status": self.status,
            "resolution": self.resolution,
            "rationale": list(self.rationale),
            "history": list(self.history),
        }


@dataclass(frozen=True)
class DisplayGroup:
    id: str
    members: tuple[str, ...]
    related: tuple[AnalysisLink, ...] = ()
    basis_ids: tuple[str, ...] = ()
    rationale: tuple[Any, ...] = ()
    origin: str = "analyst"
    grouping_policy: str | None = None
    revocable: bool = True
    relation: str = "related"
    validation: str = "proposed_unverified"
    unresolved_links: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "members": list(self.members),
            "related": [
                {
                    "left": link.left,
                    "right": link.right,
                    "relation": link.relation,
                    "common_mechanism": link.common_mechanism,
                    "basis_ids": list(link.basis_ids),
                    "reason": link.reason,
                }
                for link in self.related
            ],
            "basis_ids": list(self.basis_ids),
            "rationale": list(self.rationale),
            "origin": self.origin,
            "grouping_policy": self.grouping_policy,
            "revocable": self.revocable,
            "relation": self.relation,
            "validation": self.validation,
            "unresolved_links": [dict(item) for item in self.unresolved_links],
        }


@dataclass(frozen=True)
class Question:
    id: str
    matter_id: str
    origin: str
    source_id: str
    local_id: str
    text: str
    claim_ids: tuple[str, ...] = ()
    criterion_id: str | None = None
    option_ids: tuple[str, ...] = ()
    status: str = "open"
    answer_ref: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "matter_id": self.matter_id,
            "origin": self.origin,
            "source_id": self.source_id,
            "local_id": self.local_id,
            "text": self.text,
            "claim_ids": list(self.claim_ids),
            "criterion_id": self.criterion_id,
            "option_ids": list(self.option_ids),
            "status": self.status,
            "answer_ref": self.answer_ref,
        }


@dataclass(frozen=True)
class Pending:
    id: str
    matter_id: str
    target_kind: str  # "assertion" | "conflict"
    reason_code: str
    gap_reasons: tuple[str, ...] = ()
    verification_next: tuple[str, ...] = ()
    human_required: bool = False
    claim_id: str | None = None
    assertion_id: str | None = None
    conflict_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        if self.target_kind == "assertion":
            target: dict[str, Any] = {
                "claim_id": self.claim_id,
                "assertion_id": self.assertion_id,
            }
        else:
            target = {"conflict_id": self.conflict_id}
        return {
            "id": self.id,
            "matter_id": self.matter_id,
            "target": target,
            "reason_code": self.reason_code,
            "gap_reasons": list(self.gap_reasons),
            "verification_next": list(self.verification_next),
            "human_required": self.human_required,
        }

    @property
    def target_key(self) -> tuple[Any, ...]:
        if self.target_kind == "assertion":
            return ("assertion", self.claim_id, self.assertion_id)
        return ("conflict", self.conflict_id)


@dataclass(frozen=True)
class AssertionEvidence:
    evidence_id: str
    source_tier: str
    relation: str
    effective_relation: str
    mapping_result: str
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "source_tier": self.source_tier,
            "relation": self.relation,
            "effective_relation": self.effective_relation,
            "mapping_result": self.mapping_result,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AssertionView:
    claim_id: str
    assertion_id: str
    predicate: str
    expected: str
    scope: Any
    params: Any
    validation: str
    evidence: tuple[AssertionEvidence, ...] = ()
    verification: str | None = None
    gap_reasons: tuple[str, ...] = ()
    verification_next: tuple[str, ...] = ()
    redactions: tuple[Any, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "assertion_id": self.assertion_id,
            "predicate": self.predicate,
            "expected": self.expected,
            "scope": self.scope,
            "params": self.params,
            "validation": self.validation,
            "evidence": [item.to_dict() for item in self.evidence],
            "verification": self.verification,
            "gap_reasons": list(self.gap_reasons),
            "verification_next": list(self.verification_next),
            "redactions": list(self.redactions),
        }


@dataclass(frozen=True)
class Conclusion:
    id: str
    kind: str
    matter_id: str
    target_ref: str
    claim_ids: tuple[str, ...]
    assertion_ids: tuple[str, ...]
    proposition: str
    applies_when: str
    axis: str
    action: str
    decision_state: str = "pending"
    criterion_id: str | None = None
    option_id: str | None = None
    expected: str | None = None
    raw_refs: tuple[str, ...] = ()
    grouping_ids: tuple[str, ...] = ()
    gap_reasons: tuple[str, ...] = ()
    verification: str | None = None
    display_status: str | None = None
    assertion_view: AssertionView | None = None
    disposition: str | None = None
    impact: str | None = None
    evidence_ids: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    conflict_ids: tuple[str, ...] = ()
    dissent_ids: tuple[str, ...] = ()
    rule_ids: tuple[str, ...] = ()
    rationale: tuple[Any, ...] = ()
    verification_next: tuple[str, ...] = ()
    human_required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "matter_id": self.matter_id,
            "target_ref": self.target_ref,
            "criterion_id": self.criterion_id,
            "option_id": self.option_id,
            "claim_ids": list(self.claim_ids),
            "assertion_ids": list(self.assertion_ids),
            "expected": self.expected,
            "raw_refs": list(self.raw_refs),
            "grouping_ids": list(self.grouping_ids),
            "proposition": self.proposition,
            "applies_when": self.applies_when,
            "axis": self.axis,
            "gap_reasons": list(self.gap_reasons),
            "verification": self.verification,
            "display_status": self.display_status,
            "assertion_view": self.assertion_view.to_dict() if self.assertion_view else None,
            "disposition": self.disposition,
            "impact": self.impact,
            "evidence_ids": list(self.evidence_ids),
            "source_ids": list(self.source_ids),
            "conflict_ids": list(self.conflict_ids),
            "dissent_ids": list(self.dissent_ids),
            "rule_ids": list(self.rule_ids),
            "rationale": list(self.rationale),
            "action": self.action,
            "verification_next": list(self.verification_next),
            "human_required": self.human_required,
            "decision_state": self.decision_state,
        }


@dataclass(frozen=True)
class Dissent:
    id: str
    matter_id: str
    claim_ids: tuple[str, ...]
    assertion_ids: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    reason: str = ""
    verification: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "matter_id": self.matter_id,
            "claim_ids": list(self.claim_ids),
            "assertion_ids": list(self.assertion_ids),
            "source_ids": list(self.source_ids),
            "reason": self.reason,
            "verification": self.verification,
        }


@dataclass(frozen=True)
class DecisionSet:
    matters: tuple[Matter, ...] = ()
    claims: tuple[Claim, ...] = ()
    options: tuple[Option, ...] = ()
    observations: tuple[Observation, ...] = ()
    conclusions: tuple[Conclusion, ...] = ()
    groups: tuple[DisplayGroup, ...] = ()
    conflicts: tuple[Conflict, ...] = ()
    dissent: tuple[Dissent, ...] = ()
    questions: tuple[Question, ...] = ()
    pending: tuple[Pending, ...] = ()
    unassigned: tuple[str, ...] = ()
    unmentioned_by_analyst: tuple[str, ...] = ()
    coverage: Mapping[str, Any] = field(default_factory=dict)
    missing: tuple[Any, ...] = ()
    completeness: str = "insufficient"
    diagnostics: Mapping[str, Any] = field(default_factory=dict)
    input_hash: str = ""
    policy: ResolvedPolicy | None = None
    snapshot: Snapshot | None = None
    schema_version: str = DELIBERATION_DECISIONS_VERSION

    def claim_by_id(self, claim_id: str) -> Claim | None:
        for item in self.claims:
            if item.id == claim_id:
                return item
        return None

    def conclusion_by_id(self, conclusion_id: str) -> Conclusion | None:
        for item in self.conclusions:
            if item.id == conclusion_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "input_hash": self.input_hash,
            "matters": [item.to_dict() for item in self.matters],
            "claims": [item.to_dict() for item in self.claims],
            "options": [item.to_dict() for item in self.options],
            "observations": [item.to_dict() for item in self.observations],
            "conclusions": [item.to_dict() for item in self.conclusions],
            "groups": [item.to_dict() for item in self.groups],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "dissent": [item.to_dict() for item in self.dissent],
            "questions": [item.to_dict() for item in self.questions],
            "pending": [item.to_dict() for item in self.pending],
            "unassigned": list(self.unassigned),
            "unmentioned_by_analyst": list(self.unmentioned_by_analyst),
            "coverage": dict(self.coverage),
            "missing": list(self.missing),
            "completeness": self.completeness,
            "diagnostics": dict(self.diagnostics),
        }


@dataclass(frozen=True)
class Report:
    profile: Any
    completeness: str
    evidence_scope: str
    matters: tuple[Matter, ...] = ()
    groups: tuple[DisplayGroup, ...] = ()
    pending: tuple[Pending, ...] = ()
    unassigned: tuple[str, ...] = ()
    unmentioned_by_analyst: tuple[str, ...] = ()
    coverage: Mapping[str, Any] = field(default_factory=dict)
    missing: tuple[Any, ...] = ()
    conclusions: tuple[Conclusion, ...] = ()
    options: tuple[Option, ...] = ()
    conflicts: tuple[Conflict, ...] = ()
    dissent: tuple[Dissent, ...] = ()
    questions: tuple[Question, ...] = ()
    recommendation: Any = None
    workflow_id: str | None = None
    workflow_status: str | None = None
    manifest_ref: str | None = None
    trace_ref: str | None = None
    attribution_ref: str | None = None
    accounting_status: Any = None
    schema_version: str = DELIBERATION_REPORT_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "workflow_id": self.workflow_id,
            "workflow_status": self.workflow_status,
            "completeness": self.completeness,
            "profile": self.profile,
            "manifest_ref": self.manifest_ref,
            "matters": [item.to_dict() for item in self.matters],
            "groups": [item.to_dict() for item in self.groups],
            "pending": [item.to_dict() for item in self.pending],
            "unassigned": list(self.unassigned),
            "unmentioned_by_analyst": list(self.unmentioned_by_analyst),
            "evidence_scope": self.evidence_scope,
            "coverage": dict(self.coverage),
            "missing": list(self.missing),
            "conclusions": [item.to_dict() for item in self.conclusions],
            "options": [item.to_dict() for item in self.options],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "dissent": [item.to_dict() for item in self.dissent],
            "questions": [item.to_dict() for item in self.questions],
            "recommendation": self.recommendation,
            "trace_ref": self.trace_ref,
            "attribution_ref": self.attribution_ref,
            "accounting_status": self.accounting_status,
        }


@dataclass(frozen=True)
class RequiredCheck:
    check_id: str
    required: bool = True
    target_claim_id: str | None = None
    target_assertion_id: str | None = None
    predicate: str | None = None
    checker_version: str | None = None
    assertion_key: AssertionKey | None = None
    criterion_id: str | None = None
    reason: str | None = None
    raw: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "required": self.required,
            "target_claim_id": self.target_claim_id,
            "target_assertion_id": self.target_assertion_id,
            "predicate": self.predicate,
            "checker_version": self.checker_version,
            "assertion_key": (
                self.assertion_key.to_dict() if self.assertion_key is not None else None
            ),
            "criterion_id": self.criterion_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AnalystPlan:
    planned: bool = False
    status: str = "not_run"
    reason: str | None = None
    coverage: Any = field(default_factory=dict)
    skip_allowed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "planned": self.planned,
            "status": self.status,
            "reason": self.reason,
            "coverage": self.coverage,
            "skip_allowed": self.skip_allowed,
        }


@dataclass(frozen=True)
class ReplayBundle:
    snapshot: Snapshot
    policy: ResolvedPolicy
    schema_version: str = DELIBERATION_BUNDLE_VERSION
    expected_participants: tuple[Participant, ...] | None = None
    required_checks: tuple[RequiredCheck, ...] = ()
    analyst: AnalystPlan = field(default_factory=AnalystPlan)
    passes: tuple[RawOpinion, ...] = ()
    observations: tuple[Observation, ...] = ()
    analysis: AnalysisOutput | None = None
    stop_reason: str | None = None
    omissions: tuple[Any, ...] = ()
    versions: Mapping[str, str] = field(default_factory=dict)
    host_groups: tuple[AnalysisGroup, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "snapshot": self.snapshot.to_dict(),
            "expected_participants": (
                [item.to_dict() for item in self.expected_participants]
                if self.expected_participants is not None
                else None
            ),
            "required_checks": [item.to_dict() for item in self.required_checks],
            "analyst": self.analyst.to_dict(),
            "passes": [item.to_dict() for item in self.passes],
            "observations": [item.to_dict() for item in self.observations],
            "analysis": self.analysis.to_dict() if self.analysis is not None else None,
            "stop_reason": self.stop_reason,
            "omissions": list(self.omissions),
            "versions": dict(self.versions),
        }


__all__ = [
    "AnalysisChallenge",
    "AnalysisComparison",
    "AnalysisConflict",
    "AnalysisGroup",
    "AnalysisLink",
    "AnalysisOutput",
    "AnalystPlan",
    "Assertion",
    "AssertionEvidence",
    "AssertionKey",
    "AssertionView",
    "CheckSpec",
    "Claim",
    "Conclusion",
    "Conflict",
    "ConflictSide",
    "Criterion",
    "DecisionSet",
    "Dissent",
    "DisplayGroup",
    "Limits",
    "Matter",
    "MatterPosition",
    "ObjectRef",
    "Observation",
    "Option",
    "Participant",
    "Pending",
    "Question",
    "RawOpinion",
    "ReplayBundle",
    "Report",
    "RequiredCheck",
    "Snapshot",
    "Source",
    "DELIBERATION_ANALYSIS_VERSION",
    "DELIBERATION_BUNDLE_VERSION",
    "DELIBERATION_DECISIONS_VERSION",
    "DELIBERATION_EVENT_VERSION",
    "DELIBERATION_PASS_VERSION",
    "DELIBERATION_REPORT_VERSION",
    "PASS_STATUSES",
    "SOURCE_TIERS",
    "OBSERVATION_STATUSES",
    "OBSERVATION_RELATIONS",
    "OBSERVATION_STRENGTHS",
    "CLAIM_TYPES",
    "STANCES",
    "DISPLAY_STATUSES",
    "MATTER_KINDS",
    "CONFLICT_KINDS",
    "CONFLICT_ORIGINS",
    "CONFLICT_VALIDATIONS",
    "CONFLICT_STATUSES",
    "QUESTION_ORIGINS",
    "PARTICIPANT_STAGES",
    "ANALYST_STATUSES",
    "VERIFICATION_VALUES",
    "ASSERTION_EXPECTATIONS",
    "ASSERTION_ROLES",
]
