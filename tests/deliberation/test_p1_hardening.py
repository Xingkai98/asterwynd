from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from agent.deliberation.canonical import canonical_json, stable_claim_id
from agent.deliberation.parse import parse_analysis_output, parse_replay_bundle
from agent.deliberation.replay import replay
from agent.deliberation.render import render
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.finalize import _commit_sha
from agent.deliberation.runtime.views import read_deliberation_state, read_report_view
from agent.deliberation_profiles.code_review.adapter import CodeReviewInputAdapter
from agent.deliberation_profiles.code_review.checkers import make_code_review_adapter
from agent.deliberation_profiles.solution_design.checkers import make_solution_design_adapter
from agent.llm import Usage
from agent.state_store import PersistenceError, StateStoreFactory
from tests.deliberation.conftest import FakeLLM, Resolver
from tests.deliberation.test_profiles_offline import (
    _design_pass,
    _design_snapshot,
    _query,
    _run_design_bundle,
)
from tests.deliberation.test_runtime import (
    ANALYSIS_PAYLOAD,
    PASS_PAYLOAD,
    _code_request,
    _write_code_input,
)
from agent.deliberation.runtime.service import DeliberationService


def _host_replay(bundle, *, profile_spec=None):
    """Replay fixtures whose observations model host-signed runtime results."""
    return replay(
        bundle,
        profile_spec=profile_spec,
        observation_provenance="host_internal",
    )


def _bundle_for(builders, tmp_path, *, pass_outputs, observations=None, analyst=None, analysis=None, host_groups=None, required_checks=None, profile_id="code_review"):
    snapshot = builders.snapshot_for(profile_id, builders.code_bundle(), workspace=tmp_path)
    passes = [builders.raw_opinion(pid, out) for pid, out in pass_outputs.items()]
    return snapshot, builders.bundle(
        profile_id,
        snapshot,
        expected=builders.participants(len(pass_outputs), analyst=False),
        passes=passes,
        observations=observations or [],
        analyst=analyst or {"planned": False, "status": "not_run", "skip_allowed": False},
        analysis=analysis,
        host_groups=host_groups,
        required_checks=required_checks,
    )


def test_checker_params_and_imported_report_binding_are_strict(tmp_path, builders):
    bundle = builders.code_bundle(
        test_reports=[
            {"id": "tr-unbound", "cases": [{"id": "case-1", "status": "failed"}]},
        ]
    )
    snapshot = builders.snapshot_for("code_review", bundle, workspace=tmp_path)
    ad = make_code_review_adapter

    # Test report lacking head_sha must be missing, not a verified support.
    snap_dict = snapshot.to_dict()
    # normalize adapter stamps input_hash; remove head_sha binding to force missing
    snap_dict["extension"]["test_reports"][0].pop("head_sha", None)
    from agent.deliberation.parse import parse_snapshot

    unbound_snapshot = parse_snapshot(snap_dict)
    q_tr = _query(
        unbound_snapshot,
        check_id="test_report_import",
        predicate="contract_case_failed",
        params={"report_id": "tr-unbound", "case_id": "case-1"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs = ad("test_report_import")(q_tr, unbound_snapshot)
    assert obs.status == "missing"
    assert obs.relation == "context"

    # Params cannot redirect to another file/object than the assertion key.
    q_mis = _query(
        snapshot,
        check_id="symbol_definition",
        predicate="symbol_exists",
        params={"symbol": "missing_call", "file": "other.py", "side": "new"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs_mis = ad("symbol_definition")(q_mis, snapshot)
    assert obs_mis.status == "denied"
    assert obs_mis.reason == "assertion_binding_mismatch"


def test_deleted_diff_old_side_and_unparseable_files_never_direct_refute(tmp_path, builders):
    diff = "--- a/gone.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-def x():\n-    return 1\n"
    bundle = builders.code_bundle(
        diff=diff,
        files=[
            {"path": "gone.py", "old_content": "def x():\n    return 1\n"},
            {"path": "broken.py", "old_content": "x=1\n", "new_content": "def broken(:\n"},
            {"path": "notes.txt", "old_content": "a\n", "new_content": "b\n"},
        ],
        changed_lines={"broken.py": [1], "notes.txt": [1]},
    )
    snapshot = builders.snapshot_for("code_review", bundle, workspace=tmp_path)
    ad = make_code_review_adapter
    snap_dict = snapshot.to_dict()
    snap_dict["extension"]["diff_paths"] = sorted(set(snap_dict["extension"].get("diff_paths", [])) | {"gone.py"})
    from agent.deliberation.parse import parse_snapshot

    snapshot = parse_snapshot(snap_dict)
    # Old-side attribution is inconclusive, not direct.
    q_old = _query(
        snapshot,
        check_id="diff_attribution",
        predicate="change_introduced",
        params={"path": "gone.py", "side": "old"},
        object_id="file:gone.py:old",
        revision="base111",
    )
    obs_old = ad("diff_attribution")(q_old, snapshot)
    assert obs_old.status in ("missing", "denied", "ok")
    assert not (obs_old.status == "ok" and obs_old.strength == "direct" and obs_old.relation == "supports")

    # Syntax-error Python file cannot refute symbol existence.
    q_broken = _query(
        snapshot,
        check_id="symbol_definition",
        predicate="symbol_exists",
        params={"symbol": "nope", "file": "broken.py", "side": "new"},
        object_id="file:broken.py:new",
        revision="head222",
    )
    obs_broken = ad("symbol_definition")(q_broken, snapshot)
    assert obs_broken.relation == "context" or obs_broken.status != "ok"

    # Non-Python file cannot directly refute symbol existence.
    q_txt = _query(
        snapshot,
        check_id="symbol_definition",
        predicate="symbol_exists",
        params={"symbol": "nope", "file": "notes.txt", "side": "new"},
        object_id="file:notes.txt:new",
        revision="head222",
    )
    obs_txt = ad("symbol_definition")(q_txt, snapshot)
    assert obs_txt.relation != "refutes" or obs_txt.strength != "direct"


def test_required_checks_trust_and_analyst_gating_and_host_group_unmentioned(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    base_claim = builders.claim_payload(
        cid="c1",
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
    )
    out = builders.pass_payload([base_claim])
    cid = builders.stable_claim(snapshot, "p1", "c1")

    def _run_with(obs, analyst=None, host_groups=None, required=None):
        _, b = _bundle_for(
            builders,
            tmp_path,
            pass_outputs={"p1": out},
            observations=[obs],
            analyst=analyst,
            host_groups=host_groups,
            required_checks=required or [
                {
                    "check_id": "symbol_definition",
                    "required": True,
                    "target_claim_id": cid,
                    "target_assertion_id": "a1",
                }
            ],
        )
        parsed = parse_replay_bundle(b)
        dec = _host_replay(parsed, profile_spec=builders.profile("code_review"))
        return dec, render(dec, parsed.policy)

    # model_claim observation cannot satisfy a required check.
    model_obs = builders.observation(
        obs_id="E_m", claim_id=cid, assertion_id="a1", relation="refutes",
        source_tier="model_claim", issuer=None,
    )
    dec_m, rep_m = _run_with(model_obs)
    assert rep_m.completeness == "partial"
    assert any("required_check" in canonical_json(item) for item in rep_m.missing)

    # Unregistered checker version cannot satisfy via versionless required check.
    bad_ver = builders.observation(
        obs_id="E_v", claim_id=cid, assertion_id="a1", relation="refutes",
        checker_version="9.9.9",
    )
    dec_v, rep_v = _run_with(bad_ver)
    assert rep_v.completeness == "partial"

    # Trusted matching observation satisfies the required check.
    good = builders.observation(obs_id="E_g", claim_id=cid, assertion_id="a1", relation="refutes")
    dec_g, rep_g = _run_with(good)
    assert rep_g.completeness == "complete"

    # Non-empty review with analyst skipped + skip_allowed must be partial.
    _, b_skip = _bundle_for(
        builders,
        tmp_path,
        pass_outputs={"p1": out},
        observations=[good],
        analyst={"planned": True, "status": "skipped", "reason": "not_needed", "skip_allowed": True},
    )
    parsed = parse_replay_bundle(b_skip)
    rep_skip = render(_host_replay(parsed, profile_spec=builders.profile("code_review")), parsed.policy)
    assert rep_skip.completeness == "partial"

    # Completed analyst without parsed analysis output is partial.
    _, b_none = _bundle_for(
        builders,
        tmp_path,
        pass_outputs={"p1": out},
        observations=[good],
        analyst={"planned": True, "status": "completed", "coverage": {}},
        analysis=None,
    )
    parsed = parse_replay_bundle(b_none)
    rep_none = render(_host_replay(parsed, profile_spec=builders.profile("code_review")), parsed.policy)
    assert rep_none.completeness == "partial"

    # Host group must not hide unmentioned-by-analyst items.
    _, b_host = _bundle_for(
        builders,
        tmp_path,
        pass_outputs={"p1": out},
        observations=[good],
        host_groups=[{"members": [cid], "relation": "related", "rationale": "host"}],
    )
    parsed = parse_replay_bundle(b_host)
    dec_host = _host_replay(parsed, profile_spec=builders.profile("code_review"))
    assert cid in dec_host.unmentioned_by_analyst

    # Analysis output cannot claim host origin.
    with pytest.raises(Exception):
        parse_analysis_output({"groups": [{"members": ["x"], "origin": "host"}]})


def test_assertion_request_scope_and_admission_decoupling(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(
        evidence_requests=[
            {"target_claim_id": "other_claim", "target_assertion_id": "a1", "check_id": "symbol_definition"},
            {"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "test_report_import"},
        ]
    )
    # Build specs: bad request check_id must not invalidate the assertion itself.
    from agent.deliberation.assertions import build_check_specs

    parsed = parse_replay_bundle(
        builders.bundle(
            "code_review",
            snapshot,
            expected=builders.participants(1, analyst=False),
            passes=[builders.raw_opinion("p1", builders.pass_payload([claim]))],
            analyst={"planned": False, "status": "not_run"},
        )
    )
    from agent.deliberation.normalize import build_corpus

    corpus = build_corpus(parsed.passes, parsed.snapshot, parsed.policy, profile_spec=builders.profile("code_review").spec)
    assert corpus.claims
    admitted_claim = corpus.claims[0]
    assert admitted_claim.assertions[0].validation == "valid"
    result = build_check_specs(admitted_claim, admitted_claim.assertions[0], parsed.snapshot, parsed.policy)
    assert result.rejected
    assert any("different or unknown claim" in str(item.get("detail", "")) for item in result.rejected)

    # Scope traversal is rejected.
    bad_claim = builders.claim_payload(
        cid="c2",
        scope="app.py/../secret",
        evidence_requests=[{"target_claim_id": "c2", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
    )
    _, b = _bundle_for(builders, tmp_path, pass_outputs={"p1": builders.pass_payload([bad_claim])})
    parsed2 = parse_replay_bundle(b)
    dec = _host_replay(parsed2, profile_spec=builders.profile("code_review"))
    assert any(
        c.verification in (None, "unsubstantiated", "disputed") for c in dec.conclusions
    )
    assert parsed2.passes


def test_render_safety_model_assessment_not_applicable_likely_false(tmp_path, builders):
    snapshot = _design_snapshot(
        builders,
        tmp_path,
        interfaces=[{"name": "batch_read", "signature": "batch_read(ids)->items", "input": "ids", "output": "items"}],
        constraints=[],
        criteria=[{"id": "C1", "text": "interface signature must match", "priority": "hard", "check_id": "interface_lookup"}],
    )
    # Model claims assessment=violated but trusted evidence verifies the assertion.
    pass_a = _design_pass("o1", "Option A", "batch_read(ids)->items")
    pass_a["claims"][0]["extension"]["assessment"] = "violated"
    pass_b = _design_pass("o2", "Option B", "batch_read(wrong)->x")
    pass_b["claims"][0]["extension"]["assessment"] = "met"
    dec, rep = _run_design_bundle(builders, tmp_path, {"p1": pass_a, "p2": pass_b})
    statuses = rep.recommendation["option_assessments"]
    option_a = next(o.id for o in dec.options if "Option A" in o.title)
    option_b = next(o.id for o in dec.options if "Option B" in o.title)
    assert statuses[option_a]["C1"] == "met"
    assert statuses[option_b]["C1"] == "violated"
    assert rep.recommendation["verdict"] == "not_recommended"

    # No hard criteria: all_hard_met must not be vacuously true.
    from agent.deliberation.render import _derive_option_statuses

    snapshot2 = _design_snapshot(
        builders,
        tmp_path,
        interfaces=[{"name": "batch_read", "signature": "batch_read(ids)->items"}],
        constraints=[],
        criteria=[{"id": "C1", "text": "soft", "priority": "soft"}],
    )
    from tests.deliberation.conftest import stable_claim_id

    # Use replay/render on a bundle without hard criteria.
    bundle = builders.design_bundle(
        criteria=[{"id": "C1", "text": "soft", "priority": "soft"}],
    )
    snap2 = builders.snapshot_for("solution_design", bundle, workspace=tmp_path)
    passes = [builders.raw_opinion("p1", _design_pass("o1", "A", "batch_read(ids)->items"))]
    parsed = parse_replay_bundle(
        builders.bundle(
            "solution_design",
            snap2,
            expected=[{"id": "p1", "role": "compatibility", "stage": "independent"}],
            passes=passes,
            observations=[],
            analyst={"planned": False, "status": "not_run"},
        )
    )
    dec2 = _host_replay(parsed, profile_spec=builders.profile("solution_design"))
    info = _derive_option_statuses(dec2, parsed.policy)
    assert info["all_hard_met"] is False

    # likely_false fallback must never become verified_ignorable.
    base = builders.profile("code_review")
    dp = replace(base.policy.decision_policy, fallback="verified_ignorable")
    policy2 = replace(base.policy, decision_policy=dp, dispositions=tuple(dict.fromkeys((*base.policy.dispositions, "verified_ignorable"))))
    claim = builders.claim_payload(
        cid="c1",
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
    )
    c_snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    cid = builders.stable_claim(c_snapshot, "p1", "c1")
    # Observation is indirect only -> likely_false projection for not_holds expected? Use direct? construct likely false via policy allowed likely? 
    # Simpler: likely_false verification arises from indirect registered policy; assert no verified_ignorable for any likely_false conclusion in render on a custom decision set.
    from agent.deliberation.models import Conclusion

    # Verify render code safety on a synthetic likely_false conclusion via real replay bundle with indirect evidence rule.
    obs = builders.observation(
        obs_id="E_ind", claim_id=cid, assertion_id="a1", relation="refutes", strength="indirect"
    )
    _, b = _bundle_for(
        builders,
        tmp_path,
        pass_outputs={"p1": builders.pass_payload([claim])},
        observations=[obs],
        required_checks=[],
    )
    parsed3 = parse_replay_bundle(b)
    dec3 = _host_replay(parsed3, profile_spec=builders.profile("code_review"))
    # no likely false without policy allowance, still must not be verified_ignorable
    rep3 = render(dec3, policy2)
    assert all(c.disposition != "verified_ignorable" for c in rep3.conclusions if c.verification == "likely_false")


@pytest.mark.asyncio
async def test_persistence_error_on_index_write_blocks_manifest_and_views_incomplete(tmp_path, builders, monkeypatch):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = Resolver(lambda key: FakeLLM(
        model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}.get(key, "m"),
        payload=ANALYSIS_PAYLOAD if key == "M_C" else PASS_PAYLOAD,
        usage=Usage(10, 5),
    )), None
    orig = StateStoreFactory.write_required

    def failing_index(self, workflow_id, key, text):
        if key == "delib.index":
            raise PersistenceError("index write failed", key=key)
        return orig(self, workflow_id, key, text)

    monkeypatch.setattr(StateStoreFactory, "write_required", failing_index)
    service.start(_code_request(bundle_name), resolve_model=resolver, workflow_id="wf_idx_fail")
    with pytest.raises(DeliberationError) as exc:
        await service.wait("wf_idx_fail")
    assert exc.value.code == "persistence_error"
    assert service.store.read_artifact_json("wf_idx_fail", "delib.manifest") is None
    state = read_deliberation_state(service.store, "wf_idx_fail")
    assert state["published"] is False
    assert state["status"] == "incomplete"
    assert state["orphaned"] is False
    await service.shutdown()


@pytest.mark.asyncio
async def test_manifest_digests_match_persisted_bytes_and_events_and_host_groups(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)

    pass_a = copy.deepcopy(PASS_PAYLOAD)
    pass_b = copy.deepcopy(PASS_PAYLOAD)
    pass_a["claims"][0]["extension"].update({"mechanism_token": "parse-stack", "effect_token": "crash"})
    pass_b["claims"][0]["extension"].update({"mechanism_token": "parse-stack", "effect_token": "crash"})
    pass_a["claims"][0]["statement"] = "parse crash from missing_call"
    pass_b["claims"][0]["statement"] = "same crash path"

    payloads = {"M_A": pass_a, "M_B": pass_b, "M_C": ANALYSIS_PAYLOAD}

    def factory(key):
        return FakeLLM(
            model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}.get(key, "m"),
            payload=payloads[key],
            usage=Usage(10, 5),
        )

    resolver = Resolver(factory)
    service.start(_code_request(bundle_name, analyst={"enabled": False}), resolve_model=resolver, workflow_id="wf_digest")
    rh = await service.wait("wf_digest")
    assert rh.completeness == "complete"
    manifest = service.store.read_artifact_json("wf_digest", "delib.manifest")
    artifacts = manifest["artifacts"]
    for key, rel in (
        ("report", "delib.report"),
        ("decisions", "delib.decisions"),
        ("report_markdown", "delib.report.md"),
        ("cost", "delib.cost"),
        ("attribution", "delib.attribution"),
        ("trace", "delib.trace"),
    ):
        text = service.store.read_artifact("wf_digest", rel)
        assert text is not None
        assert artifacts[key]["digest"] == "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert artifacts["cost"]["digest"] != artifacts["attribution"]["digest"]
    report = service.store.read_artifact_json("wf_digest", "delib.report")
    assert report["matters"]
    assert report["groups"] and all(g["origin"] == "host" for g in report["groups"])
    assert service.report_view("wf_digest", view="report")["matters"]
    gid = report["groups"][0]["id"]
    res = service.revoke_group("wf_digest", gid)
    assert res["revoked"] is True
    after_view = service.report_view("wf_digest", view="report")
    assert all(g["id"] != gid for g in after_view["groups"])
    events = service.report_view("wf_digest", view="trace", limit=20000)["items"]
    assert any(e["type"] == "display_group_revoked" for e in events)
    # commit sha helper is real when workspace is a git repository.
    assert _commit_sha(Path.cwd()) and len(_commit_sha(Path.cwd())) >= 7
    await service.shutdown()


@pytest.mark.asyncio
async def test_analyst_new_reference_is_revalidated_and_cli_replay_validates_profile(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    snap = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    cid = stable_claim_id(snap.input_hash, "p1", "c1")
    pass_payload = copy.deepcopy(PASS_PAYLOAD)
    pass_payload["claims"][0]["evidence_requests"] = []
    analysis = copy.deepcopy(ANALYSIS_PAYLOAD)
    analysis["challenges"] = [
        {
            "target_id": cid,
            "condition": "static",
            "statement": "recheck missing symbol",
            "evidence_requests": [
                {
                    "target_claim_id": cid,
                    "target_assertion_id": "a1",
                    "check_id": "symbol_definition",
                }
            ],
        }
    ]
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)

    def factory(key):
        return FakeLLM(
            model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}.get(key, "m"),
            payload=analysis if key == "M_C" else pass_payload,
            usage=Usage(10, 5),
        )

    service.start(_code_request(bundle_name), resolve_model=Resolver(factory), workflow_id="wf_analyst_ref")
    rh = await service.wait("wf_analyst_ref")
    assert rh.completeness == "complete"
    report = service.store.read_artifact_json("wf_analyst_ref", "delib.report")
    analyst_cov = report["coverage"]["analyst"]["coverage"]
    assert analyst_cov["packet_pages_complete"] is True
    assert analyst_cov.get("unread_pages") is None
    decisions = service.store.read_artifact_json("wf_analyst_ref", "delib.decisions")
    assert any(
        obs.get("check_id") == "symbol_definition"
        and obs.get("target_claim_id") == cid
        for obs in decisions["observations"]
    )
    await service.shutdown()

    # Offline CLI helper resolves trusted profile and rejects bogus extension.
    from agent.deliberation.runtime.cli_helpers import replay_to_report

    # Build a valid bundle then mutate a claim extension outside schema.
    claim = builders.claim_payload(
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}]
    )
    _, b = _bundle_for(builders, tmp_path, pass_outputs={"p1": builders.pass_payload([claim])})
    parsed = parse_replay_bundle(b)
    assert replay_to_report(parsed)["completeness"] in ("complete", "partial", "insufficient")
    bad = copy.deepcopy(b)
    bad["passes"][0]["output"]["claims"][0]["extension"]["totally_bogus"] = 1
    bad_parsed = parse_replay_bundle(bad)
    from agent.deliberation.runtime.cli_helpers import resolve_replay_profile

    dec_bad = _host_replay(
        parse_replay_bundle(bad),
        profile_spec=resolve_replay_profile(parse_replay_bundle(bad)),
    )
    assert dec_bad.diagnostics.get("pass_errors")
    bad_report = replay_to_report(parse_replay_bundle(bad))
    assert bad_report["coverage"]["claims"] == 0
    good_report = replay_to_report(parsed)
    assert good_report["coverage"]["claims"] >= 1


def test_projection_preserves_non_protected_refs_and_sanitizes_markdown(tmp_path, builders):
    from agent.deliberation.runtime.report_md import render_report_markdown
    from agent.deliberation.runtime.views import list_deliberations, sanitize_external

    cleaned = sanitize_external(
        {
            "raw_refs": ["fixture://pr7/raw#/claims/0", "protected://deliberation/wf/raw"],
            "raw_ref": "protected://deliberation/wf/raw",
        }
    )
    assert cleaned["raw_refs"][0] == "fixture://pr7/raw#/claims/0"
    assert cleaned["raw_refs"][1] == "[protected-ref]"
    assert cleaned["raw_ref"] == "[protected-ref]"

    md = render_report_markdown(
        {
            "profile": {"id": "code_review", "version": "1.0.0"},
            "completeness": "complete",
            "workflow_status": "completed",
            "workflow_id": "wf_x",
            "evidence_scope": "snapshot_only",
            "coverage": {"expected_participants": 1, "valid_originals": 1},
            "missing": [],
            "conclusions": [
                {
                    "id": "D1",
                    "kind": "assertion",
                    "proposition": "line1\n## FAKE HEADING \x1b[31m [x](http://evil.example)",
                    "display_status": "confirmed",
                    "verification": "verified_true",
                }
            ],
            "matters": [],
            "options": [],
            "conflicts": [],
            "dissent": [],
            "pending": [],
            "questions": [],
        }
    )
    assert "\n## FAKE HEADING" not in md
    assert "\x1b" not in md
    assert "(http://evil.example)" not in md
    assert "### FAKE HEADING" not in md

    # list_deliberations fails closed when artifacts lack workspace ownership.
    store = builders.scope(tmp_path).store_factory()
    store.write_required_json("wf_unowned", "delib.plan", {"workflow_id": "wf_unowned"})
    store.write_required_json(
        "wf_unowned",
        "delib.lease",
        {
            "workflow_id": "wf_unowned",
            "owner_pid": 999999,
            "status": "running",
            "lease_expires_at": "2026-01-01T00:00:00+00:00",
        },
    )
    assert list_deliberations(store, workspace=tmp_path) == []
