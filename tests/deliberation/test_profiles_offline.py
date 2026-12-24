from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from agent.deliberation.canonical import canonical_json, stable_claim_id, stable_option_id
from agent.deliberation.checkers import GenericEvidenceAdapter, run_generic_check
from agent.deliberation.models import CheckSpec, AssertionKey, ObjectRef
from agent.deliberation.parse import (
    parse_assertion_key,
    parse_check_spec,
    parse_replay_bundle,
    parse_snapshot,
)
from agent.deliberation.render import render
from agent.deliberation.replay import replay
from agent.deliberation_profiles.code_review.checkers import make_code_review_adapter
from agent.deliberation_profiles.code_review.grouping import suggest_groups
from agent.deliberation_profiles.generic import TextSearchScope, TextSpanReader
from agent.deliberation_profiles.loader import (
    ProfileLoadError,
    build_trusted_components,
    load_document_review_sample,
    load_profile_yaml,
)
from agent.deliberation_profiles.solution_design.checkers import (
    make_solution_design_adapter,
)
from agent.deliberation.runtime.request import InputRequest, ReadScope
from agent.deliberation.runtime.scope import DeliberationScope
from agent.config import DeliberationLimitsConfig


def _host_replay(bundle, *, profile_spec=None):
    """Replay fixtures whose observations model host-signed runtime results."""
    return replay(
        bundle,
        profile_spec=profile_spec,
        observation_provenance="host_internal",
    )


def _query(
    snapshot,
    *,
    check_id: str,
    predicate: str,
    params: dict,
    scope="app.py",
    object_id: str | None = None,
    revision: str | None = None,
    assertion_id: str = "a1",
    expected: str = "holds",
) -> CheckSpec:
    ref_obj = None
    for obj in snapshot.objects:
        if object_id is not None and obj.object_id == object_id:
            ref_obj = obj
            break
    if ref_obj is None and object_id is None:
        ref_obj = next((o for o in snapshot.objects if o.kind == "file"), None)
    if ref_obj is None and object_id is not None:
        ref_obj = ObjectRef(object_id=object_id, kind="file", revision=revision, locator=scope)
    assert ref_obj is not None
    key = parse_assertion_key(
        {
            "predicate": predicate,
            "object_refs": [ref_obj.to_dict()],
            "params": params,
            "scope": scope,
        }
    )
    return CheckSpec(
        query_id="q1",
        target_claim_id="C1",
        target_assertion_id=assertion_id,
        assertion_key=key,
        check_id=check_id,
        checker_version="1.0.0",
        input_hash=snapshot.input_hash,
        params=params,
        scope=scope,
    )


def _generic_check(check_id: str, predicate: str, params: dict, snapshot, *, text_reader=None, search_scope=None):
    q = _query(
        snapshot,
        check_id=check_id,
        predicate=predicate,
        params=params,
        scope="paragraph-1",
        object_id="paragraph:1",
        revision="r1",
    )
    return run_generic_check(
        check_id, q, snapshot, text_reader=text_reader, search_scope=search_scope
    )


def test_generic_core_checkers_require_registered_capabilities(tmp_path, builders):
    profile = build_trusted_components()
    snapshot = builders.snapshot_for(
        "document_review" if False else "code_review",
        builders.code_bundle(),
        workspace=tmp_path,
    )
    # exact_excerpt without a reader must be denied, not guessed.
    q = _query(
        snapshot,
        check_id="exact_excerpt",
        predicate="excerpt_matches",
        params={"excerpt": "def parse():"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs = run_generic_check("exact_excerpt", q, snapshot)
    assert obs.status == "denied"
    assert obs.reason == "capability_not_registered"
    assert obs.relation == "context"
    assert obs.strength == "none"

    # With a reader it can run, but the core itself never interprets spans.
    from agent.deliberation_profiles.code_review.adapter import CodeSpanReader

    obs2 = run_generic_check("exact_excerpt", q, snapshot, text_reader=CodeSpanReader())
    assert obs2.status == "ok"
    assert obs2.relation == "supports"
    assert obs2.strength == "direct"

    # scope_completeness requires search_scope.
    q2 = _query(
        snapshot,
        check_id="scope_completeness",
        predicate="scope_completeness",
        params={"reason": "complete snapshot scope"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs3 = run_generic_check("scope_completeness", q2, snapshot)
    assert obs3.status == "denied"
    assert obs3.reason == "capability_not_registered"
    from agent.deliberation_profiles.code_review.adapter import CodeSnapshotSearchScope

    obs4 = run_generic_check("scope_completeness", q2, snapshot, search_scope=CodeSnapshotSearchScope())
    assert obs4.status == "ok"
    assert obs4.relation == "supports"


def test_code_review_checkers_snapshot_quote_ast_and_imports(tmp_path, builders):
    bundle = builders.code_bundle(
        files=[
            {
                "path": "app.py",
                "old_content": "def parse():\n    return 1\n",
                "new_content": (
                    "def parse():\n"
                    "    x = missing_call()\n"
                    "    y = missing_call()\n"
                    "    return 1\n"
                ),
            }
        ],
        changed_lines={"app.py": [2, 3]},
        test_reports=[
            {
                "id": "tr-1",
                "head_sha": "head222",
                "cases": [
                    {"id": "case-1", "name": "test_contract", "status": "failed", "file": "app.py", "line": 2},
                    {"id": "case-2", "name": "test_other", "status": "passed", "file": "app.py", "line": 2},
                ],
            }
        ],
        ci_records=[
            {
                "id": "ci-1",
                "head_sha": "head222",
                "checks": [
                    {"name": "unit", "status": "failed"},
                    {"name": "lint", "status": "passed"},
                ],
            }
        ],
    )
    initial_snapshot = builders.snapshot_for("code_review", bundle, workspace=tmp_path)
    bundle["test_reports"][0]["input_hash"] = initial_snapshot.input_hash
    bundle["ci_records"][0]["input_hash"] = initial_snapshot.input_hash
    snapshot = builders.snapshot_for("code_review", bundle, workspace=tmp_path)
    assert snapshot.input_hash == initial_snapshot.input_hash
    ad = make_code_review_adapter

    # symbol_definition: missing symbol refuted; existing symbol supported.
    q_missing = _query(
        snapshot,
        check_id="symbol_definition",
        predicate="symbol_exists",
        params={"symbol": "missing_call", "file": "app.py", "side": "new"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs_missing = ad("symbol_definition")(q_missing, snapshot)
    assert obs_missing.status == "ok"
    assert obs_missing.relation == "refutes"
    assert obs_missing.result["symbol_exists"] is False
    assert obs_missing.source_tier == "trusted_checker"
    q_present = _query(
        snapshot,
        check_id="symbol_definition",
        predicate="symbol_exists",
        params={"symbol": "parse", "file": "app.py", "side": "new"},
        object_id="file:app.py:new",
        revision="head222",
    )
    assert ad("symbol_definition")(q_present, snapshot).relation == "supports"

    # call_site_exists supports; repeated_query_on_path is only indirect (static basis).
    q_call = _query(
        snapshot,
        check_id="call_site_reachable",
        predicate="call_site_exists",
        params={"callee": "missing_call", "file": "app.py", "side": "new"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs_call = ad("call_site_reachable")(q_call, snapshot)
    assert obs_call.relation == "supports"
    assert obs_call.strength == "direct"
    q_rep = _query(
        snapshot,
        check_id="call_site_reachable",
        predicate="repeated_query_on_path",
        params={"callee": "missing_call", "function": "parse", "file": "app.py", "side": "new"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs_rep = ad("call_site_reachable")(q_rep, snapshot)
    assert obs_rep.status == "ok"
    assert obs_rep.relation == "supports"
    assert obs_rep.strength == "indirect"

    # diff attribution uses the frozen diff; unchanged path is refuted.
    q_diff = _query(
        snapshot,
        check_id="diff_attribution",
        predicate="change_introduced",
        params={"path": "app.py", "side": "new"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs_diff = ad("diff_attribution")(q_diff, snapshot)
    assert obs_diff.relation == "supports"
    assert obs_diff.result["introduced"] == "yes"

    # imported test report bound to same head supports; stale head is stale.
    q_tr = _query(
        snapshot,
        check_id="test_report_import",
        predicate="contract_case_failed",
        params={"report_id": "tr-1", "case_id": "case-1"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs_tr = ad("test_report_import")(q_tr, snapshot)
    assert obs_tr.status == "ok"
    assert obs_tr.relation == "supports"
    assert obs_tr.source_tier == "verified_material"
    assert obs_tr.issuer == "test_report_import"
    assert obs_tr.result["contract_case_failed"] is True

    q_ci = _query(
        snapshot,
        check_id="ci_record_import",
        predicate="ci_check_failed",
        params={"record_id": "ci-1", "check_name": "unit"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs_ci = ad("ci_record_import")(q_ci, snapshot)
    assert obs_ci.relation == "supports"
    assert obs_ci.source_tier == "verified_material"

    stale_bundle = copy.deepcopy(bundle)
    stale_bundle["test_reports"][0]["head_sha"] = "other-head"
    # Adapter records head mismatch in omissions; checker with stale report via
    # direct snapshot extension would be omitted; test direct stale field check
    # by rewriting snapshot extension on a clone.
    snap_dict = snapshot.to_dict()
    snap_dict["extension"]["test_reports"][0]["head_sha"] = "other-head"
    stale_snapshot = parse_snapshot(snap_dict)
    obs_stale = ad("test_report_import")(q_tr, stale_snapshot)
    assert obs_stale.status == "stale"
    assert obs_stale.relation == "context"


def test_code_review_grouping_policy_positive_negative(tmp_path, builders):
    from agent.deliberation.models import Source
    from agent.deliberation.parse import parse_claim

    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    profile = builders.profile("code_review")
    ref = {"object_id": "file:app.py:new", "kind": "file", "revision": "head222", "locator": "app.py"}

    def mk(cid, mechanism, effect, *, revision="head222"):
        raw = builders.claim_payload(
            cid=cid,
            object_refs=[{**ref, "revision": revision}],
            extension={"mechanism_token": mechanism, "effect_token": effect},
            category="maintainability",
        )
        return parse_claim(raw, source=Source(participant_id="p1"))

    # Positive: identical controlled mechanism/effect tokens and condition.
    positive = suggest_groups(
        [mk("c1", "query", "repeated_call"), mk("c2", "query", "repeated_call")],
        snapshot,
        profile.policy,
    )
    assert positive, "same controlled mechanism/effect should be groupable"
    assert positive[0].display_only is True
    assert positive[0].origin == "host"
    # Negative: different mechanism/effect must not be grouped.
    negative = suggest_groups(
        [mk("c1", "query", "repeated_call"), mk("c2", "allocation", "latency")],
        snapshot,
        profile.policy,
    )
    assert not negative
    # Negative: claims with no controlled tokens do not get grouped.
    assert not suggest_groups(
        [
            parse_claim(builders.claim_payload(cid="c1"), source=Source(participant_id="p1")),
            parse_claim(builders.claim_payload(cid="c2"), source=Source(participant_id="p2")),
        ],
        snapshot,
        profile.policy,
    )


def _design_snapshot(builders, tmp_path, **overrides):
    bundle = builders.design_bundle(**overrides)
    return builders.snapshot_for("solution_design", bundle, workspace=tmp_path)


def test_solution_design_adapter_and_checkers_no_prototype_run(tmp_path, builders):
    snapshot = _design_snapshot(builders, tmp_path)
    assert snapshot.evidence_scope in ("requirements_only", "requirements_plus_snapshot_checks")
    kinds = {obj.kind for obj in snapshot.objects}
    assert {"requirement", "criterion", "interface", "dependency"} <= kinds
    profile = builders.profile("solution_design")
    assert profile.spec.object_kinds and "interface" in profile.spec.object_kinds
    # Phase 1 profile deliberately has no prototype_run capability/checker.
    assert "prototype_run" not in profile.spec.evidence_capabilities
    assert all(c.check_id != "prototype_run" for c in profile.policy.checkers)

    ad = make_solution_design_adapter
    q_exists = _query(
        snapshot,
        check_id="interface_lookup",
        predicate="interface_exists",
        params={"name": "batch_read"},
        scope="batch_read",
        object_id="interface:batch_read",
        revision="r1",
    )
    obs = ad("interface_lookup")(q_exists, snapshot)
    assert obs.status == "ok"
    assert obs.relation == "supports"
    assert obs.result["interface_exists"] is True

    q_sig = _query(
        snapshot,
        check_id="interface_lookup",
        predicate="signature_matches",
        params={"name": "batch_read", "signature": "batch_read(ids)->items"},
        scope="batch_read",
        object_id="interface:batch_read",
        revision="r1",
    )
    assert ad("interface_lookup")(q_sig, snapshot).relation == "supports"
    q_sig_bad = _query(
        snapshot,
        check_id="interface_lookup",
        predicate="signature_matches",
        params={"name": "batch_read", "signature": "batch_read(x)->y"},
        scope="batch_read",
        object_id="interface:batch_read",
        revision="r1",
    )
    assert ad("interface_lookup")(q_sig_bad, snapshot).relation == "refutes"

    q_dep = _query(
        snapshot,
        check_id="dependency_snapshot",
        predicate="dependency_present",
        params={"name": "pydantic"},
        scope="pydantic",
        object_id="dependency:pydantic",
        revision="r1",
    )
    assert ad("dependency_snapshot")(q_dep, snapshot).relation == "supports"
    q_abs = _query(
        snapshot,
        check_id="dependency_snapshot",
        predicate="dependency_absent",
        params={"name": "never-installed"},
        scope="never-installed",
        object_id="requirement:R1",
        revision="r1",
    )
    assert ad("dependency_snapshot")(q_abs, snapshot).relation == "supports"


def _design_pass(option_id, title, signature):
    ref = {
        "object_id": "interface:batch_read",
        "kind": "interface",
        "revision": "r1",
        "locator": "batch_read",
    }
    claim = {
        "id": "c1",
        "object_refs": [ref],
        "claim_type": "fact",
        "category": "compatibility",
        "criterion_ids": ["C1"],
        "statement": f"option {option_id} satisfies signature {signature}",
        "stance": "affirm",
        "assertions": [
            {
                "assertion_id": "a1",
                "assertion_key": {
                    "predicate": "signature_matches",
                    "object_refs": [ref],
                    "params": {"name": "batch_read", "signature": signature},
                    "scope": "batch_read",
                    "criterion_id": "C1",
                },
                "expected": "holds",
                "role": "finding",
            }
        ],
        "evidence_requests": [
            {
                "target_claim_id": "c1",
                "target_assertion_id": "a1",
                "check_id": "interface_lookup",
            }
        ],
        "extension": {
            "option_id": option_id,
            "criterion_id": "C1",
            "assessment": "met",
        },
    }
    return {
        "schema_version": "deliberation.pass.v1",
        "coverage": ["requirements"],
        "claims": [claim],
        "options": [
            {
                "id": option_id,
                "title": title,
                "assumptions": [],
                "decisions": ["use batch_read"],
                "criterion_claims": [],
                "risks": [],
                "alternatives": [],
                "extension": {"components": ["api"], "rollout": ["default-on"]},
            }
        ],
        "questions": [],
        "limitations": [],
        "truncated": False,
    }


def _run_design_bundle(builders, tmp_path, pass_outputs):
    snapshot = _design_snapshot(
        builders,
        tmp_path,
        interfaces=[
            {
                "name": "batch_read",
                "signature": "batch_read(ids)->items",
                "input": "ids",
                "output": "items",
            }
        ],
        constraints=[],
        criteria=[{"id": "C1", "text": "interface signature must match", "priority": "hard", "check_id": "interface_lookup"}],
    )
    expected = [
        {
            "id": pid,
            "role": "compatibility" if i == 0 else "extensibility",
            "stage": "independent",
            "model_key": "M_A",
            "provider": "openai",
            "model": "model-a",
        }
        for i, pid in enumerate(pass_outputs)
    ]
    passes = [builders.raw_opinion(pid, out) for pid, out in pass_outputs.items()]
    observations = []
    for pid, out in pass_outputs.items():
        claim = out["claims"][0]
        claim_id = stable_claim_id(snapshot.input_hash, pid, claim["id"])
        assertion_key = claim["assertions"][0]["assertion_key"]
        q = CheckSpec(
            query_id=f"q-{pid}",
            target_claim_id=claim_id,
            target_assertion_id="a1",
            assertion_key=parse_assertion_key(assertion_key),
            check_id="interface_lookup",
            checker_version="1.0.0",
            input_hash=snapshot.input_hash,
            params=assertion_key["params"],
            scope=assertion_key["scope"],
        )
        observations.append(make_solution_design_adapter("interface_lookup")(q, snapshot).to_dict())
    bundle = builders.bundle(
        "solution_design",
        snapshot,
        expected=expected,
        passes=passes,
        observations=observations,
        analyst={"planned": False, "status": "not_run", "skip_allowed": True},
    )
    parsed = parse_replay_bundle(bundle)
    dec = _host_replay(parsed, profile_spec=builders.profile("solution_design").spec)
    rep = render(dec, parsed.policy)
    return dec, rep


def test_solution_design_recommendation_matrix(tmp_path, builders):
    # Option A mismatches the hard signature requirement; Option B satisfies it.
    dec, rep = _run_design_bundle(
        builders,
        tmp_path,
        {
            "p1": _design_pass("o1", "Option A", "batch_read(wrong)->never"),
            "p2": _design_pass("o2", "Option B", "batch_read(ids)->items"),
        },
    )
    assert rep.completeness == "complete"
    assert len(dec.options) == 2
    option_ids = {o.id for o in dec.options}
    assert {c.option_id for c in dec.conclusions if c.option_id} <= option_ids
    assert rep.recommendation is not None
    assert rep.recommendation["verdict"] == "not_recommended"

    # No feasible solution when all options violate a hard constraint.
    dec2, rep2 = _run_design_bundle(
        builders,
        tmp_path,
        {
            "p1": _design_pass("o1", "Option A", "batch_read(wrong1)->x"),
            "p2": _design_pass("o2", "Option B", "batch_read(wrong2)->y"),
        },
    )
    assert rep2.recommendation["verdict"] == "no_feasible_solution"

    # One independent option only -> missing independent alternative (or explicit
    # human/pending condition), never a fabricated winner.
    dec3, rep3 = _run_design_bundle(
        builders,
        tmp_path,
        {
            "p1": _design_pass("o1", "Option A", "batch_read(ids)->items"),
        },
    )
    assert rep3.recommendation is not None
    assert rep3.recommendation["verdict"] in (
        "missing_independent_alternative",
        "conditionally_recommended",
    )


def test_unknown_hard_constraint_is_conditionally_recommended(tmp_path, builders):
    # No observation evidence => hard criterion unknown, never unconditional.
    snapshot = _design_snapshot(
        builders,
        tmp_path,
        interfaces=[
            {"name": "batch_read", "signature": "batch_read(ids)->items", "input": "ids", "output": "items"}
        ],
        constraints=[],
        criteria=[{"id": "C1", "text": "interface signature must match", "priority": "hard", "check_id": "interface_lookup"}],
    )
    passes = [
        builders.raw_opinion("p1", _design_pass("o1", "Option A", "batch_read(ids)->items")),
        builders.raw_opinion("p2", _design_pass("o2", "Option B", "batch_read(ids)->items")),
    ]
    bundle = builders.bundle(
        "solution_design",
        snapshot,
        expected=builders.participants(2, analyst=False),
        passes=passes,
        observations=[],
        analyst={"planned": False, "status": "not_run", "skip_allowed": True},
    )
    parsed = parse_replay_bundle(bundle)
    rep = render(
        _host_replay(parsed, profile_spec=builders.profile("solution_design").spec),
        parsed.policy,
    )
    assert rep.recommendation is not None
    assert rep.recommendation["verdict"] in ("conditionally_recommended", "pending_verification", "human_decision")
    for c in rep.conclusions:
        assert c.verification != "verified_true"
        assert c.disposition != "recommended"


def test_document_review_third_profile_loads_config_only_and_runs_offline(tmp_path, builders):
    registry = builders.profiles.registry
    # Use a fresh registry to avoid mutating the session-scoped builtin fixture.
    from agent.deliberation.policy import ProfileRegistry

    reg = ProfileRegistry()
    comps = build_trusted_components()
    # Builtins also load to satisfy any base components; document_review is config-only.
    from agent.deliberation_profiles.loader import load_builtin_registry

    loaded = load_document_review_sample(reg, comps)
    assert loaded.spec.id == "document_review"
    profile = reg.resolve("document_review", "1.0.0")
    # It uses only generic minimal checkers from the core.
    check_ids = {c.check_id for c in profile.policy.checkers}
    assert {"exact_excerpt", "criteria_read"} <= check_ids
    assert profile.policy.checkers

    adapter = comps.input_adapters[profile.spec.input_adapter]
    bundle = {
        "schema_version": "text_bundle_v1",
        "subject": "doc-1",
        "paragraphs": [
            "The service MUST validate every input.",
            "The service may skip optional fields.",
        ],
        "criteria": [{"id": "C1", "text": "Validation is required"}],
    }
    req = InputRequest(input={"kind": "bundle", "bundle": bundle}, bundle_path=None, raw=bundle)
    snapshot = adapter.freeze(req, ReadScope(workspace=tmp_path, input_roots=(tmp_path,)))
    assert snapshot.evidence_scope == "snapshot_only"
    paragraph = next(o for o in snapshot.objects if o.kind == "paragraph" and o.object_id == "paragraph:1")

    # Use the generic exact_excerpt checker with the profile-registered reader.
    reader = comps.object_text_readers[profile.spec.object_text_reader]
    claim_id = stable_claim_id(snapshot.input_hash, "p1", "c1")
    q = CheckSpec(
        query_id="q1",
        target_claim_id=claim_id,
        target_assertion_id="a1",
        assertion_key=parse_assertion_key(
            {
                "predicate": "excerpt_matches",
                "object_refs": [paragraph.to_dict()],
                "params": {"excerpt": "The service MUST validate every input."},
                "scope": "paragraph-1",
            }
        ),
        check_id="exact_excerpt",
        checker_version="1.0.0",
        input_hash=snapshot.input_hash,
        params={"excerpt": "The service MUST validate every input."},
        scope="paragraph-1",
    )
    obs = run_generic_check("exact_excerpt", q, snapshot, text_reader=reader)
    assert obs.status == "ok"
    assert obs.relation == "supports"

    # Offline bundle with generic observation yields a valid report.
    claim = {
        "id": "c1",
        "object_refs": [paragraph.to_dict()],
        "claim_type": "fact",
        "category": "contradiction",
        "criterion_ids": ["C1"],
        "statement": "The service validates every input.",
        "stance": "affirm",
        "assertions": [
            {
                "assertion_id": "a1",
                "assertion_key": {
                    "predicate": "excerpt_matches",
                    "object_refs": [paragraph.to_dict()],
                    "params": {"excerpt": "The service MUST validate every input."},
                    "scope": "paragraph-1",
                },
                "expected": "holds",
                "role": "finding",
            }
        ],
        "evidence_requests": [
            {"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "exact_excerpt"}
        ],
        "impact": "high",
    }
    pass_output = {
        "schema_version": "deliberation.pass.v1",
        "coverage": ["paragraph-1"],
        "claims": [claim],
        "options": [],
        "questions": [],
        "limitations": [],
        "truncated": False,
    }
    expected = [
        {"id": "p1", "role": "consistency_reader", "stage": "independent"},
        {"id": "p2", "role": "coverage_reader", "stage": "independent"},
    ]
    replay_bundle = builders.bundle(
        "code_review",  # placeholder overwritten below
        snapshot,
        expected=expected,
        passes=[builders.raw_opinion("p1", pass_output)],
        observations=[obs.to_dict()],
        analyst={"planned": True, "status": "skipped", "skip_allowed": True},
        policy=profile.policy.to_dict(),
    )
    parsed = parse_replay_bundle(replay_bundle)
    dec = _host_replay(parsed, profile_spec=profile)
    rep = render(dec, parsed.policy)
    assert rep.completeness in ("partial", "complete")
    assert rep.profile["id"] == "document_review"
    assert any(c.verification == "verified_true" for c in rep.conclusions)

    # A string-referenced decision_policy cannot be verified from ProfileSpec
    # alone; tampered fallback is rejected (ResolvedProfile still checks full policy).
    tampered = copy.deepcopy(replay_bundle)
    tampered["policy"] = copy.deepcopy(profile.policy.to_dict())
    tampered["policy"]["decision_policy"]["fallback"] = "must_fix"
    tampered_parsed = parse_replay_bundle(tampered)
    with pytest.raises(ValueError, match="ResolvedProfile"):
        replay(tampered_parsed, profile_spec=profile.spec)
    with pytest.raises(ValueError):
        replay(tampered_parsed, profile_spec=profile)


def test_core_purity_no_domain_literals_or_runtime_imports():
    core_dir = Path(__file__).resolve().parents[2] / "agent" / "deliberation"
    forbidden_literals = [
        "code_review",
        "solution_design",
        "document_review",
        "must_fix",
        "suggest_fix",
        "prototype_run",
        "hunk_id",
    ]
    # Top-level service.py / views.py are explicit compatibility re-export shims
    # for the runtime/product layer; all other core modules must remain pure.
    allowed_core = {
        "assertions.py", "canonical.py", "checkers.py", "models.py",
        "normalize.py", "parse.py", "parsing.py", "policy.py", "render.py",
        "replay.py", "__init__.py",
    }
    forbidden_import_roots = (
        "agent.deliberation.runtime",
        "agent.deliberation_profiles",
        "agent.subagent",
        "agent.loop",
        "agent.llm",
        "agent.state_store",
        "agent.tools",
        "web",
    )
    import ast

    allowed_stdlib = {
        "__future__", "dataclasses", "typing", "hashlib", "json", "math", "re",
        "unicodedata", "collections", "functools", "itertools", "enum",
    }
    files = sorted(p for p in core_dir.glob("*.py"))
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        for literal in forbidden_literals:
            assert literal not in text, f"{path.name} contains domain literal {literal!r}"
        if path.name in ("service.py", "views.py"):
            continue
        assert path.name in allowed_core, f"unexpected core module {path.name}"
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "agent.deliberation" or alias.name.startswith(
                        "agent.deliberation."
                    ):
                        for forbidden in forbidden_import_roots:
                            assert forbidden not in alias.name, (
                                f"core imports runtime/profile: {path.name}: {alias.name}"
                            )
                    else:
                        root = alias.name.split(".", 1)[0]
                        assert root in allowed_stdlib, (
                            f"core imports external module: {path.name}: {alias.name}"
                        )
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    assert False, f"unexpected relative import in {path.name}"
                module = node.module or ""
                for alias in node.names:
                    full = f"{module}.{alias.name}" if module else alias.name
                    for forbidden in forbidden_import_roots:
                        assert forbidden not in full, (
                            f"core imports runtime/profile: {path.name}: {full}"
                        )
                if not (
                    module == "agent.deliberation"
                    or module.startswith("agent.deliberation.")
                ):
                    root = module.split(".", 1)[0]
                    assert root in allowed_stdlib, (
                        f"core imports external module: {path.name}: {module}"
                    )

def test_profile_loader_rejects_unknown_fields_and_duplicate_keys(tmp_path):
    from agent.deliberation.policy import ProfileRegistry

    comps = build_trusted_components()
    reg = ProfileRegistry()
    bad_dup = tmp_path / "dup.yaml"
    bad_dup.write_text("id: x\nid: y\n", encoding="utf-8")
    with pytest.raises(ProfileLoadError) as exc:
        load_profile_yaml(bad_dup, reg, comps)
    assert exc.value.code == "duplicate_key"

    bad_field = tmp_path / "bad.yaml"
    bad_field.write_text(
        """
schema_version: deliberation.profile.v1
id: custom_doc
version: "1.0.0"
description: test
input_adapter: text_bundle_v1
input_schema: text_bundle_v1
roles: [reader]
analyst_role: critic
output_schema: claims_v1
object_ref_schema: text_span_v1
object_kinds: [paragraph]
categories: [other]
criteria: [c1]
evidence_capabilities: [exact_excerpt]
verification_rules: [exact_quote]
conflict_rules: [x]
decision_policy: evidence_first_v1
report_template: generic_decision_v1
unexpected_field: true
""",
        encoding="utf-8",
    )
    with pytest.raises(ProfileLoadError):
        load_profile_yaml(bad_field, reg, comps)
