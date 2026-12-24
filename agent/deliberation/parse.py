"""Strict parsing and serialization for core deliberation contracts.

Parsing rejects unknown fields, duplicate JSON keys (at the JSON layer),
non-finite numbers and invalid enums.  Optional fields may be omitted on input
and are always emitted explicitly on output.
"""
from __future__ import annotations

from typing import Any, Mapping

from agent.deliberation.canonical import normalize_condition, normalize_text
from agent.deliberation.models import (
    AnalysisChallenge,
    AnalysisComparison,
    AnalysisConflict,
    AnalysisGroup,
    AnalysisLink,
    AnalysisOutput,
    AnalystPlan,
    Assertion,
    AssertionKey,
    CheckSpec,
    Claim,
    Criterion,
    Limits,
    ObjectRef,
    Observation,
    Option,
    Participant,
    RawOpinion,
    ReplayBundle,
    RequiredCheck,
    Snapshot,
    Source,
    DELIBERATION_ANALYSIS_VERSION,
    DELIBERATION_BUNDLE_VERSION,
    ANALYST_STATUSES,
    ASSERTION_EXPECTATIONS,
    ASSERTION_ROLES,
    CLAIM_TYPES,
    CONFLICT_KINDS,
    OBSERVATION_RELATIONS,
    OBSERVATION_STATUSES,
    OBSERVATION_STRENGTHS,
    PARTICIPANT_STAGES,
    PASS_STATUSES,
    SOURCE_TIERS,
    STANCES,
)
from agent.deliberation.policy import parse_resolved_policy
from agent.deliberation.parsing import (
    SchemaError,
    expect_bool,
    expect_enum,
    expect_float,
    expect_int,
    expect_json,
    expect_list,
    expect_mapping,
    expect_optional_float,
    expect_optional_int,
    expect_optional_json,
    expect_optional_str,
    expect_str,
    expect_str_list,
)

_BUNDLE_VERSIONS = {
    DELIBERATION_BUNDLE_VERSION,
    "deliberation.replay.v1",
    "deliberation.bundle.v1",
}


def parse_limits(raw: Any, path: str = "limits") -> Limits:
    if raw is None:
        return Limits()
    data = expect_mapping(
        raw,
        path,
        allowed={"max_tokens", "max_time_s", "max_calls", "per_call_output_tokens"},
    )
    return Limits(
        max_tokens=expect_optional_int(data.get("max_tokens"), f"{path}.max_tokens", minimum=1),
        max_time_s=expect_optional_float(
            data.get("max_time_s"), f"{path}.max_time_s", exclusive_minimum=0.0
        ),
        max_calls=expect_optional_int(data.get("max_calls"), f"{path}.max_calls", minimum=1),
        per_call_output_tokens=expect_optional_int(
            data.get("per_call_output_tokens"),
            f"{path}.per_call_output_tokens",
            minimum=1,
        ),
    )


def parse_participant(raw: Any, path: str = "participant") -> Participant:
    if isinstance(raw, str):
        return Participant(id=raw)
    data = expect_mapping(
        raw,
        path,
        allowed={
            "id", "participant_id", "role", "stage", "model_key", "provider",
            "model", "family", "focus", "prompt_id", "prompt_version",
            "schema_id", "capabilities", "weight", "limits",
        },
    )
    ident = data.get("id", data.get("participant_id"))
    if ident is None:
        raise SchemaError(path, "missing required field 'id'")
    if "id" in data and "participant_id" in data and data["id"] != data["participant_id"]:
        raise SchemaError(path, "id and participant_id disagree")
    weight = data.get("weight")
    if weight is not None:
        weight = expect_float(weight, f"{path}.weight", minimum=0.5, maximum=2.0)
    return Participant(
        id=expect_str(ident, f"{path}.id", non_empty=True),
        role=expect_str(data.get("role", ""), f"{path}.role"),
        stage=expect_enum(data.get("stage", "independent"), f"{path}.stage", PARTICIPANT_STAGES),
        model_key=expect_str(data.get("model_key", ""), f"{path}.model_key"),
        provider=expect_str(data.get("provider", ""), f"{path}.provider"),
        model=expect_str(data.get("model", ""), f"{path}.model"),
        family=expect_optional_str(data.get("family"), f"{path}.family"),
        focus=expect_str_list(data.get("focus"), f"{path}.focus"),
        prompt_id=expect_optional_str(data.get("prompt_id"), f"{path}.prompt_id"),
        prompt_version=expect_optional_str(data.get("prompt_version"), f"{path}.prompt_version"),
        schema_id=expect_optional_str(data.get("schema_id"), f"{path}.schema_id"),
        capabilities=expect_str_list(data.get("capabilities"), f"{path}.capabilities"),
        weight=weight,
        limits=parse_limits(data.get("limits"), f"{path}.limits"),
    )


def parse_object_ref(raw: Any, path: str = "object_ref") -> ObjectRef:
    if not isinstance(raw, Mapping):
        raise SchemaError(path, "must be an object")
    data = dict(raw)
    # ObjectRef identity fields may carry profile-specific extras only in extension.
    allowed = {"object_id", "kind", "revision", "locator", "span", "digest", "extension"}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise SchemaError(path, f"unknown field(s): {', '.join(unknown)}")
    return ObjectRef(
        object_id=expect_str(data.get("object_id"), f"{path}.object_id", non_empty=True),
        kind=expect_str(data.get("kind"), f"{path}.kind", non_empty=True),
        revision=expect_optional_str(data.get("revision"), f"{path}.revision"),
        locator=expect_optional_json(data.get("locator"), f"{path}.locator"),
        span=expect_optional_json(data.get("span"), f"{path}.span"),
        digest=expect_optional_str(data.get("digest"), f"{path}.digest"),
        extension=expect_optional_json(data.get("extension"), f"{path}.extension"),
    )


def parse_criterion(raw: Any, path: str = "criterion") -> Criterion:
    if isinstance(raw, str):
        return Criterion(id=raw, text=raw)
    data = expect_mapping(
        raw,
        path,
        allowed={"id", "text", "priority", "check_id", "revision", "extension"},
        required={"id", "text"},
    )
    return Criterion(
        id=expect_str(data["id"], f"{path}.id", non_empty=True),
        text=expect_str(data["text"], f"{path}.text"),
        priority=expect_enum(data.get("priority", "soft"), f"{path}.priority", ("hard", "soft")),
        check_id=expect_optional_str(data.get("check_id"), f"{path}.check_id"),
        revision=expect_optional_str(data.get("revision"), f"{path}.revision"),
        extension=expect_optional_json(data.get("extension"), f"{path}.extension"),
    )


def parse_snapshot(raw: Any, path: str = "snapshot") -> Snapshot:
    if isinstance(raw, Snapshot):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "snapshot_id", "input_hash", "subject_id", "revision", "scope",
            "objects", "criteria", "constraints", "assumptions", "redactions",
            "omitted", "evidence_scope", "created_at", "questions", "extension",
        },
        required={"snapshot_id", "input_hash", "subject_id", "objects", "criteria",
                  "evidence_scope"},
    )
    objects_raw = expect_list(data["objects"], f"{path}.objects")
    objects = tuple(
        parse_object_ref(item, f"{path}.objects[{index}]")
        for index, item in enumerate(objects_raw)
    )
    seen_objects: set[tuple[str, str | None]] = set()
    for item in objects:
        key = (item.object_id, item.revision)
        if key in seen_objects:
            raise SchemaError(
                f"{path}.objects",
                f"duplicate object identity {item.object_id!r}@{item.revision!r}",
            )
        seen_objects.add(key)
    criteria_raw = expect_list(data["criteria"], f"{path}.criteria")
    criteria = tuple(
        parse_criterion(item, f"{path}.criteria[{index}]")
        for index, item in enumerate(criteria_raw)
    )
    criterion_ids: set[str] = set()
    for item in criteria:
        if item.id in criterion_ids:
            raise SchemaError(f"{path}.criteria", f"duplicate criterion id {item.id!r}")
        criterion_ids.add(item.id)
    return Snapshot(
        snapshot_id=expect_str(data["snapshot_id"], f"{path}.snapshot_id", non_empty=True),
        input_hash=expect_str(data["input_hash"], f"{path}.input_hash", non_empty=True),
        subject_id=expect_str(data["subject_id"], f"{path}.subject_id", non_empty=True),
        revision=expect_optional_str(data.get("revision"), f"{path}.revision"),
        scope=tuple(expect_json(item, f"{path}.scope[{i}]") for i, item in enumerate(expect_list(data.get("scope", []), f"{path}.scope"))),
        objects=objects,
        criteria=criteria,
        constraints=tuple(
            expect_json(item, f"{path}.constraints[{i}]")
            for i, item in enumerate(expect_list(data.get("constraints", []), f"{path}.constraints"))
        ),
        assumptions=tuple(
            expect_json(item, f"{path}.assumptions[{i}]")
            for i, item in enumerate(expect_list(data.get("assumptions", []), f"{path}.assumptions"))
        ),
        redactions=tuple(
            expect_json(item, f"{path}.redactions[{i}]")
            for i, item in enumerate(expect_list(data.get("redactions", []), f"{path}.redactions"))
        ),
        omitted=tuple(
            expect_json(item, f"{path}.omitted[{i}]")
            for i, item in enumerate(expect_list(data.get("omitted", []), f"{path}.omitted"))
        ),
        evidence_scope=expect_str(data["evidence_scope"], f"{path}.evidence_scope"),
        created_at=expect_str(data.get("created_at", ""), f"{path}.created_at"),
        questions=tuple(
            expect_json(item, f"{path}.questions[{i}]")
            for i, item in enumerate(expect_list(data.get("questions", []), f"{path}.questions"))
        ),
        extension=expect_optional_json(data.get("extension"), f"{path}.extension"),
    )


def parse_source(raw: Any, path: str = "source") -> Source:
    if isinstance(raw, Source):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "participant_id", "node_id", "run_id", "provider", "model", "family",
            "raw_ref", "pointer",
        },
        required={"participant_id"},
    )
    return Source(
        participant_id=expect_str(data["participant_id"], f"{path}.participant_id", non_empty=True),
        node_id=expect_optional_str(data.get("node_id"), f"{path}.node_id"),
        run_id=expect_optional_str(data.get("run_id"), f"{path}.run_id"),
        provider=expect_optional_str(data.get("provider"), f"{path}.provider"),
        model=expect_optional_str(data.get("model"), f"{path}.model"),
        family=expect_optional_str(data.get("family"), f"{path}.family"),
        raw_ref=expect_optional_str(data.get("raw_ref"), f"{path}.raw_ref"),
        pointer=expect_optional_str(data.get("pointer"), f"{path}.pointer"),
    )


def parse_raw_opinion(raw: Any, path: str = "pass") -> RawOpinion:
    if isinstance(raw, RawOpinion):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "source", "status", "stop_reason", "output", "raw_output", "raw_text",
            "output_hash", "schema_id", "received_at", "raw_ref", "transcript_ref",
            "trace_ref", "parse_errors", "omissions",
        },
        required={"source"},
    )
    if "output" in data and ("raw_output" in data or "raw_text" in data):
        raise SchemaError(path, "specify only one of output/raw_output/raw_text")
    output = data.get("output")
    if output is None and "raw_output" in data:
        output = data.get("raw_output")
    if output is None and "raw_text" in data:
        output = data.get("raw_text")
    # Validate arbitrary JSON payload but keep strings as strings.
    expect_json(output, f"{path}.output")
    status = expect_enum(data.get("status", "completed"), f"{path}.status", PASS_STATUSES)
    return RawOpinion(
        source=parse_source(data["source"], f"{path}.source"),
        status=status,
        stop_reason=expect_optional_str(data.get("stop_reason"), f"{path}.stop_reason"),
        output=output,
        output_hash=expect_optional_str(data.get("output_hash"), f"{path}.output_hash"),
        schema_id=expect_optional_str(data.get("schema_id"), f"{path}.schema_id"),
        received_at=expect_str(data.get("received_at", ""), f"{path}.received_at"),
        raw_ref=expect_optional_str(data.get("raw_ref"), f"{path}.raw_ref"),
        transcript_ref=expect_optional_str(data.get("transcript_ref"), f"{path}.transcript_ref"),
        trace_ref=expect_optional_str(data.get("trace_ref"), f"{path}.trace_ref"),
        parse_errors=tuple(
            expect_json(item, f"{path}.parse_errors[{i}]")
            for i, item in enumerate(expect_list(data.get("parse_errors", []), f"{path}.parse_errors"))
        ),
        omissions=tuple(
            expect_json(item, f"{path}.omissions[{i}]")
            for i, item in enumerate(expect_list(data.get("omissions", []), f"{path}.omissions"))
        ),
    )


def parse_assertion_key(raw: Any, path: str = "assertion_key") -> AssertionKey:
    if isinstance(raw, AssertionKey):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={"criterion_id", "object_refs", "condition", "params", "scope", "predicate"},
        required={"object_refs", "predicate"},
    )
    refs_raw = data["object_refs"]
    if not isinstance(refs_raw, (list, tuple)):
        raise SchemaError(f"{path}.object_refs", "must be a list")
    refs = tuple(
        parse_object_ref(item, f"{path}.object_refs[{index}]")
        for index, item in enumerate(refs_raw)
    )
    params = data.get("params", {})
    scope = data.get("scope")
    expect_json(params, f"{path}.params")
    expect_json(scope, f"{path}.scope")
    return AssertionKey(
        criterion_id=expect_optional_str(data.get("criterion_id"), f"{path}.criterion_id"),
        object_refs=refs,
        condition=normalize_condition(data.get("condition")),
        params=params,
        scope=scope,
        predicate=expect_str(data["predicate"], f"{path}.predicate", non_empty=True),
    )


def parse_assertion(raw: Any, path: str = "assertion") -> Assertion:
    if isinstance(raw, Assertion):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "assertion_id", "assertion_key", "expected", "role", "raw_span",
            "validation", "gap_reasons", "extension", "admitted_check_id",
            "admitted_checker_version",
        },
        required={"assertion_id", "assertion_key"},
    )
    return Assertion(
        assertion_id=expect_str(data["assertion_id"], f"{path}.assertion_id", non_empty=True),
        assertion_key=parse_assertion_key(data["assertion_key"], f"{path}.assertion_key"),
        expected=expect_enum(data.get("expected", "holds"), f"{path}.expected", ASSERTION_EXPECTATIONS),
        role=expect_enum(data.get("role", "finding"), f"{path}.role", ASSERTION_ROLES),
        raw_span=expect_optional_json(data.get("raw_span"), f"{path}.raw_span"),
        validation=expect_enum(
            data.get("validation", "valid"),
            f"{path}.validation",
            ("valid", "assertion_invalid"),
        ),
        gap_reasons=expect_str_list(data.get("gap_reasons"), f"{path}.gap_reasons"),
        extension=expect_optional_json(data.get("extension"), f"{path}.extension"),
        admitted_check_id=expect_optional_str(
            data.get("admitted_check_id"), f"{path}.admitted_check_id"
        ),
        admitted_checker_version=expect_optional_str(
            data.get("admitted_checker_version"), f"{path}.admitted_checker_version"
        ),
    )


def parse_claim(
    raw: Any,
    path: str = "claim",
    *,
    source: Source | None = None,
) -> Claim:
    if isinstance(raw, Claim):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "id", "local_id", "object_refs", "claim_type", "category",
            "criterion_ids", "condition", "mechanism", "effect", "statement",
            "target_id", "stance", "assertions", "source_claim_id", "anchor_key",
            "rationale", "impact", "confidence", "evidence_requests", "reproduction",
            "suggested_checks", "suggestion", "source", "extension",
            "validation_gaps", "raw_ref", "raw_pointer",
        },
    )
    ident = data.get("id", data.get("local_id"))
    if ident is None:
        raise SchemaError(path, "missing required field 'id'")
    refs_raw = data.get("object_refs", [])
    refs = tuple(
        parse_object_ref(item, f"{path}.object_refs[{index}]")
        for index, item in enumerate(expect_list(refs_raw, f"{path}.object_refs"))
    )
    assertions_raw = data.get("assertions", [])
    assertions = tuple(
        parse_assertion(item, f"{path}.assertions[{index}]")
        for index, item in enumerate(expect_list(assertions_raw, f"{path}.assertions"))
    )
    confidence = data.get("confidence")
    if confidence is not None:
        confidence = expect_float(confidence, f"{path}.confidence", minimum=0.0, maximum=1.0)
    raw_source = data.get("source")
    resolved_source = (
        parse_source(raw_source, f"{path}.source")
        if raw_source is not None
        else (source or Source(participant_id=""))
    )
    statement = expect_str(data.get("statement", ""), f"{path}.statement")
    return Claim(
        id=expect_str(ident, f"{path}.id", non_empty=True),
        identifier=expect_str(data.get("local_id", ident), f"{path}.local_id", non_empty=True),
        object_refs=refs,
        claim_type=expect_enum(data.get("claim_type", "fact"), f"{path}.claim_type", CLAIM_TYPES),
        category=expect_str(data.get("category", ""), f"{path}.category"),
        criterion_ids=expect_str_list(data.get("criterion_ids"), f"{path}.criterion_ids"),
        condition=normalize_condition(data.get("condition")),
        mechanism=expect_optional_json(data.get("mechanism"), f"{path}.mechanism"),
        effect=expect_optional_json(data.get("effect"), f"{path}.effect"),
        statement=normalize_text(statement),
        target_id=expect_optional_str(data.get("target_id"), f"{path}.target_id"),
        stance=expect_enum(data.get("stance", "affirm"), f"{path}.stance", STANCES),
        assertions=assertions,
        source_claim_id=expect_str(
            data.get("source_claim_id", ident), f"{path}.source_claim_id", non_empty=True
        ),
        anchor_key=expect_optional_str(data.get("anchor_key"), f"{path}.anchor_key"),
        rationale=tuple(
            expect_json(item, f"{path}.rationale[{i}]")
            for i, item in enumerate(expect_list(data.get("rationale", []), f"{path}.rationale"))
        ),
        impact=expect_optional_str(data.get("impact"), f"{path}.impact"),
        confidence=confidence,
        evidence_requests=tuple(
            expect_json(item, f"{path}.evidence_requests[{i}]")
            for i, item in enumerate(
                expect_list(data.get("evidence_requests", []), f"{path}.evidence_requests")
            )
        ),
        reproduction=expect_optional_json(data.get("reproduction"), f"{path}.reproduction"),
        suggested_checks=tuple(
            expect_json(item, f"{path}.suggested_checks[{i}]")
            for i, item in enumerate(
                expect_list(data.get("suggested_checks", []), f"{path}.suggested_checks")
            )
        ),
        suggestion=expect_optional_json(data.get("suggestion"), f"{path}.suggestion"),
        source=resolved_source,
        extension=expect_optional_json(data.get("extension", {}), f"{path}.extension") or {},
        validation_gaps=expect_str_list(
            data.get("validation_gaps"), f"{path}.validation_gaps"
        ),
        raw_ref=expect_optional_str(data.get("raw_ref"), f"{path}.raw_ref"),
        raw_pointer=expect_optional_str(data.get("raw_pointer"), f"{path}.raw_pointer"),
    )


def parse_option(
    raw: Any,
    path: str = "option",
    *,
    source: Source | None = None,
) -> Option:
    if isinstance(raw, Option):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "id", "local_id", "title", "assumptions", "decisions",
            "criterion_claims", "risks", "alternatives", "source", "extension",
            "raw_ref", "raw_pointer",
        },
    )
    ident = data.get("id", data.get("local_id"))
    if ident is None:
        raise SchemaError(path, "missing required field 'id'")
    raw_source = data.get("source")
    resolved_source = (
        parse_source(raw_source, f"{path}.source")
        if raw_source is not None
        else (source or Source(participant_id=""))
    )
    return Option(
        id=expect_str(ident, f"{path}.id", non_empty=True),
        identifier=expect_str(data.get("local_id", ident), f"{path}.local_id", non_empty=True),
        title=expect_str(data.get("title", ""), f"{path}.title"),
        assumptions=tuple(
            expect_json(item, f"{path}.assumptions[{i}]")
            for i, item in enumerate(expect_list(data.get("assumptions", []), f"{path}.assumptions"))
        ),
        decisions=tuple(
            expect_json(item, f"{path}.decisions[{i}]")
            for i, item in enumerate(expect_list(data.get("decisions", []), f"{path}.decisions"))
        ),
        criterion_claims=tuple(
            expect_json(item, f"{path}.criterion_claims[{i}]")
            for i, item in enumerate(
                expect_list(data.get("criterion_claims", []), f"{path}.criterion_claims")
            )
        ),
        risks=tuple(
            expect_json(item, f"{path}.risks[{i}]")
            for i, item in enumerate(expect_list(data.get("risks", []), f"{path}.risks"))
        ),
        alternatives=tuple(
            expect_json(item, f"{path}.alternatives[{i}]")
            for i, item in enumerate(
                expect_list(data.get("alternatives", []), f"{path}.alternatives")
            )
        ),
        source=resolved_source,
        extension=expect_optional_json(data.get("extension", {}), f"{path}.extension") or {},
        raw_ref=expect_optional_str(data.get("raw_ref"), f"{path}.raw_ref"),
        raw_pointer=expect_optional_str(data.get("raw_pointer"), f"{path}.raw_pointer"),
    )


def parse_check_spec(raw: Any, path: str = "check_spec") -> CheckSpec:
    if isinstance(raw, CheckSpec):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "query_id", "target_claim_id", "target_assertion_id", "assertion_key",
            "check_id", "checker_version", "input_hash", "params", "scope",
        },
        required={
            "query_id", "target_claim_id", "target_assertion_id", "assertion_key",
            "check_id", "checker_version", "input_hash", "params", "scope",
        },
    )
    return CheckSpec(
        query_id=expect_str(data["query_id"], f"{path}.query_id", non_empty=True),
        target_claim_id=expect_str(
            data["target_claim_id"], f"{path}.target_claim_id", non_empty=True
        ),
        target_assertion_id=expect_str(
            data["target_assertion_id"], f"{path}.target_assertion_id", non_empty=True
        ),
        assertion_key=parse_assertion_key(data["assertion_key"], f"{path}.assertion_key"),
        check_id=expect_str(data["check_id"], f"{path}.check_id", non_empty=True),
        checker_version=expect_str(
            data["checker_version"], f"{path}.checker_version", non_empty=True
        ),
        input_hash=expect_str(data["input_hash"], f"{path}.input_hash", non_empty=True),
        params=expect_json(data["params"], f"{path}.params"),
        scope=expect_json(data["scope"], f"{path}.scope"),
    )


def parse_observation(raw: Any, path: str = "observation") -> Observation:
    if isinstance(raw, Observation):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "id", "query_id", "object_ref", "check_id", "checker_version",
            "input_hash", "target_claim_id", "target_assertion_id",
            "assertion_key", "scope", "params", "result", "source_tier",
            "status", "relation", "strength", "excerpt_ref", "excerpt_hash",
            "result_ref", "observed_at", "reason", "issuer", "excerpt",
        },
        required={
            "id", "query_id", "object_ref", "check_id", "checker_version",
            "input_hash", "scope", "params", "result", "source_tier", "status",
            "relation", "strength",
        },
    )
    assertion_key = data.get("assertion_key")
    if assertion_key is not None:
        assertion_key = parse_assertion_key(assertion_key, f"{path}.assertion_key")
    return Observation(
        id=expect_str(data["id"], f"{path}.id", non_empty=True),
        query_id=expect_str(data["query_id"], f"{path}.query_id", non_empty=True),
        object_ref=parse_object_ref(data["object_ref"], f"{path}.object_ref"),
        check_id=expect_str(data["check_id"], f"{path}.check_id", non_empty=True),
        checker_version=expect_str(
            data["checker_version"], f"{path}.checker_version", non_empty=True
        ),
        input_hash=expect_str(data["input_hash"], f"{path}.input_hash", non_empty=True),
        target_claim_id=expect_optional_str(
            data.get("target_claim_id"), f"{path}.target_claim_id"
        ),
        target_assertion_id=expect_optional_str(
            data.get("target_assertion_id"), f"{path}.target_assertion_id"
        ),
        assertion_key=assertion_key,
        scope=expect_json(data["scope"], f"{path}.scope"),
        params=expect_json(data["params"], f"{path}.params"),
        result=expect_json(data["result"], f"{path}.result"),
        source_tier=expect_enum(data["source_tier"], f"{path}.source_tier", SOURCE_TIERS),
        status=expect_enum(data["status"], f"{path}.status", OBSERVATION_STATUSES),
        relation=expect_enum(data["relation"], f"{path}.relation", OBSERVATION_RELATIONS),
        strength=expect_enum(data["strength"], f"{path}.strength", OBSERVATION_STRENGTHS),
        excerpt_ref=expect_optional_str(data.get("excerpt_ref"), f"{path}.excerpt_ref"),
        excerpt_hash=expect_optional_str(data.get("excerpt_hash"), f"{path}.excerpt_hash"),
        result_ref=expect_optional_str(data.get("result_ref"), f"{path}.result_ref"),
        observed_at=expect_str(data.get("observed_at", ""), f"{path}.observed_at"),
        reason=expect_str(data.get("reason", ""), f"{path}.reason"),
        issuer=expect_optional_str(data.get("issuer"), f"{path}.issuer"),
        excerpt=expect_optional_str(data.get("excerpt"), f"{path}.excerpt"),
    )


def parse_analysis_output(raw: Any, path: str = "analysis") -> AnalysisOutput | None:
    if raw is None:
        return None
    if isinstance(raw, AnalysisOutput):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "schema_version", "groups", "links", "conflicts", "challenges",
            "comparisons", "proposed_choice", "open_questions", "omitted_ids",
        },
    )
    version = data.get("schema_version", DELIBERATION_ANALYSIS_VERSION)
    if version != DELIBERATION_ANALYSIS_VERSION:
        raise SchemaError(
            f"{path}.schema_version",
            f"unsupported analysis schema {version!r}; expected {DELIBERATION_ANALYSIS_VERSION!r}",
        )
    groups: list[AnalysisGroup] = []
    for index, item in enumerate(expect_list(data.get("groups", []), f"{path}.groups")):
        group_path = f"{path}.groups[{index}]"
        group_data = expect_mapping(
            item,
            group_path,
            allowed={
                "members", "relation", "basis_ids", "rationale", "display_only",
                "origin",
            },
            required={"members"},
        )
        origin = expect_str(group_data.get("origin", "analyst"), f"{group_path}.origin")
        if origin != "analyst":
            # Analysis output comes from the untrusted analyst lane; host-only
            # groups must use the separate top-level host_groups channel.
            raise SchemaError(f"{group_path}.origin", "must be analyst")
        groups.append(
            AnalysisGroup(
                members=expect_str_list(group_data["members"], f"{group_path}.members"),
                relation=expect_enum(
                    group_data.get("relation", "related"),
                    f"{group_path}.relation",
                    ("same_cause", "same_issue", "same_mechanism", "related", "other"),
                ),
                basis_ids=expect_str_list(group_data.get("basis_ids"), f"{group_path}.basis_ids"),
                rationale=expect_str(group_data.get("rationale", ""), f"{group_path}.rationale"),
                display_only=expect_bool(
                    group_data.get("display_only", True), f"{group_path}.display_only"
                ),
                origin=origin,
            )
        )
    links: list[AnalysisLink] = []
    for index, item in enumerate(expect_list(data.get("links", []), f"{path}.links")):
        link_path = f"{path}.links[{index}]"
        link_data = expect_mapping(
            item,
            link_path,
            allowed={
                "left", "right", "relation", "common_mechanism", "basis_ids",
                "reason",
            },
            required={"left", "right", "relation"},
        )
        raw_link_relation = link_data["relation"]
        if isinstance(raw_link_relation, str):
            # Safe canonical aliases for relations used by the group enum but
            # not by the narrower link enum; real models occasionally conflate
            # them.  Only canonical enum values survive parsing.
            raw_link_relation = {
                "same_issue": "related",
                "same_mechanism": "same_cause",
            }.get(raw_link_relation, raw_link_relation)
        links.append(
            AnalysisLink(
                left=expect_str(link_data["left"], f"{link_path}.left", non_empty=True),
                right=expect_str(link_data["right"], f"{link_path}.right", non_empty=True),
                relation=expect_enum(
                    raw_link_relation,
                    f"{link_path}.relation",
                    ("same_cause", "related", "contradicts", "independent"),
                ),
                common_mechanism=expect_optional_str(
                    link_data.get("common_mechanism"), f"{link_path}.common_mechanism"
                ),
                basis_ids=expect_str_list(link_data.get("basis_ids"), f"{link_path}.basis_ids"),
                reason=expect_str(link_data.get("reason", ""), f"{link_path}.reason"),
            )
        )
    conflicts: list[AnalysisConflict] = []
    for index, item in enumerate(expect_list(data.get("conflicts", []), f"{path}.conflicts")):
        conflict_path = f"{path}.conflicts[{index}]"
        conflict_data = expect_mapping(
            item,
            conflict_path,
            allowed={"kind", "sides", "basis_ids", "rationale", "target_ref"},
            required={"kind", "sides"},
        )
        kind = expect_str(conflict_data["kind"], f"{conflict_path}.kind")
        kind = {"scope_conflict": "scope", "fact_conflict": "fact"}.get(kind, kind)
        if kind not in CONFLICT_KINDS:
            raise SchemaError(f"{conflict_path}.kind", f"unknown conflict kind {kind!r}")
        conflicts.append(
            AnalysisConflict(
                kind=kind,
                sides=tuple(
                    expect_json(item, f"{conflict_path}.sides[{i}]")
                    for i, item in enumerate(
                        expect_list(conflict_data["sides"], f"{conflict_path}.sides")
                    )
                ),
                basis_ids=expect_str_list(
                    conflict_data.get("basis_ids"), f"{conflict_path}.basis_ids"
                ),
                rationale=expect_str(conflict_data.get("rationale", ""), f"{conflict_path}.rationale"),
                target_ref=expect_optional_str(
                    conflict_data.get("target_ref"), f"{conflict_path}.target_ref"
                ),
            )
        )
    challenges: list[AnalysisChallenge] = []
    for index, item in enumerate(
        expect_list(data.get("challenges", []), f"{path}.challenges")
    ):
        challenge_path = f"{path}.challenges[{index}]"
        challenge_data = expect_mapping(
            item,
            challenge_path,
            allowed={
                "target_id", "condition", "statement", "evidence_requests", "test",
            },
            required={"target_id", "condition", "statement"},
        )
        challenges.append(
            AnalysisChallenge(
                target_id=expect_str(
                    challenge_data["target_id"], f"{challenge_path}.target_id", non_empty=True
                ),
                condition=expect_str(challenge_data["condition"], f"{challenge_path}.condition"),
                statement=expect_str(challenge_data["statement"], f"{challenge_path}.statement"),
                evidence_requests=tuple(
                    expect_json(item, f"{challenge_path}.evidence_requests[{i}]")
                    for i, item in enumerate(
                        expect_list(
                            challenge_data.get("evidence_requests", []),
                            f"{challenge_path}.evidence_requests",
                        )
                    )
                ),
                test=expect_optional_json(challenge_data.get("test"), f"{challenge_path}.test"),
            )
        )
    comparisons: list[AnalysisComparison] = []
    for index, item in enumerate(
        expect_list(data.get("comparisons", []), f"{path}.comparisons")
    ):
        comparison_path = f"{path}.comparisons[{index}]"
        comparison_data = expect_mapping(
            item,
            comparison_path,
            allowed={
                "option_id", "criterion_id", "claim_ids", "assessment",
                "assumptions",
            },
            required={"option_id", "criterion_id"},
        )
        comparisons.append(
            AnalysisComparison(
                option_id=expect_str(
                    comparison_data["option_id"], f"{comparison_path}.option_id", non_empty=True
                ),
                criterion_id=expect_str(
                    comparison_data["criterion_id"],
                    f"{comparison_path}.criterion_id",
                    non_empty=True,
                ),
                claim_ids=expect_str_list(
                    comparison_data.get("claim_ids"), f"{comparison_path}.claim_ids"
                ),
                assessment=expect_str(
                    comparison_data.get("assessment", ""), f"{comparison_path}.assessment"
                ),
                assumptions=tuple(
                    expect_json(item, f"{comparison_path}.assumptions[{i}]")
                    for i, item in enumerate(
                        expect_list(
                            comparison_data.get("assumptions", []),
                            f"{comparison_path}.assumptions",
                        )
                    )
                ),
            )
        )
    return AnalysisOutput(
        schema_version=version,
        groups=tuple(groups),
        links=tuple(links),
        conflicts=tuple(conflicts),
        challenges=tuple(challenges),
        comparisons=tuple(comparisons),
        proposed_choice=expect_optional_json(data.get("proposed_choice"), f"{path}.proposed_choice"),
        open_questions=tuple(
            expect_json(item, f"{path}.open_questions[{i}]")
            for i, item in enumerate(
                expect_list(data.get("open_questions", []), f"{path}.open_questions")
            )
        ),
        omitted_ids=expect_str_list(data.get("omitted_ids"), f"{path}.omitted_ids"),
    )


def parse_required_check(raw: Any, path: str = "required_check") -> RequiredCheck:
    if isinstance(raw, RequiredCheck):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "check_id", "required", "target_claim_id", "target_assertion_id",
            "claim_id", "assertion_id", "predicate", "checker_version",
            "assertion_key", "criterion_id", "reason", "condition",
        },
        required={"check_id"},
    )
    target_claim = data.get("target_claim_id", data.get("claim_id"))
    target_assertion = data.get("target_assertion_id", data.get("assertion_id"))
    key = data.get("assertion_key")
    if key is not None:
        key = parse_assertion_key(key, f"{path}.assertion_key")
    condition = data.get("condition")
    reason = data.get("reason", condition)
    return RequiredCheck(
        check_id=expect_str(data["check_id"], f"{path}.check_id", non_empty=True),
        required=expect_bool(data.get("required", True), f"{path}.required"),
        target_claim_id=expect_optional_str(target_claim, f"{path}.target_claim_id"),
        target_assertion_id=expect_optional_str(
            target_assertion, f"{path}.target_assertion_id"
        ),
        predicate=expect_optional_str(data.get("predicate"), f"{path}.predicate"),
        checker_version=expect_optional_str(
            data.get("checker_version"), f"{path}.checker_version"
        ),
        assertion_key=key,
        criterion_id=expect_optional_str(
            data.get("criterion_id"), f"{path}.criterion_id"
        ),
        reason=expect_optional_str(reason, f"{path}.reason"),
        raw=expect_json(data, path),
    )


def parse_analyst_plan(raw: Any, path: str = "analyst") -> AnalystPlan:
    if raw is None:
        return AnalystPlan()
    if isinstance(raw, AnalystPlan):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={"planned", "status", "reason", "coverage", "skip_allowed"},
    )
    return AnalystPlan(
        planned=expect_bool(data.get("planned", False), f"{path}.planned"),
        status=expect_enum(data.get("status", "not_run"), f"{path}.status", ANALYST_STATUSES),
        reason=expect_optional_str(data.get("reason"), f"{path}.reason"),
        coverage=expect_json(data.get("coverage", {}), f"{path}.coverage"),
        skip_allowed=expect_bool(data.get("skip_allowed", False), f"{path}.skip_allowed"),
    )


def parse_replay_bundle(raw: Any, path: str = "bundle") -> ReplayBundle:
    if isinstance(raw, ReplayBundle):
        return raw
    data = expect_mapping(
        raw,
        path,
        allowed={
            "schema_version", "snapshot", "expected_participants", "required_checks",
            "analyst", "passes", "observations", "analysis", "policy",
            "stop_reason", "omissions", "versions", "host_groups",
        },
        required={"snapshot", "policy"},
    )
    version = data.get("schema_version", DELIBERATION_BUNDLE_VERSION)
    if version not in _BUNDLE_VERSIONS:
        raise SchemaError(
            f"{path}.schema_version",
            f"unsupported bundle schema {version!r}; expected {DELIBERATION_BUNDLE_VERSION!r}",
        )
    expected_raw = data.get("expected_participants")
    expected: tuple[Participant, ...] | None
    if expected_raw is None:
        expected = None
    else:
        expected = tuple(
            parse_participant(item, f"{path}.expected_participants[{index}]")
            for index, item in enumerate(
                expect_list(expected_raw, f"{path}.expected_participants")
            )
        )
    passes = tuple(
        parse_raw_opinion(item, f"{path}.passes[{index}]")
        for index, item in enumerate(expect_list(data.get("passes", []), f"{path}.passes"))
    )
    observations = tuple(
        parse_observation(item, f"{path}.observations[{index}]")
        for index, item in enumerate(
            expect_list(data.get("observations", []), f"{path}.observations")
        )
    )
    host_groups: list[AnalysisGroup] = []
    for index, item in enumerate(
        expect_list(data.get("host_groups", []), f"{path}.host_groups")
    ):
        group_path = f"{path}.host_groups[{index}]"
        group_data = expect_mapping(
            item,
            group_path,
            allowed={"members", "relation", "basis_ids", "rationale", "display_only"},
            required={"members"},
        )
        host_groups.append(
            AnalysisGroup(
                members=expect_str_list(group_data["members"], f"{group_path}.members"),
                relation=expect_enum(
                    group_data.get("relation", "related"),
                    f"{group_path}.relation",
                    ("same_cause", "same_issue", "same_mechanism", "related", "other"),
                ),
                basis_ids=expect_str_list(group_data.get("basis_ids"), f"{group_path}.basis_ids"),
                rationale=expect_str(group_data.get("rationale", ""), f"{group_path}.rationale"),
                display_only=expect_bool(
                    group_data.get("display_only", True), f"{group_path}.display_only"
                ),
                origin="host",
            )
        )
    versions_raw = expect_mapping(data.get("versions", {}), f"{path}.versions")
    versions = {
        expect_str(k, f"{path}.versions key", non_empty=True): expect_str(
            v, f"{path}.versions.{k}"
        )
        for k, v in versions_raw.items()
    }
    return ReplayBundle(
        schema_version=version,
        snapshot=parse_snapshot(data["snapshot"], f"{path}.snapshot"),
        policy=parse_resolved_policy(data["policy"], path=f"{path}.policy"),
        expected_participants=expected,
        required_checks=tuple(
            parse_required_check(item, f"{path}.required_checks[{index}]")
            for index, item in enumerate(
                expect_list(data.get("required_checks", []), f"{path}.required_checks")
            )
        ),
        analyst=parse_analyst_plan(data.get("analyst"), f"{path}.analyst"),
        passes=passes,
        observations=observations,
        analysis=parse_analysis_output(data.get("analysis"), f"{path}.analysis"),
        stop_reason=expect_optional_str(data.get("stop_reason"), f"{path}.stop_reason"),
        omissions=tuple(
            expect_json(item, f"{path}.omissions[{i}]")
            for i, item in enumerate(expect_list(data.get("omissions", []), f"{path}.omissions"))
        ),
        versions=versions,
        host_groups=tuple(host_groups),
    )


__all__ = [
    "parse_analyst_plan",
    "parse_assertion",
    "parse_assertion_key",
    "parse_analysis_output",
    "parse_check_spec",
    "parse_claim",
    "parse_criterion",
    "parse_limits",
    "parse_object_ref",
    "parse_observation",
    "parse_option",
    "parse_participant",
    "parse_raw_opinion",
    "parse_replay_bundle",
    "parse_required_check",
    "parse_snapshot",
    "parse_source",
]
