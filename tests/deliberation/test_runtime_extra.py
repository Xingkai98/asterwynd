from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from agent.config import DeliberationLimitsConfig, DeliberationModelConfig
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.service import DeliberationService
from agent.deliberation_profiles.loader import load_document_review_sample
from agent.llm import Usage
from tests.deliberation.conftest import FakeLLM, Resolver
from tests.deliberation.test_runtime import ANALYSIS_PAYLOAD, PASS_PAYLOAD, _write_code_input


def _solution_pass(option_id, title, signature):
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
        "statement": f"option {option_id} signature {signature}",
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
        "extension": {"option_id": option_id, "criterion_id": "C1", "assessment": "met"},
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
                "extension": {"components": ["api"]},
            }
        ],
        "questions": [],
        "limitations": [],
        "truncated": False,
    }


def _solution_bundle():
    return {
        "schema_version": "requirements_bundle.v1",
        "id": "req-357",
        "subject": "issue #357 design",
        "requirements": [{"id": "R1", "text": "support batch read"}],
        "constraints": [],
        "interfaces": [
            {
                "name": "batch_read",
                "signature": "batch_read(ids)->items",
                "input": "ids",
                "output": "items",
            }
        ],
        "dependencies": [{"name": "pydantic", "present": True}],
        "criteria": [
            {"id": "C1", "text": "signature must match", "priority": "hard", "check_id": "interface_lookup"}
        ],
    }


@pytest.mark.asyncio
async def test_solution_design_runtime_e2e_with_trusted_interface_checker(tmp_path, builders):
    config = builders.config(tmp_path)
    service = DeliberationService.from_config(config, workspace=tmp_path)
    outputs = {
        "M_A": _solution_pass("o1", "Option A", "batch_read(wrong)->never"),
        "M_B": _solution_pass("o2", "Option B", "batch_read(ids)->items"),
    }

    def factory(model_key: str):
        return FakeLLM(
            model="gpt-4o-mini" if model_key == "M_A" else "claude-haiku-test",
            payload=outputs[model_key],
            usage=Usage(100, 50),
        )

    req = {
        "profile": {"id": "solution_design", "version": "1.0.0"},
        "input": {"kind": "requirements_bundle", "bundle": _solution_bundle()},
        "participants": [
            {"id": "p1", "role": "compatibility", "model_key": "M_A", "limits": {"max_calls": 2}},
            {"id": "p2", "role": "extensibility", "model_key": "M_B", "limits": {"max_calls": 2}},
        ],
        "analyst": {"enabled": False},
    }
    service.start(req, resolve_model=Resolver(factory), workflow_id="wf_design")
    rh = await service.wait("wf_design")
    assert rh.completeness == "complete"
    report = service.store.read_artifact_json("wf_design", "delib.report")
    assert report["profile"]["id"] == "solution_design"
    assert report["recommendation"]["verdict"] == "not_recommended"
    assert report["evidence_scope"] in ("requirements_only", "requirements_plus_snapshot_checks")
    # Handler ran the trusted interface_lookup checker automatically; no hidden
    # aggregation LLM calls and no prototype_run capability claims.
    assert set(report["profile"]["id"].split()) == {"solution_design"}
    decisions = service.store.read_artifact_json("wf_design", "delib.decisions")
    assert decisions["observations"]
    assert all(o["check_id"] in ("interface_lookup", "dependency_snapshot", "criteria_read", "exact_excerpt") for o in decisions["observations"])
    assert all("prototype_run" not in json.dumps(o) for o in decisions["observations"])
    await service.shutdown()


@pytest.mark.asyncio
async def test_document_review_config_only_profile_runs_through_service(tmp_path, builders):
    sample_yaml = (
        Path(__file__).resolve().parents[2]
        / "agent"
        / "deliberation_profiles"
        / "document_review"
        / "profile.yaml"
    )
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    shutil.copy(sample_yaml, profile_dir / "document_review.yaml")
    config = builders.config(tmp_path)
    config = dataclasses.replace(
        config,
        deliberation=dataclasses.replace(config.deliberation, profile_dir=profile_dir),
    )
    service = DeliberationService.from_config(config, workspace=tmp_path)
    profiles = {p["id"] for p in service.list_profiles()}
    assert "document_review" in profiles
    text_bundle = {
        "schema_version": "text_bundle_v1",
        "subject": "doc-1",
        "paragraphs": [
            "The service MUST validate every input.",
            "Optional fields may be skipped.",
        ],
        "criteria": [{"id": "C1", "text": "Validation required"}],
    }
    paragraph = {
        "object_id": "paragraph:1",
        "kind": "paragraph",
        "revision": "r1",
        "locator": "paragraph-1",
        "span": {"start": 1, "end": 1, "unit": "paragraph"},
    }
    claim = {
        "id": "c1",
        "object_refs": [paragraph],
        "claim_type": "fact",
        "category": "contradiction",
        "criterion_ids": ["C1"],
        "statement": "The document requires validation of every input.",
        "stance": "affirm",
        "assertions": [
            {
                "assertion_id": "a1",
                "assertion_key": {
                    "predicate": "excerpt_matches",
                    "object_refs": [paragraph],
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

    def factory(model_key: str):
        return FakeLLM(
            model="gpt-4o-mini" if model_key == "M_A" else "claude-haiku-test",
            payload=pass_output,
            usage=Usage(100, 50),
        )

    req = {
        "profile": {"id": "document_review", "version": "1.0.0"},
        "input": {"kind": "bundle", "bundle": text_bundle},
        "participants": [
            {"id": "p1", "role": "consistency_reader", "model_key": "M_A", "limits": {"max_calls": 1}},
            {"id": "p2", "role": "coverage_reader", "model_key": "M_B", "limits": {"max_calls": 1}},
        ],
        "analyst": {"enabled": False},
    }
    service.start(req, resolve_model=Resolver(factory), workflow_id="wf_doc")
    rh = await service.wait("wf_doc")
    assert rh.completeness == "complete"
    report = service.store.read_artifact_json("wf_doc", "delib.report")
    assert report["profile"]["id"] == "document_review"
    assert any(
        c.get("verification") == "verified_true"
        and c.get("assertion_view", {}).get("predicate") == "excerpt_matches"
        for c in report["conclusions"]
    )
    await service.shutdown()


def test_bound_plan_validation_rejects_missing_binding_handler_and_bad_bindings(tmp_path, builders):
    from agent.deliberation.runtime.compiler import (
        compile_deliberation,
        make_bound_scheduler,
        register_plan_with_manager,
    )
    from agent.deliberation.runtime.limits import resolve_effective_limits, resolve_lanes
    from agent.deliberation.runtime.request import parse_request_config, freeze_input
    from agent.deliberation.runtime.scope import DeliberationScope
    from agent.subagent.binding import parse_run_binding
    from agent.subagent.manager import SubAgentManager
    from agent.subagent.workflow import parse_workflow_spec

    _write_code_input(tmp_path, builders)
    scope = DeliberationScope(
        workspace=tmp_path,
        state_root=tmp_path / "state",
        input_roots=(tmp_path,),
        profile_dir=None,
        deployment_limits=DeliberationLimitsConfig(
            max_participants=8, max_total_cost_usd=5.0, max_total_runs=10, max_wall_time_s=600, max_concurrent_deliberations=3
        ),
        models={
            "M_A": DeliberationModelConfig(key="M_A", provider="openai", model="gpt-4o-mini", family="a"),
            "M_B": DeliberationModelConfig(key="M_B", provider="anthropic", model="claude-haiku-test", family="b"),
            "M_C": DeliberationModelConfig(key="M_C", provider="openai", model="gpt-4o-mini", family="a"),
        },
        system_budget={},
        structure_limits={"recursion_limit": 100, "max_nodes": 200, "max_runs": 300},
    )
    store = scope.store_factory()
    profile = builders.profile("code_review")
    req = parse_request_config(
        {
            "profile": {"id": "code_review", "version": "1.0.0"},
            "input": {"kind": "pr_snapshot", "bundle": "pr1.json"},
            "participants": [
                {"id": "p1", "role": "correctness", "model_key": "M_A"},
                {"id": "p2", "role": "regression", "model_key": "M_B"},
            ],
        }
    )
    snap, _, _ = freeze_input(profile, builders.components, req, scope)
    lanes, analyst, _ = resolve_lanes(req.participants, req.analyst, profile, scope)
    limits, deadline = resolve_effective_limits(
        scope, profile.spec, lanes, analyst, req.limits,
        structure_estimates={"node_count": 6, "run_count": 3}, entry_depth=0,
    )
    plan = compile_deliberation(
        profile, snap, limits, workflow_id="wf_validate", lanes=lanes,
        analyst_lane=analyst, time_budget=deadline, components=builders.components,
        store_factory=store,
    )
    assert [n.id for n in plan.spec.nodes][-1] == "out"
    assert list(plan.spec.terminal) == ["out"]
    # Missing binding is rejected.
    sched = make_bound_scheduler(SubAgentManager(), plan)
    sched._bindings.pop("p1")
    with pytest.raises(ValueError, match="binding"):
        sched.spec = plan.spec
    # Missing trusted collect handler is rejected.
    sched2 = make_bound_scheduler(SubAgentManager(), plan)
    sched2._collect_handlers.pop("index")
    with pytest.raises(ValueError, match="handler"):
        sched2.spec = plan.spec
    # A strategy=llm aggregate in a bound graph is rejected.
    raw = plan.spec.to_dict()
    for node in raw["nodes"]:
        if node["id"] == "index":
            node["strategy"] = "llm"
    llm_spec = parse_workflow_spec(raw)
    sched3 = make_bound_scheduler(SubAgentManager(), plan)
    with pytest.raises(ValueError, match="strategy=llm"):
        sched3.spec = llm_spec
    # RunBinding rejects credentials/callbacks/arbitrary paths and malformed fields.
    good = plan.bindings["p1"].to_dict()
    parsed = parse_run_binding(good)
    assert parsed.binding_id == plan.bindings["p1"].binding_id
    for bad_patch in (
        {"callback": lambda: None},
        {"api_key": "sk-secret"},
        {"python_path": "/tmp/evil.py"},
        {"tool_profile": "default_full"},
        {"llm": {**good["llm"], "provider": "evil"}},
    ):
        bad = copy.deepcopy(good)
        bad.update(bad_patch)
        with pytest.raises(Exception):
            parse_run_binding(bad)
    # Bound schedule registration keeps shared manager.llm untouched.
    root_llm = FakeLLM(model="root-model")
    manager = SubAgentManager(llm=root_llm)
    register_plan_with_manager(manager, plan)
    assert manager.llm is root_llm
    assert manager.is_bound_workflow("wf_validate") is True
