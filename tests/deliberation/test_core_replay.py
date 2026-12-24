from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from agent.deliberation.canonical import canonical_json
from agent.deliberation.parse import parse_replay_bundle
from agent.deliberation.render import render
from agent.deliberation.replay import apply_group_revocations, replay


def _run(builders, bundle_dict, tmp_path, *, profile_id="code_review"):
    snapshot = builders.snapshot_for(profile_id, builders.code_bundle(), workspace=tmp_path)
    bundle = parse_replay_bundle(bundle_dict)
    decisions = replay(
        bundle,
        profile_spec=builders.profile(profile_id).spec,
        observation_provenance="host_internal",
    )
    report = render(decisions, bundle.policy)
    return decisions, report


def _bundle_for(
    builders,
    tmp_path,
    *,
    participants=("p1", "p2"),
    pass_outputs=None,
    observations=None,
    analyst=None,
    analysis=None,
    required_checks=None,
    stop_reason=None,
    expected_override=None,
    policy=None,
    host_groups=None,
    profile_id="code_review",
):
    snapshot = builders.snapshot_for(profile_id, builders.code_bundle(), workspace=tmp_path)
    expected = expected_override
    if expected is None:
        expected = [
            {
                "id": pid,
                "role": "correctness" if i == 0 else "regression",
                "stage": "independent",
                "model_key": "M_A" if i == 0 else "M_B",
                "provider": "openai",
                "model": "model-a" if i == 0 else "model-b",
                "family": "family-a" if i == 0 else "family-b",
            }
            for i, pid in enumerate(participants)
        ]
    if pass_outputs is None:
        pass_outputs = {}
    passes = []
    for pid in participants:
        if pid in pass_outputs:
            output = pass_outputs[pid]
            if output is None:
                passes.append(builders.raw_opinion(pid, None, status="failed", stop_reason="timeout"))
            else:
                passes.append(builders.raw_opinion(pid, output))
    bundle = builders.bundle(
        profile_id,
        snapshot,
        expected=expected,
        passes=passes,
        observations=observations or [],
        analyst=analyst,
        analysis=analysis,
        required_checks=required_checks,
        stop_reason=stop_reason,
        host_groups=host_groups,
        policy=policy,
    )
    return snapshot, bundle


def test_pure_replay_is_deterministic_and_has_no_io(monkeypatch, tmp_path, builders):
    import builtins
    import socket
    import time as _time

    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}]
    )
    output = builders.pass_payload([claim])
    cid = builders.stable_claim(snapshot, "p1", "c1")
    obs = builders.observation(obs_id="E1", claim_id=cid, assertion_id="a1", relation="refutes")
    bundle = builders.bundle(
        "code_review",
        snapshot,
        expected=builders.participants(2, analyst=True),
        passes=[builders.raw_opinion("p1", output), builders.raw_opinion("p2", output)],
        observations=[obs],
    )
    parsed = parse_replay_bundle(bundle)
    first = replay(parsed, profile_spec=builders.profile("code_review").spec)
    report1 = render(first, parsed.policy)

    def _boom(*args, **kwargs):
        raise AssertionError("pure core attempted forbidden IO/network/clock access")

    monkeypatch.setattr(builtins, "open", _boom)
    monkeypatch.setattr(socket, "socket", _boom)
    monkeypatch.setattr(_time, "time", _boom)
    monkeypatch.setattr(_time, "monotonic", _boom)
    second = replay(parsed, profile_spec=builders.profile("code_review").spec)
    report2 = render(second, parsed.policy)
    assert canonical_json(first.to_dict()) == canonical_json(second.to_dict())
    assert report1.to_dict() == report2.to_dict()


def test_replay_order_permutation_and_duplicates_are_stable(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim_a = builders.claim_payload(cid="c1", statement="parse calls missing_call")
    claim_b = builders.claim_payload(
        cid="c2",
        statement="parse also calls missing_call again",
        role="consequence",
        assertion_id="a1",
        params={"symbol": "missing_call", "file": "app.py", "side": "new"},
    )
    out1 = builders.pass_payload([claim_a, claim_b])
    out2 = builders.pass_payload([copy.deepcopy(claim_a)])
    cid1 = builders.stable_claim(snapshot, "p1", "c1")
    cid2 = builders.stable_claim(snapshot, "p2", "c1")
    obs = [
        builders.observation(obs_id="E1", claim_id=cid1, assertion_id="a1", relation="refutes"),
        builders.observation(obs_id="E2", claim_id=cid2, assertion_id="a1", relation="refutes"),
    ]
    bundle = builders.bundle(
        "code_review",
        snapshot,
        expected=builders.participants(2, analyst=True),
        passes=[builders.raw_opinion("p1", out1), builders.raw_opinion("p2", out2)],
        observations=obs,
    )
    parsed = parse_replay_bundle(bundle)
    base_dec = replay(parsed, profile_spec=builders.profile("code_review").spec)
    base_rep = render(base_dec, parsed.policy)

    # Swap pass order, observation order and duplicate exact deliverable.
    bundle2 = copy.deepcopy(bundle)
    bundle2["passes"] = list(reversed(bundle2["passes"])) + [copy.deepcopy(bundle2["passes"][0])]
    bundle2["observations"] = list(reversed(bundle2["observations"])) + [copy.deepcopy(bundle2["observations"][0])]
    parsed2 = parse_replay_bundle(bundle2)
    dec2 = replay(parsed2, profile_spec=builders.profile("code_review").spec)
    rep2 = render(dec2, parsed2.policy)
    assert {c.id for c in base_dec.conclusions} == {c.id for c in dec2.conclusions}
    assert {c.id for c in base_dec.claims} == {c.id for c in dec2.claims}
    assert base_rep.to_dict() == rep2.to_dict()
    # Swapping claims inside a pass does not change stable IDs.
    bundle3 = copy.deepcopy(bundle)
    bundle3["passes"][0]["output"]["claims"] = list(reversed(bundle3["passes"][0]["output"]["claims"]))
    dec3 = replay(parse_replay_bundle(bundle3), profile_spec=builders.profile("code_review").spec)
    assert {c.id for c in dec3.conclusions} == {c.id for c in base_dec.conclusions}


def test_duplicate_source_id_same_content_dedupes_different_content_conflicts(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(cid="c1", statement="original statement")
    same = builders.pass_payload([copy.deepcopy(claim)])
    bundle = builders.bundle(
        "code_review",
        snapshot,
        expected=builders.participants(1, analyst=False),
        passes=[builders.raw_opinion("p1", same), builders.raw_opinion("p1", copy.deepcopy(same), run_id="run-p1-dup")],
        analyst={"planned": False, "status": "not_run", "skip_allowed": True},
    )
    dec = replay(parse_replay_bundle(bundle), profile_spec=builders.profile("code_review").spec)
    assert len(dec.claims) == 1
    assert not dec.diagnostics.get("duplicate_source_id_conflicts")

    different = builders.pass_payload([builders.claim_payload(cid="c1", statement="changed statement")])
    bundle2 = copy.deepcopy(bundle)
    bundle2["passes"] = [
        builders.raw_opinion("p1", same),
        builders.raw_opinion("p1", different, run_id="run-p1-diff"),
    ]
    dec2 = replay(parse_replay_bundle(bundle2), profile_spec=builders.profile("code_review").spec)
    conflicts = dec2.diagnostics.get("duplicate_source_id_conflicts") or []
    assert conflicts
    assert conflicts[0]["local_claim_id"] == "c1"
    assert len(dec2.claims) == 2
    assert dec2.completeness in ("complete", "partial")


def test_completeness_partial_insufficient_cancelled_and_single_lane(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload()
    out = builders.pass_payload([claim])

    # expected 2, one valid original -> partial
    _, b = _bundle_for(builders, tmp_path, participants=("p1", "p2"), pass_outputs={"p1": out, "p2": None})
    dec, rep = _run(builders, b, tmp_path)
    assert dec.completeness == "partial"
    assert rep.completeness == "partial"
    assert rep.missing
    assert rep.recommendation is None or rep.completeness == "partial"

    # zero valid originals -> insufficient
    _, b = _bundle_for(builders, tmp_path, participants=("p1", "p2"), pass_outputs={"p1": None, "p2": None})
    dec, rep = _run(builders, b, tmp_path)
    assert dec.completeness == "insufficient"
    assert rep.completeness == "insufficient"
    assert not any(c.verification == "verified_true" for c in rep.conclusions)

    # planned single lane with valid original -> complete (not partial due N=1)
    _, b = _bundle_for(builders, tmp_path, participants=("p1",), pass_outputs={"p1": out})
    dec, rep = _run(builders, b, tmp_path)
    assert dec.completeness == "complete"
    assert rep.completeness == "complete"

    # user cancellation -> cancelled, no recommendation
    _, b = _bundle_for(builders, tmp_path, participants=("p1",), pass_outputs={"p1": out}, stop_reason="cancelled")
    dec, rep = _run(builders, b, tmp_path)
    assert dec.completeness == "cancelled"
    assert rep.completeness == "cancelled"
    assert rep.recommendation is None


def test_legal_empty_review_with_analyst_skipped_is_complete(tmp_path, builders):
    empty = builders.pass_payload([])
    _, b = _bundle_for(builders, tmp_path, participants=("p1", "p2"), pass_outputs={"p1": empty, "p2": empty})
    dec, rep = _run(builders, b, tmp_path)
    assert dec.completeness == "complete"
    assert rep.completeness == "complete"
    assert not rep.conclusions
    md = rep.to_dict()
    assert "recommendation" not in md or md["recommendation"] is None


def test_analyst_planned_failure_and_required_check_gap_make_partial(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}]
    )
    out = builders.pass_payload([claim])
    analyst_failed = {"planned": True, "status": "failed", "reason": "timeout", "coverage": {}, "skip_allowed": False}
    _, b = _bundle_for(
        builders,
        tmp_path,
        participants=("p1",),
        pass_outputs={"p1": out},
        analyst=analyst_failed,
    )
    dec, _ = _run(builders, b, tmp_path)
    assert dec.completeness == "partial"
    assert any(item.get("kind") in ("analyst", "agent", "participant") or item.get("target") == "analyst" for item in dec.missing)

    # Required check planned but no observation for it -> partial.
    required = [{"check_id": "symbol_definition", "required": True, "reason": "criteria"}]
    _, b2 = _bundle_for(
        builders,
        tmp_path,
        participants=("p1",),
        pass_outputs={"p1": out},
        required_checks=required,
        analyst={"planned": False, "status": "not_run", "skip_allowed": True},
    )
    dec2, _ = _run(builders, b2, tmp_path)
    assert dec2.completeness == "partial"
    assert any("symbol_definition" in canonical_json(item) for item in dec2.missing)


def test_assertion_admission_rejects_unknown_predicate_and_binding_mismatch(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    # Unknown predicate -> assertion_invalid, no CheckSpec, claim preserved.
    unknown_claim = builders.claim_payload(
        cid="c1",
        predicate="totally_unknown_predicate",
        params={"x": 1},
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
    )
    out = builders.pass_payload([unknown_claim])
    _, b = _bundle_for(builders, tmp_path, participants=("p1",), pass_outputs={"p1": out})
    dec, _ = _run(builders, b, tmp_path)
    assert len(dec.claims) == 1
    a = dec.claims[0].assertions[0]
    assert a.validation == "assertion_invalid"
    assert "unknown_predicate" in a.gap_reasons
    assert dec.observations == ()

    # Object pointed at another legal snapshot object not in claim refs -> binding mismatch.
    bundle_with_second_file = builders.code_bundle(
        files=[
            {
                "path": "app.py",
                "old_content": "def parse():\n    return 1\n",
                "new_content": "def parse():\n    x = missing_call()\n    return 1\n",
            },
            {
                "path": "other.py",
                "old_content": "def other():\n    return 2\n",
                "new_content": "def other():\n    return 3\n",
            },
        ]
    )
    snapshot2 = builders.snapshot_for("code_review", bundle_with_second_file, workspace=tmp_path)
    other_ref = {
        "object_id": "file:other.py:new",
        "kind": "file",
        "revision": "head222",
        "locator": "other.py",
    }
    mismatch = builders.claim_payload(
        cid="c1",
        assertion_object_refs=[other_ref],
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
    )
    out2 = builders.pass_payload([mismatch])
    b2 = builders.bundle(
        "code_review",
        snapshot2,
        expected=builders.participants(1, analyst=False),
        passes=[builders.raw_opinion("p1", out2)],
        analyst={"planned": False, "status": "not_run", "skip_allowed": True},
    )
    dec2 = replay(parse_replay_bundle(b2), profile_spec=builders.profile("code_review").spec)
    a2 = dec2.claims[0].assertions[0]
    assert a2.validation == "assertion_invalid"
    assert "assertion_binding_mismatch" in a2.gap_reasons
    assert dec2.observations == ()

    # Missing revision -> assertion_binding_mismatch.
    old_ref = {
        "object_id": "file:app.py:new",
        "kind": "file",
        "locator": "app.py",
    }
    stale = builders.claim_payload(
        cid="c1",
        object_refs=[old_ref],
        assertion_object_refs=[old_ref],
    )
    _, b3 = _bundle_for(builders, tmp_path, participants=("p1",), pass_outputs={"p1": builders.pass_payload([stale])})
    dec3, _ = _run(builders, b3, tmp_path)
    assert dec3.claims[0].assertions[0].validation == "assertion_invalid"
    assert "missing_revision" in dec3.claims[0].assertions[0].gap_reasons


def test_evidence_request_rewrite_is_rejected_with_binding_mismatch(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(
        evidence_requests=[
            {
                "target_claim_id": "c1",
                "target_assertion_id": "a1",
                "check_id": "symbol_definition",
                "predicate": "call_site_exists",
                "params": {"callee": "missing_call"},
            }
        ]
    )
    out = builders.pass_payload([claim])
    _, b = _bundle_for(builders, tmp_path, participants=("p1",), pass_outputs={"p1": out})
    dec, _ = _run(builders, b, tmp_path)
    assert dec.claims[0].assertions[0].validation == "valid"
    assert dec.observations == ()
    from agent.deliberation.assertions import build_check_specs
    result = build_check_specs(
        dec.claims[0],
        dec.claims[0].assertions[0],
        snapshot,
        builders.profile("code_review").policy,
    )
    assert result.specs == ()
    assert any(item.get("reason") == "assertion_binding_mismatch" for item in result.rejected)


def test_direction_mapping_once_and_likely_false_safety(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(
        cid="c1",
        statement="missing_call is undefined",
        expected="not_holds",
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
    )
    out = builders.pass_payload([claim])
    cid = builders.stable_claim(snapshot, "p1", "c1")
    # Trusted checker refutes P (symbol does not exist) => assertion expected not_holds verified_true.
    obs_refute = builders.observation(obs_id="E1", claim_id=cid, assertion_id="a1", relation="refutes")
    _, b = _bundle_for(
        builders, tmp_path, participants=("p1",), pass_outputs={"p1": out}, observations=[obs_refute]
    )
    dec, rep = _run(builders, b, tmp_path)
    conc = rep.conclusions[0]
    assert conc.verification == "verified_true"
    assert conc.display_status == "confirmed"
    view = conc.assertion_view
    assert view is not None
    assert view.evidence[0].relation == "refutes"
    assert view.evidence[0].effective_relation == "refutes"
    assert view.evidence[0].mapping_result == "verified_true"

    # Supports P => assertion expected not_holds verified_false; must not be ignored/refuted.
    obs_support = builders.observation(obs_id="E1", claim_id=cid, assertion_id="a1", relation="supports")
    _, b2 = _bundle_for(
        builders, tmp_path, participants=("p1",), pass_outputs={"p1": out}, observations=[obs_support]
    )
    dec2, rep2 = _run(builders, b2, tmp_path)
    c2 = rep2.conclusions[0]
    assert c2.verification == "verified_false"
    assert c2.disposition != "verified_ignorable"

    # Indirect on un-granted predicate stays unsubstantiated (not likely).
    obs_indirect = builders.observation(
        obs_id="E1", claim_id=cid, assertion_id="a1", relation="refutes", strength="indirect"
    )
    _, b3 = _bundle_for(
        builders, tmp_path, participants=("p1",), pass_outputs={"p1": out}, observations=[obs_indirect]
    )
    dec3, rep3 = _run(builders, b3, tmp_path)
    c3 = rep3.conclusions[0]
    assert c3.verification == "unsubstantiated"
    assert c3.disposition != "verified_ignorable"
    assert c3.display_status != "confirmed"

    # A policy grant can admit likely_false, but render still refuses to turn it
    # into verified_ignorable or a refuted display.
    policy = copy.deepcopy(builders.profile("code_review").policy.to_dict())
    policy["decision_policy"]["grants"].append(
        {
            "id": "test.likely_false.ignorable",
            "disposition": "verified_ignorable",
            "check_id": "symbol_definition",
            "predicate": "symbol_exists",
            "role": "finding",
            "expected": "not_holds",
            "allowed_verifications": ["likely_false"],
            "required_conditions": [],
        }
    )
    obs_indirect_support = builders.observation(
        obs_id="E1", claim_id=cid, assertion_id="a1", relation="supports", strength="indirect"
    )
    _, b4 = _bundle_for(
        builders,
        tmp_path,
        participants=("p1",),
        pass_outputs={"p1": out},
        observations=[obs_indirect_support],
        policy=policy,
    )
    from dataclasses import replace as _replace
    from agent.deliberation.policy import parse_resolved_policy as _parse_resolved_policy

    unsafe_policy = _parse_resolved_policy(policy)
    unsafe_profile = _replace(builders.profile("code_review"), policy=unsafe_policy)
    parsed4 = parse_replay_bundle(b4)
    dec4 = replay(
        parsed4,
        profile_spec=unsafe_profile,
        observation_provenance="host_internal",
    )
    rep4 = render(dec4, unsafe_policy)
    c4 = rep4.conclusions[0]
    assert c4.verification == "likely_false"
    assert c4.display_status == "likely"
    assert c4.disposition != "verified_ignorable"
    assert c4.human_required is True or c4.disposition == "pending_verification"


def test_source_tier_priority_and_conflict(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(
        predicate="contract_case_failed",
        params={"report_id": "tr-1", "case_id": "case-1"},
        scope="app.py",
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "test_report_import"}],
    )
    out = builders.pass_payload([claim])
    cid = builders.stable_claim(snapshot, "p1", "c1")
    high = builders.observation(
        obs_id="E1", claim_id=cid, assertion_id="a1", relation="refutes",
        predicate="contract_case_failed",
        params={"report_id": "tr-1", "case_id": "case-1"},
        source_tier="trusted_checker", check_id="test_report_import",
    )
    low = builders.observation(
        obs_id="E2", claim_id=cid, assertion_id="a1", relation="supports",
        predicate="contract_case_failed",
        params={"report_id": "tr-1", "case_id": "case-1"},
        source_tier="verified_material", check_id="test_report_import",
        issuer="test_report_import",
    )
    _, b = _bundle_for(
        builders,
        tmp_path,
        participants=("p1",),
        pass_outputs={"p1": out},
        observations=[high, low],
    )
    dec, rep = _run(builders, b, tmp_path)
    conc = rep.conclusions[0]
    assert conc.verification == "verified_true"
    assert conc.assertion_view is not None
    by_id = {e.evidence_id: e for e in conc.assertion_view.evidence}
    assert by_id["E1"].effective_relation == "refutes"
    assert by_id["E2"].effective_relation == "context"
    assert by_id["E2"].relation == "supports"
    assert dec.diagnostics.get("lower_tier_conflicts")
    # Lower-tier conflict is a resolved formal conflict record, not disputed.
    assert any(c.kind == "evidence" and c.status == "resolved" for c in rep.conflicts)

    # Same-tier direct evidence conflict -> disputed.
    high2 = builders.observation(
        obs_id="E3", claim_id=cid, assertion_id="a1", relation="supports",
        predicate="contract_case_failed",
        params={"report_id": "tr-1", "case_id": "case-1"},
        source_tier="trusted_checker", check_id="test_report_import",
    )
    high3 = builders.observation(
        obs_id="E4", claim_id=cid, assertion_id="a1", relation="refutes",
        predicate="contract_case_failed",
        params={"report_id": "tr-1", "case_id": "case-1"},
        source_tier="trusted_checker", check_id="test_report_import",
    )
    _, b2 = _bundle_for(
        builders,
        tmp_path,
        participants=("p1",),
        pass_outputs={"p1": out},
        observations=[high2, high3],
    )
    dec2, rep2 = _run(builders, b2, tmp_path)
    c2 = rep2.conclusions[0]
    assert c2.verification == "disputed"
    assert any(c.kind == "evidence" and c.validation == "formal" for c in rep2.conflicts)


def test_weak_assertion_cannot_trigger_strong_disposition(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    # A reasoning claim with role=consequence only / no trusted contract failure must not get must_fix.
    claim = builders.claim_payload(
        cid="c1",
        predicate="call_site_exists",
        params={"callee": "missing_call", "file": "app.py", "side": "new"},
        expected="holds",
        role="consequence",
        impact="high",
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "call_site_reachable"}],
    )
    out = builders.pass_payload([claim])
    cid = builders.stable_claim(snapshot, "p1", "c1")
    obs = builders.observation(
        obs_id="E1",
        claim_id=cid,
        assertion_id="a1",
        check_id="call_site_reachable",
        predicate="call_site_exists",
        relation="supports",
        params={"callee": "missing_call", "file": "app.py", "side": "new"},
        result={"call_site_exists": True},
    )
    _, b = _bundle_for(
        builders, tmp_path, participants=("p1",), pass_outputs={"p1": out}, observations=[obs]
    )
    dec, rep = _run(builders, b, tmp_path)
    conc = rep.conclusions[0]
    assert conc.verification == "verified_true"
    assert conc.disposition not in ("must_fix", "suggest_fix")


def test_unassigned_claim_and_unmentioned_are_preserved_and_groups_revocable(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    # Option claim with no assertions -> tradeoff/pending conclusion, and no assertion view.
    option_claim = builders.claim_payload(cid="c1", claim_type="preference", assertions=[], evidence_requests=[])
    out = builders.pass_payload([option_claim])
    _, b = _bundle_for(
        builders,
        tmp_path,
        participants=("p2",),
        pass_outputs={"p2": out},
    )
    dec, rep = _run(builders, b, tmp_path)
    assert len(dec.claims) == 1
    assert dec.claims[0].id in {cid for c in dec.conclusions for cid in c.claim_ids} or dec.claims[0].id in dec.unassigned
    for conc in rep.conclusions:
        if conc.assertion_view is None:
            assert conc.assertion_ids == ()
            assert conc.expected is None

    # Display group is revocable and does not affect verification; group_members still present.
    claim1 = builders.claim_payload(cid="c1", statement="first")
    cid1 = builders.stable_claim(snapshot, "p1", "c1")
    claim2 = builders.claim_payload(cid="c1", statement="second")
    cid2 = builders.stable_claim(snapshot, "p2", "c1")
    bundle = builders.bundle(
        "code_review",
        snapshot,
        expected=builders.participants(2, analyst=False),
        passes=[builders.raw_opinion("p1", builders.pass_payload([claim1])), builders.raw_opinion("p2", builders.pass_payload([claim2]))],
        analyst={"planned": False, "status": "not_run", "skip_allowed": True},
        host_groups=[{"members": [cid1, cid2], "relation": "related", "rationale": "test"}],
    )
    parsed = parse_replay_bundle(bundle)
    dec_g = replay(parsed, profile_spec=builders.profile("code_review").spec)
    assert len(dec_g.groups) == 1
    gid = dec_g.groups[0].id
    assert dec_g.groups[0].revocable is True
    before = render(dec_g, parsed.policy).to_dict()
    revoked = apply_group_revocations(dec_g, (gid,))
    after = render(revoked, parsed.policy).to_dict()
    assert revoked.groups == () or all(group.id != gid for group in revoked.groups)
    # Verification/disposition content unchanged by group revocation; only grouping ids/order may change.
    assert [(c["id"], c.get("verification"), c.get("disposition")) for c in before["conclusions"]] == [
        (c["id"], c.get("verification"), c.get("disposition")) for c in after["conclusions"]
    ]
    # Claims remain traceable.
    for claim in dec_g.claims:
        assert claim.id
        assert claim.source.participant_id in ("p1", "p2")


def test_claim_without_assertions_preserved_and_unmentioned_analyst(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    c1 = builders.claim_payload(cid="c1", statement="plain preference claim", assertions=[])
    out = builders.pass_payload([c1])
    cid = builders.stable_claim(snapshot, "p1", "c1")
    analysis = {
        "schema_version": "deliberation.analysis.v1",
        "groups": [],
        "links": [{"left": cid, "right": "c2", "relation": "related", "reason": "unknown target should reject"}],
        "conflicts": [],
        "challenges": [],
        "comparisons": [],
        "proposed_choice": None,
        "open_questions": [],
        "omitted_ids": [],
    }
    _, b = _bundle_for(
        builders,
        tmp_path,
        participants=("p1", "p2"),
        pass_outputs={"p1": out, "p2": builders.pass_payload([builders.claim_payload(cid="c1", statement="second plain", assertions=[])])},
        analysis=analysis,
    )
    dec, rep = _run(builders, b, tmp_path)
    assert all(c.assertion_view is None for c in rep.conclusions)
    assert len(dec.claims) == 2
    assert dec.diagnostics["analysis_present"] is True
    assert dec.diagnostics.get("rejected_suggestions")
    assert len(dec.unmentioned_by_analyst) == 2


def test_missing_plan_does_not_infer_expected_count(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload()
    out = builders.pass_payload([claim])
    bundle = builders.bundle(
        "code_review",
        snapshot,
        expected=[],
        passes=[builders.raw_opinion("p1", out)],
        analyst={"planned": False, "status": "not_run", "skip_allowed": True},
    )
    bundle["expected_participants"] = None
    dec = replay(parse_replay_bundle(bundle), profile_spec=builders.profile("code_review").spec)
    assert dec.coverage.get("expected_participants") is None
    assert dec.completeness in ("partial", "insufficient")
    assert dec.missing


def test_invalid_pass_json_is_isolated_and_still_reports(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    good = builders.pass_payload([builders.claim_payload()])
    bad = builders.raw_opinion("p2", "{not valid json")
    _, b = _bundle_for(builders, tmp_path, participants=("p1", "p2"), pass_outputs={"p1": good})
    # replace p2 with invalid raw output
    b["passes"] = [builders.raw_opinion("p1", good), bad]
    dec, rep = _run(builders, b, tmp_path)
    assert dec.completeness == "partial"
    assert rep.completeness == "partial"
    assert any("p2" in canonical_json(item) for item in dec.missing)


def test_stance_never_flips_direction_and_compound_claim_only_confirms_subassertions(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    # Target P = interface/symbol exists. Claim stance=deny does not flip direction.
    claim = builders.claim_payload(
        cid="c1",
        statement="missing_call does not exist, so old clients fail",
        stance="deny",
        expected="not_holds",
        role="finding",
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
        extra_assertions=[
            {
                "assertion_id": "a2",
                "assertion_key": {
                    "predicate": "call_site_exists",
                    "object_refs": [
                        {"object_id": "file:app.py:new", "kind": "file", "revision": "head222", "locator": "app.py"}
                    ],
                    "params": {"callee": "old_client_call", "file": "app.py", "side": "new"},
                    "scope": "app.py",
                },
                "expected": "holds",
                "role": "consequence",
            }
        ],
    )
    out = builders.pass_payload([claim])
    cid = builders.stable_claim(snapshot, "p1", "c1")
    # Trusted checker refutes symbol_exists -> assertion expected not_holds verified_true.
    obs_a1 = builders.observation(obs_id="E1", claim_id=cid, assertion_id="a1", relation="refutes")
    # No evidence for a2 (unverified consequence).
    _, b = _bundle_for(
        builders,
        tmp_path,
        participants=("p1",),
        pass_outputs={"p1": out},
        observations=[obs_a1],
    )
    dec, rep = _run(builders, b, tmp_path)
    concs = {c.assertion_ids: c for c in rep.conclusions if c.kind == "assertion"}
    assert ("a1",) in concs
    assert ("a2",) in concs
    c1 = concs[("a1",)]
    c2 = concs[("a2",)]
    assert c1.verification == "verified_true"
    assert c1.display_status == "confirmed"
    assert c2.verification == "unsubstantiated"
    assert c2.display_status == "unsubstantiated"
    # Each assertion conclusion references exactly one claim/assertion and never
    # promotes the whole compound claim or the unverified consequence.
    for c in (c1, c2):
        assert len(c.claim_ids) == 1 and c.claim_ids[0] == cid
        assert len(c.assertion_ids) == 1
        assert c.assertion_view is not None
    assert c2.disposition not in ("must_fix", "suggest_fix", "verified_ignorable")
    assert c1.disposition != "verified_ignorable"


def test_minority_correct_with_direct_evidence_is_preserved(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    # Same formal anchor; opposite stances on "symbol exists".
    claim_a = builders.claim_payload(
        cid="c1",
        statement="missing_call exists",
        stance="affirm",
        expected="holds",
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
    )
    claim_b = builders.claim_payload(
        cid="c1",
        statement="missing_call does not exist",
        stance="deny",
        expected="not_holds",
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
    )
    out_a = builders.pass_payload([claim_a])
    out_b = builders.pass_payload([claim_b])
    cid_a = builders.stable_claim(snapshot, "p1", "c1")
    cid_b = builders.stable_claim(snapshot, "p2", "c1")
    # Direct trusted evidence supports p2's denial (refutes P); p1 has no support.
    obs_b = builders.observation(obs_id="E1", claim_id=cid_b, assertion_id="a1", relation="refutes")
    bundle = builders.bundle(
        "code_review",
        snapshot,
        expected=builders.participants(2, analyst=False),
        passes=[builders.raw_opinion("p1", out_a), builders.raw_opinion("p2", out_b)],
        observations=[obs_b],
        analyst={"planned": False, "status": "not_run", "skip_allowed": True},
    )
    parsed = parse_replay_bundle(bundle)
    dec = replay(
        parsed,
        profile_spec=builders.profile("code_review").spec,
        observation_provenance="host_internal",
    )
    rep = render(dec, parsed.policy)
    # Formal conflict preserves both sides and is not rejected/lost.
    conflicts = [c for c in rep.conflicts if c.kind == "fact" and c.validation == "formal"]
    assert conflicts
    sides = conflicts[0].sides
    assert {cid for side in sides for cid in side.claim_ids} == {cid_a, cid_b}
    assert conflicts[0].status == "open"
    pending_for_conflict = [
        p for p in rep.pending if conflicts[0].id in canonical_json(p.to_dict())
    ]
    assert pending_for_conflict
    assert pending_for_conflict[0].human_required is True
    # Minority claim p2 keeps its verified_true conclusion; dissent lists both sides.
    p2_conclusions = [c for c in rep.conclusions if cid_b in c.claim_ids]
    assert p2_conclusions and p2_conclusions[0].verification == "verified_true"
    assert rep.dissent
    assert {cid_a, cid_b} <= {cid for d in rep.dissent for cid in d.claim_ids}
    assert conflicts[0].id in p2_conclusions[0].conflict_ids
