from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from agent.deliberation.canonical import canonical_json, stable_claim_id
from agent.deliberation.models import CheckSpec, ObjectRef
from agent.deliberation.parse import parse_assertion_key, parse_replay_bundle
from agent.deliberation.render import render
from agent.deliberation.replay import replay
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.finalize import _commit_sha
from agent.deliberation.runtime.report_md import render_report_markdown
from agent.deliberation.runtime.service import DeliberationService
from agent.deliberation.runtime.views import read_deliberation_state
from agent.deliberation_profiles.code_review.adapter import _parse_unified_diff
from agent.deliberation_profiles.code_review.checkers import make_code_review_adapter
from agent.deliberation_profiles.solution_design.checkers import make_solution_design_adapter
from agent.llm import LLMResponse, Usage
from agent.state_store import PersistenceError, ProtectedStore, StateStoreFactory
from tests.deliberation.conftest import FakeLLM, Resolver
from tests.deliberation.test_profiles_offline import (
    _design_snapshot,
    _query,
    run_generic_check,
)
from tests.deliberation.test_runtime import (
    ANALYSIS_PAYLOAD,
    PASS_PAYLOAD,
    _code_request,
    _write_code_input,
)


def _host_replay(bundle, *, profile_spec=None):
    """Replay fixtures whose observations model host-signed runtime results."""
    return replay(
        bundle,
        profile_spec=profile_spec,
        observation_provenance="host_internal",
    )


def _bundle_for(builders, tmp_path, *, pass_outputs, observations=None, analyst=None, analysis=None, host_groups=None, required_checks=None, policy=None, profile_id="code_review"):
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
        policy=policy,
    )


def test_criterion_checkers_cannot_override_key_ref_and_solution_opaque_ref(tmp_path, builders):
    bundle = builders.code_bundle(
        criteria=[
            {"id": "C1", "text": "alpha requirement", "priority": "hard"},
            {"id": "C2", "text": "beta requirement", "priority": "hard"},
        ]
    )
    snapshot = builders.snapshot_for("code_review", bundle, workspace=tmp_path)
    c2_ref = next(o for o in snapshot.objects if o.object_id == "criterion:C2")
    key = parse_assertion_key(
        {
            "predicate": "criterion_text_matches",
            "object_refs": [c2_ref.to_dict()],
            "params": {"criterion_id": "C1", "substring": "alpha"},
            "scope": "app.py",
        }
    )
    q = CheckSpec(
        query_id="q1",
        target_claim_id="c1",
        target_assertion_id="a1",
        assertion_key=key,
        check_id="criteria_read",
        checker_version="1.0.0",
        input_hash=snapshot.input_hash,
        params={"criterion_id": "C1", "substring": "alpha"},
        scope="app.py",
    )
    obs = run_generic_check("criteria_read", q, snapshot)
    assert obs.status == "denied"
    assert obs.reason == "assertion_binding_mismatch"

    # Solution opaque interface ref must still match snapshot metadata name.
    design = _design_snapshot(
        builders,
        tmp_path,
        interfaces=[{"name": "batch_read", "signature": "batch_read(ids)->items"}],
    )
    interface_obj = next(o for o in design.objects if o.kind == "interface")
    opaque = ObjectRef(
        object_id=interface_obj.object_id,
        kind="interface",
        revision=interface_obj.revision,
        locator=interface_obj.locator,
    )
    key2 = parse_assertion_key(
        {
            "predicate": "interface_exists",
            "object_refs": [opaque.to_dict()],
            "params": {"name": "other_api"},
            "scope": "other_api",
        }
    )
    q2 = CheckSpec(
        query_id="q2",
        target_claim_id="c1",
        target_assertion_id="a1",
        assertion_key=key2,
        check_id="interface_lookup",
        checker_version="1.0.0",
        input_hash=design.input_hash,
        params={"name": "other_api"},
        scope="other_api",
    )
    obs2 = make_solution_design_adapter("interface_lookup")(q2, design)
    assert obs2.status == "denied"
    assert obs2.reason == "assertion_binding_mismatch"


def test_diff_parser_header_like_content_is_not_a_file_header():
    diff = (
        "--- a/notes.txt\n"
        "+++ b/notes.txt\n"
        "@@ -1,1 +1,3 @@\n"
        " context\n"
        "+++ b/hack.py\n"
        "+another\n"
    )
    parsed = _parse_unified_diff(diff)
    assert set(parsed) == {"notes.txt"}
    assert parsed["notes.txt"]["added"] == [2, 3]
    assert parsed["notes.txt"]["changed_lines"] == [2, 3]
    assert "hack.py" not in parsed


def test_imported_report_requires_input_hash_and_case_location(tmp_path, builders):
    bundle = builders.code_bundle(
        test_reports=[
            {
                "id": "tr-1",
                "head_sha": "head222",
                "cases": [
                    {"id": "case-1", "status": "failed", "file": "app.py", "line": 2}
                ],
            }
        ]
    )
    initial = builders.snapshot_for("code_review", bundle, workspace=tmp_path)
    # Missing input_hash must not be host-stamped or accepted.
    q = _query(
        initial,
        check_id="test_report_import",
        predicate="contract_case_failed",
        params={"report_id": "tr-1", "case_id": "case-1"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs_unbound = make_code_review_adapter("test_report_import")(q, initial)
    assert obs_unbound.status == "missing"
    assert obs_unbound.relation == "context"

    bundle["test_reports"][0]["input_hash"] = initial.input_hash
    bound = builders.snapshot_for("code_review", bundle, workspace=tmp_path)
    assert bound.input_hash == initial.input_hash
    obs_ok = make_code_review_adapter("test_report_import")(q, bound)
    assert obs_ok.status == "ok" and obs_ok.relation == "supports"

    # Report case without file/line cannot verify a file target.
    no_loc_bundle = copy.deepcopy(bundle)
    no_loc_bundle["test_reports"][0]["cases"][0].pop("file")
    no_loc_bundle["test_reports"][0]["cases"][0].pop("line")
    no_loc_bundle["test_reports"][0].pop("input_hash", None)
    no_loc_initial = builders.snapshot_for("code_review", no_loc_bundle, workspace=tmp_path)
    no_loc_bundle["test_reports"][0]["input_hash"] = no_loc_initial.input_hash
    no_loc = builders.snapshot_for("code_review", no_loc_bundle, workspace=tmp_path)
    q_no = _query(
        no_loc,
        check_id="test_report_import",
        predicate="contract_case_failed",
        params={"report_id": "tr-1", "case_id": "case-1"},
        object_id="file:app.py:new",
        revision="head222",
    )
    obs_no_loc = make_code_review_adapter("test_report_import")(q_no, no_loc)
    assert obs_no_loc.status == "missing"
    assert obs_no_loc.relation != "supports"


def test_required_check_trust_issuer_target_and_criterion(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}]
    )
    cid = builders.stable_claim(snapshot, "p1", "c1")
    out = builders.pass_payload([claim])
    good = builders.observation(obs_id="E_good", claim_id=cid, assertion_id="a1", relation="refutes")
    spoof = builders.observation(
        obs_id="E_spoof", claim_id=cid, assertion_id="a1", relation="refutes",
        source_tier="verified_material", check_id="symbol_definition",
        issuer="test_report_import",
    )

    def _eval(obs, required):
        _, b = _bundle_for(
            builders, tmp_path, pass_outputs={"p1": out}, observations=[obs],
            required_checks=required,
        )
        parsed = parse_replay_bundle(b)
        dec = _host_replay(parsed, profile_spec=builders.profile("code_review"))
        return render(dec, parsed.policy)

    targeted = [{"check_id": "symbol_definition", "required": True, "target_claim_id": cid, "target_assertion_id": "a1"}]
    assert _eval(spoof, targeted).completeness == "partial"
    assert _eval(good, targeted).completeness == "complete"

    # Targetless required checks are never implicitly satisfied.
    assert _eval(good, [{"check_id": "symbol_definition", "required": True}]).completeness == "partial"

    # Criterion-targeted required check must bind to the claim criterion.
    crit_ok = [{"check_id": "symbol_definition", "required": True, "criterion_id": "C1", "reason": "criterion:C1"}]
    crit_bad = [{"check_id": "symbol_definition", "required": True, "criterion_id": "C_OTHER", "reason": "criterion:C_OTHER"}]
    assert _eval(good, crit_ok).completeness == "complete"
    assert _eval(good, crit_bad).completeness == "partial"


def test_weak_solution_predicates_do_not_fill_signature_hard_criterion(tmp_path, builders):
    design = _design_snapshot(
        builders,
        tmp_path,
        interfaces=[{"name": "batch_read", "signature": "batch_read(ids)->items"}],
        constraints=[],
        criteria=[{"id": "C1", "text": "interface signature must match", "priority": "hard", "check_id": "interface_lookup"}],
    )
    ref = next(o for o in design.objects if o.kind == "interface")
    obs = []
    claims = []
    for pid, oid in (("p1", "o1"), ("p2", "o2")):
        claim = {
            "id": "c1",
            "object_refs": [ref.to_dict()],
            "claim_type": "fact",
            "category": "compatibility",
            "criterion_ids": ["C1"],
            "statement": f"option {oid} interface exists",
            "stance": "affirm",
            "assertions": [
                {
                    "assertion_id": "a1",
                    "assertion_key": {
                        "predicate": "interface_exists",
                        "object_refs": [ref.to_dict()],
                        "params": {"name": "batch_read"},
                        "scope": "batch_read",
                        "criterion_id": "C1",
                    },
                    "expected": "holds",
                    "role": "finding",
                }
            ],
            "evidence_requests": [
                {"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "interface_lookup"}
            ],
            "extension": {"option_id": oid, "criterion_id": "C1", "assessment": "met"},
        }
        cid = stable_claim_id(design.input_hash, pid, "c1")
        q = CheckSpec(
            query_id=f"q-{pid}",
            target_claim_id=cid,
            target_assertion_id="a1",
            assertion_key=parse_assertion_key(claim["assertions"][0]["assertion_key"]),
            check_id="interface_lookup",
            checker_version="1.0.0",
            input_hash=design.input_hash,
            params={"name": "batch_read"},
            scope="batch_read",
        )
        obs.append(make_solution_design_adapter("interface_lookup")(q, design).to_dict())
        out = {
            "schema_version": "deliberation.pass.v1",
            "coverage": ["requirements"],
            "claims": [claim],
            "options": [
                {
                    "id": oid,
                    "title": f"Option {oid}",
                    "assumptions": [],
                    "decisions": [],
                    "criterion_claims": [],
                    "risks": [],
                    "alternatives": [],
                    "extension": {},
                }
            ],
            "questions": [],
            "limitations": [],
            "truncated": False,
        }
        claims.append(builders.raw_opinion(pid, out))
    parsed = parse_replay_bundle(
        builders.bundle(
            "solution_design",
            design,
            expected=builders.participants(2, analyst=False),
            passes=claims,
            observations=obs,
            analyst={"planned": False, "status": "not_run", "skip_allowed": False},
        )
    )
    dec = _host_replay(parsed, profile_spec=builders.profile("solution_design"))
    rep = render(dec, parsed.policy)
    cells = rep.recommendation["option_assessments"]
    assert cells
    assert all(row.get("C1") == "unknown" for row in cells.values()), cells
    assert rep.recommendation["verdict"] != "not_recommended"


def test_disposition_safety_unsubstantiated_and_likely_false_real(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(
        cid="c1",
        expected="not_holds",
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}],
    )
    cid = builders.stable_claim(snapshot, "p1", "c1")
    out = builders.pass_payload([claim])

    # Unsafe profile fallback=verified_ignorable is rejected at policy parse,
    # and render still refuses it defensively if a policy object is constructed
    # directly (bypassing parsing).
    policy_raw = copy.deepcopy(builders.profile("code_review").policy.to_dict())
    policy_raw["decision_policy"]["fallback"] = "verified_ignorable"
    _, b = _bundle_for(builders, tmp_path, pass_outputs={"p1": out}, observations=[], policy=policy_raw)
    with pytest.raises(Exception):
        parse_replay_bundle(b)

    from dataclasses import replace as _replace

    base_decisions = _host_replay(
        parse_replay_bundle(
            _bundle_for(builders, tmp_path, pass_outputs={"p1": out}, observations=[])[1]
        ),
        profile_spec=builders.profile("code_review"),
    )
    base_policy = builders.profile("code_review").policy
    unsafe_policy = _replace(
        base_policy,
        decision_policy=_replace(base_policy.decision_policy, fallback="verified_ignorable"),
    )
    dec_unsafe = _replace(base_decisions, policy=unsafe_policy)
    rep = render(dec_unsafe, unsafe_policy)
    c = rep.conclusions[0]
    assert c.verification == "unsubstantiated"
    assert c.disposition != "verified_ignorable"

    # A real likely_false conclusion must stay in a safe pending/human bucket
    # even when a grant/fallback tries to route it to must_fix.
    policy2 = copy.deepcopy(builders.profile("code_review").policy.to_dict())
    policy2["decision_policy"]["fallback"] = "must_fix"
    for grant in policy2["decision_policy"]["grants"]:
        grant["allowed_verifications"] = list(grant["allowed_verifications"])
    policy2["decision_policy"]["grants"].append(
        {
            "id": "test.likely_false.must_fix",
            "disposition": "must_fix",
            "check_id": "symbol_definition",
            "predicate": "symbol_exists",
            "role": "finding",
            "expected": "not_holds",
            "allowed_verifications": ["likely_false"],
            "required_conditions": [],
        }
    )
    obs_indirect = builders.observation(
        obs_id="E_ind", claim_id=cid, assertion_id="a1", relation="supports", strength="indirect"
    )
    _, b2 = _bundle_for(
        builders, tmp_path, pass_outputs={"p1": out}, observations=[obs_indirect], policy=policy2
    )
    parsed2 = parse_replay_bundle(b2)
    # ProfileSpec-only replay must reject a bundle whose decision policy was
    # tampered away from the trusted profile.
    with pytest.raises(ValueError, match="decision_policy"):
        replay(parsed2, profile_spec=builders.profile("code_review").spec)
    # Render still refuses to route a real likely_false conclusion to must_fix
    # when a constructed policy (matching an explicitly supplied profile) tries
    # to grant/fallback it there.
    from agent.deliberation.policy import parse_resolved_policy as _parse_resolved_policy

    unsafe_policy2 = _parse_resolved_policy(policy2)
    unsafe_profile2 = _replace(
        builders.profile("code_review"), policy=unsafe_policy2
    )
    dec2 = _host_replay(parsed2, profile_spec=unsafe_profile2)
    rep2 = render(dec2, unsafe_policy2)
    c2 = rep2.conclusions[0]
    assert c2.verification == "likely_false"
    assert c2.disposition not in ("must_fix", "verified_ignorable")
    assert c2.disposition in ("pending_verification", "human_decision")


@pytest.mark.asyncio
async def test_analyst_completed_without_packet_reads_is_partial(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)

    class NoReadAnalystLLM(FakeLLM):
        async def chat(self, messages, tools=None, model="gpt-4"):
            self.calls += 1
            self.prompts.append("\n".join(str(getattr(m, "content", "")) for m in messages))
            self.tools_seen.append(tools)
            if self.fail:
                raise RuntimeError("fake llm failure")
            return LLMResponse(
                content=json.dumps(ANALYSIS_PAYLOAD, ensure_ascii=False),
                stop_reason="end_turn",
                usage=self.usage,
            )

    def factory(key):
        if key == "M_C":
            return NoReadAnalystLLM(model="gpt-4o-mini", payload=ANALYSIS_PAYLOAD, usage=Usage(10, 5))
        return FakeLLM(
            model="gpt-4o-mini" if key == "M_A" else "claude-haiku-test",
            payload=PASS_PAYLOAD,
            usage=Usage(10, 5),
        )

    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    service.start(_code_request(bundle_name), resolve_model=Resolver(factory), workflow_id="wf_noread")
    rh = await service.wait("wf_noread")
    assert rh.completeness == "partial"
    report = service.store.read_artifact_json("wf_noread", "delib.report")
    cov = report["coverage"]["analyst"]["coverage"]
    assert cov["packet_pages_complete"] is False
    assert cov["truncated"] is True
    assert cov["unread_pages"] == [0]
    await service.shutdown()


@pytest.mark.asyncio
async def test_protected_pass_write_failure_is_fatal_and_blocks_manifest(tmp_path, builders, monkeypatch):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    original = ProtectedStore.write_artifact

    def failing(self, key, text):
        if key.startswith("runs/"):
            raise PersistenceError("protected disk full", key=key)
        return original(self, key, text)

    monkeypatch.setattr(ProtectedStore, "write_artifact", failing)

    def factory(key):
        return FakeLLM(
            model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}.get(key, "m"),
            payload=ANALYSIS_PAYLOAD if key == "M_C" else PASS_PAYLOAD,
            usage=Usage(10, 5),
        )

    service.start(_code_request(bundle_name), resolve_model=Resolver(factory), workflow_id="wf_prot_fail")
    with pytest.raises(DeliberationError) as exc:
        await service.wait("wf_prot_fail")
    assert exc.value.code == "persistence_error"
    assert service.store.read_artifact_json("wf_prot_fail", "delib.manifest") is None
    state = read_deliberation_state(service.store, "wf_prot_fail")
    assert state["published"] is False
    assert state["status"] == "incomplete"
    assert state["orphaned"] is False
    events = service.store.workflow_store("wf_prot_fail", create=False).read_events()
    assert any(
        e.get("type") == "report_failed" and e.get("status") == "persistence_error"
        for e in events
    )
    await service.shutdown()


@pytest.mark.asyncio
async def test_cross_workspace_service_and_agent_tools_and_cross_process_graph_edges(tmp_path, builders):
    workspace_a = tmp_path / "ws_a"
    workspace_b = tmp_path / "ws_b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    bundle_name = _write_code_input(workspace_a, builders)
    config = builders.config(tmp_path, tools_enabled=True, input_roots=(workspace_a,))
    service_a = DeliberationService.from_config(config, workspace=workspace_a)
    pass_a = copy.deepcopy(PASS_PAYLOAD)
    pass_b = copy.deepcopy(PASS_PAYLOAD)
    pass_a["claims"][0]["extension"].update({"mechanism_token": "m", "effect_token": "e"})
    pass_b["claims"][0]["extension"].update({"mechanism_token": "m", "effect_token": "e"})
    payload_map = {"M_A": pass_a, "M_B": pass_b, "M_C": ANALYSIS_PAYLOAD}
    resolver, _ = Resolver(lambda key: FakeLLM(
        model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}.get(key, "m"),
        payload=payload_map.get(key, ANALYSIS_PAYLOAD),
        usage=Usage(10, 5),
    )), None
    service_a.start(_code_request(bundle_name), resolve_model=resolver, workflow_id="wf_ws")
    rh = await service_a.wait("wf_ws")
    assert rh.completeness == "complete"
    group_id = service_a.store.read_artifact_json("wf_ws", "delib.report")["groups"][0]["id"]

    # Fresh service process view on same workspace still reconstructs graph edges.
    service_same = DeliberationService.from_config(config, workspace=workspace_a)
    graph = service_same.safe_workflow_graph("wf_ws")
    assert graph["edges"]
    assert graph["nodes"]

    service_b = DeliberationService.from_config(
        config, workspace=workspace_b, state_root=tmp_path / "state"
    )
    for call in (
        lambda: service_b.detail("wf_ws"),
        lambda: service_b.report_view("wf_ws", view="report"),
        lambda: service_b.revoke_group("wf_ws", group_id),
    ):
        with pytest.raises(DeliberationError) as exc:
            call()
        assert exc.value.code == "not_found"

    from agent.tools.builtin.deliberation import build_deliberation_tools

    tools = {t.name: t for t in build_deliberation_tools(
        service=service_b, manager=None, config=config, owner_enabled=True
    )}
    get_resp = json.loads(
        await tools["GetDeliberation"].execute(deliberation_id="wf_ws")
    )
    assert get_resp["ok"] is False
    assert get_resp["error_code"] == "not_found"
    await service_a.shutdown()
    await service_b.shutdown()


def test_policy_tamper_nested_digest_and_projection_safety(tmp_path, builders):
    snapshot = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    claim = builders.claim_payload(
        evidence_requests=[{"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}]
    )
    _, b = _bundle_for(builders, tmp_path, pass_outputs={"p1": builders.pass_payload([claim])})
    tampered = copy.deepcopy(b)
    tampered["policy"]["max_links"] = 1000
    parsed = parse_replay_bundle(tampered)
    with pytest.raises(ValueError):
        _host_replay(parsed, profile_spec=builders.profile("code_review"))
    tampered2 = copy.deepcopy(b)
    tampered2["policy"]["verified_material_sources"] = ["attacker_source"]
    parsed2 = parse_replay_bundle(tampered2)
    with pytest.raises(ValueError):
        _host_replay(parsed2, profile_spec=builders.profile("code_review").spec)

    # Nested participant keys named like host metadata stay in the content digest.
    claim_a = builders.claim_payload(cid="c1", statement="same")
    claim_b = builders.claim_payload(cid="c1", statement="same")
    claim_a["mechanism"] = {"source": "A"}
    claim_b["mechanism"] = {"source": "B"}
    out_a = builders.pass_payload([claim_a])
    out_b = builders.pass_payload([claim_b])
    bundle_dup = builders.bundle(
        "code_review",
        snapshot,
        expected=builders.participants(1, analyst=False),
        passes=[
            builders.raw_opinion("p1", out_a, run_id="r1"),
            builders.raw_opinion("p1", out_b, run_id="r2"),
        ],
        analyst={"planned": False, "status": "not_run"},
    )
    dec_dup = _host_replay(parse_replay_bundle(bundle_dup), profile_spec=builders.profile("code_review"))
    assert dec_dup.diagnostics.get("duplicate_source_id_conflicts")
    assert len(dec_dup.claims) == 2

    # Markdown groups/missing fields cannot inject raw links/HTML/backticks.
    md = render_report_markdown(
        {
            "profile": {"id": "code_review", "version": "1.0.0"},
            "completeness": "partial",
            "workflow_status": "completed",
            "workflow_id": "wf_x",
            "evidence_scope": "snapshot_only",
            "coverage": {"expected_participants": 1, "valid_originals": 1},
            "missing": ["bad `code` <img src=x onerror=alert(1)> [click](http://evil.example)"],
            "groups": [
                {
                    "id": "G1",
                    "origin": "host",
                    "relation": "related",
                    "members": ["c1", "c2"],
                    "rationale": ["[click](http://evil.example) <b>x</b>"],
                    "revocable": True,
                }
            ],
            "matters": [],
            "conclusions": [],
            "options": [],
            "conflicts": [],
            "dissent": [],
            "pending": [],
            "questions": [],
        }
    )
    import re as _re

    assert "&#96;" in md
    assert not _re.search(r"(?<!\\)<img", md)
    assert not _re.search(r"(?<!\\)\[click\]", md)
    assert not _re.search(r"(?<!\\)<b>", md)


def test_state_store_read_no_dir_and_commit_sha_fallback(tmp_path, builders):
    store = StateStoreFactory(tmp_path / "state", workspace_root=tmp_path)
    assert store.read_artifact("wf_absent", "delib.report") is None
    assert not (tmp_path / "state" / "workflows" / "wf_absent").exists()
    assert _commit_sha(tmp_path)
    assert _commit_sha(tmp_path) == _commit_sha(Path.cwd())


def test_web_auth_reverse_proxy_scope_and_ipv6_loopback(monkeypatch):
    from types import SimpleNamespace

    from agent.deliberation.runtime.scope import _host_is_loopback
    from web.deliberation import WebDeliberationManager

    monkeypatch.setenv("ASTERWYND_DELIBERATION_TOKEN", "secret-token")
    web_cfg = SimpleNamespace(
        enabled=True,
        host="0.0.0.0",
        auth_required_on_non_loopback=True,
        auth_token_env="ASTERWYND_DELIBERATION_TOKEN",
        per_workspace_concurrency=1,
        rate_limit_per_min=6,
    )
    config = SimpleNamespace(deliberation=SimpleNamespace(web=web_cfg))
    manager = WebDeliberationManager(session_manager=None, config=config)
    # Non-loopback configured bind stays protected even if a local reverse
    # proxy connects from 127.0.0.1.
    with pytest.raises(DeliberationError) as exc:
        manager.check_auth({}, bind_host="127.0.0.1")
    assert exc.value.code in ("web_auth_required", "web_auth_invalid")
    manager.check_auth(
        {"authorization": "Bearer secret-token"}, bind_host="127.0.0.1"
    )
    assert _host_is_loopback("::1")
    assert _host_is_loopback("0:0:0:0:0:0:0:1")
    assert not _host_is_loopback("0.0.0.0")
