"""Regression tests for real-LLM fixes (output contract, out-node, I1/I2, limits, audit)."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest

from agent.config import DeliberationLimitsConfig, DeliberationModelConfig
from agent.cost_tracker import CostLedger, compute_cost_cached
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.service import DeliberationService
from agent.deliberation.runtime.views import read_deliberation_state
from agent.deliberation_profiles.loader import load_builtin_registry
from agent.llm import LLMResponse, ToolCallDelta, Usage
from agent.state_store import StateStoreFactory
from agent.subagent.manager import SubAgentManager
from agent.workspace_policy import WorkspacePolicy
from tests.deliberation.conftest import FakeLLM, Resolver
from tests.deliberation.test_runtime import (
    ANALYSIS_PAYLOAD,
    PASS_PAYLOAD,
    _code_request,
    _resolver,
    _write_code_input,
)


@pytest.mark.asyncio
async def test_restricted_participant_and_analyst_prompts_include_exact_contracts(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)

    class CapturingLLM(FakeLLM):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.system_texts: list[str] = []

        async def chat(self, messages, tools=None, model="gpt-4"):
            for message in messages:
                if getattr(message, "role", "") != "system":
                    continue
                content = getattr(message, "content", "")
                if isinstance(content, list):
                    self.system_texts.append(
                        "\n".join(str(getattr(block, "text", "")) for block in content)
                    )
                elif isinstance(content, str):
                    self.system_texts.append(content)
            return await super().chat(messages, tools=tools, model=model)

    llms: dict[str, CapturingLLM] = {}

    def factory(model_key: str):
        model = {
            "M_A": "gpt-4o-mini",
            "M_B": "claude-haiku-test",
            "M_C": "gpt-4o-mini",
        }[model_key]
        llm = CapturingLLM(
            model=model,
            payload=ANALYSIS_PAYLOAD if model_key == "M_C" else PASS_PAYLOAD,
            usage=Usage(100, 50),
        )
        llms[model_key] = llm
        return llm

    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    service.start(
        _code_request(bundle_name),
        resolve_model=Resolver(factory),
        workflow_id="wf_contract",
    )
    rh = await service.wait("wf_contract")
    assert rh.completeness == "complete"
    participant_prompts = "\n".join(llms["M_A"].system_texts + llms["M_B"].system_texts)
    analyst_prompts = "\n".join(llms["M_C"].system_texts)
    assert "PASS OUTPUT JSON SCHEMA" in participant_prompts
    assert "ANALYSIS OUTPUT JSON SCHEMA" in analyst_prompts
    # Exact top-level fields, enums, predicate and check_id names are all present.
    for needle in (
        '"schema_version"',
        '"claims"',
        '"options"',
        '"questions"',
        '"limitations"',
        '"truncated"',
        '"assertion_key"',
        '"predicate"',
        '"symbol_exists"',
        '"symbol_definition"',
        "claim_id",
        "citations",
    ):
        assert needle in participant_prompts
    for needle in (
        '"groups"',
        '"links"',
        '"conflicts"',
        '"challenges"',
        '"comparisons"',
        '"proposed_choice"',
        '"open_questions"',
        '"omitted_ids"',
        '"interface_exists"',
    ):
        # analysis contract generic includes all predicates registered by profile
        if needle in ('"interface_exists"',):
            continue
        assert needle in analyst_prompts
    # Analysis contract does not leak the participant-only claim contract prose.
    assert "PASS OUTPUT JSON SCHEMA" not in analyst_prompts
    await service.shutdown()


def test_solution_design_contract_includes_option_extension_and_interface_check():
    registry = load_builtin_registry().registry
    profile = registry.resolve("solution_design", "1.0.0")
    from agent.deliberation.runtime.contract import build_pass_contract

    text = build_pass_contract(profile)
    assert "OPTION extension schema" in text
    assert "options[].extension" in text
    for field in ("components", "interfaces", "data_flow", "rollback", "unknowns"):
        assert field in text
    assert "interface_lookup" in text
    assert "signature_matches" in text
    assert "interface_exists" in text
    # Old invented top-level option dimensions are explicitly forbidden.
    assert "never at the option top level" in text


def test_real_model_pricing_entries_are_known():
    for model in ("deepseek-flash", "deepseek-v4-pro"):
        estimate = compute_cost_cached(model, 1000, 0, 0, 1000)
        assert estimate.known is True
        assert estimate.cost > 0


@pytest.mark.asyncio
async def test_out_node_runs_when_route_stops_for_no_valid_originals(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    # Invalid participant output -> index STOP (no_valid_originals) -> analyst skipped.
    bad_payload = {"schema_version": "deliberation.pass.v1", "bogus": "field"}
    resolver, _ = _resolver(participant_payload=bad_payload)
    service.start(
        _code_request(bundle_name),
        resolve_model=resolver,
        workflow_id="wf_route_stop",
    )
    rh = await service.wait("wf_route_stop")
    assert rh.counts["valid_originals"] == 0
    store = service.store.workflow_store("wf_route_stop", create=False)
    events = store.read_events()
    out_terminal = [
        e for e in events
        if e.get("type") == "node_terminal" and e.get("node_id") == "out"
    ]
    assert out_terminal, "out node must reach terminal during live drive"
    assert out_terminal[-1].get("status") == "completed"
    analyst_terminal = [
        e for e in events
        if e.get("type") == "node_terminal" and e.get("node_id") == "analyst"
    ]
    assert analyst_terminal and analyst_terminal[-1].get("status") == "skipped"
    after = service.store.read_artifact_json("wf_route_stop", "delib.index.after")
    assert after is not None and after["workflow_id"] == "wf_route_stop"
    root_text = service.store.read_artifact("wf_route_stop", "root")
    assert root_text is not None
    assert "__DELIB_ROOT__" in root_text or "root_status=terminal" in root_text
    graph = service.safe_workflow_graph("wf_route_stop")
    statuses = {node["id"]: node.get("status") for node in graph["nodes"]}
    assert statuses.get("out") == "completed"
    assert statuses.get("analyst") == "skipped"
    # Persisted state remains terminal and consistent after in-memory cleanup.
    state = read_deliberation_state(service.store, "wf_route_stop")
    assert state.get("published") is True
    await service.shutdown()


@pytest.mark.asyncio
async def test_out_node_runs_when_analyst_disabled(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = _resolver()
    service.start(
        _code_request(bundle_name, analyst={"enabled": False}),
        resolve_model=resolver,
        workflow_id="wf_no_analyst",
    )
    rh = await service.wait("wf_no_analyst")
    assert rh.completeness == "insufficient" or rh.counts["expected_participants"] == 2
    events = service.store.workflow_store("wf_no_analyst", create=False).read_events()
    out_terminal = [
        e for e in events
        if e.get("type") == "node_terminal" and e.get("node_id") == "out"
    ]
    assert out_terminal and out_terminal[-1].get("status") == "completed"
    assert service.store.read_artifact_json("wf_no_analyst", "delib.index.after") is not None
    assert service.store.read_artifact("wf_no_analyst", "root") is not None
    await service.shutdown()


@pytest.mark.asyncio
async def test_budget_exceeded_restricted_failure_preserves_protected_audit_and_transcript(
    tmp_path, builders
):
    bundle_name = _write_code_input(tmp_path, builders)

    class ToolLoopLLM(FakeLLM):
        async def chat(self, messages, tools=None, model="gpt-4"):
            self.calls += 1
            return LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="t1",
                        name="ReadSnapshotObject",
                        arguments='{"object_id":"file:app.py:new"}',
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(10, 5),
            )

    def factory(model_key: str):
        return ToolLoopLLM(
            model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}[model_key],
            payload=PASS_PAYLOAD,
        )

    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    service.start(
        _code_request(
            bundle_name,
            participants=[
                {"id": "p1", "role": "correctness", "model_key": "M_A", "limits": {"max_calls": 1}},
                {"id": "p2", "role": "regression", "model_key": "M_B", "limits": {"max_calls": 1}},
            ],
            analyst={"enabled": False},
        ),
        resolve_model=Resolver(factory),
        workflow_id="wf_budget_audit",
    )
    rh = await service.wait("wf_budget_audit")
    manifest = service.store.read_artifact_json("wf_budget_audit", "delib.manifest")
    budget_runs = [
        run for run in manifest["runs"].values() if run.get("status") == "budget_exceeded"
    ]
    assert budget_runs
    protected = service.store.protected_store("wf_budget_audit")
    for run in budget_runs:
        run_id = run["run_id"]
        audit = protected.read_json(f"runs/{run_id}.audit.json")
        assert audit is not None
        assert audit["status"] == "budget_exceeded"
        assert audit["restricted"] is True
        assert audit["resumable"] is False
        transcript_ref = audit.get("transcript_protected_ref")
        assert transcript_ref
        transcript = protected.read_json_ref(transcript_ref)
        assert transcript["restricted"] is True
        assert transcript["messages"]
        assert audit.get("trace_protected_ref")
    # No protected transcript leaks into public manifest/detail/report views.
    serialized = json.dumps(manifest)
    assert "transcript_protected_ref" not in serialized
    assert "RAW_ONLY_LIMITATION_MARKER" not in serialized
    await service.shutdown()


def test_real_deepseek_outputs_parse_with_strict_parser(tmp_path, builders):
    """Regression fixture: sanitized real DeepSeek outputs must stay valid."""
    from agent.deliberation.normalize import normalize_pass
    from agent.deliberation.models import RawOpinion, Source
    from agent.deliberation.parse import parse_analysis_output
    from agent.deliberation.runtime.request import parse_request_config, freeze_input

    fixture_path = Path(__file__).parent / "fixtures" / "deepseek_real_outputs_20261224.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    scope = builders.scope(tmp_path)

    for profile_id, input_kind, request_profile in (
        ("code_review", "pr_snapshot", "code_review"),
        ("solution_design", "requirements_bundle", "solution_design"),
    ):
        bundle_name = f"{profile_id}.json"
        (tmp_path / bundle_name).write_text(
            json.dumps(fixture["inputs"][profile_id]), encoding="utf-8"
        )
        profile = builders.profile(profile_id)
        req = parse_request_config(
            {
                "profile": {"id": request_profile, "version": "1.0.0"},
                "input": {"kind": input_kind, "bundle": bundle_name},
                "participants": [
                    {"id": "p1", "role": profile.spec.roles[0], "model_key": "M_A"},
                    {"id": "p2", "role": profile.spec.roles[1], "model_key": "M_B"},
                ],
                "analyst": {"id": "a1", "role": profile.spec.analyst_role, "model_key": "M_C"},
            }
        )
        snapshot, _, _ = freeze_input(profile, builders.components, req, scope)
        entries = fixture["profiles"][profile_id]
        for node_id in ("p1", "p2"):
            raw = entries[node_id]["raw_output"]
            opinion = RawOpinion(
                source=Source(participant_id=node_id, node_id=node_id, run_id=f"real_{node_id}"),
                status="completed",
                output=raw,
            )
            result = normalize_pass(
                opinion,
                snapshot,
                profile.policy,
                claim_extension_schema=profile.spec.claim_extension_schema,
                option_extension_schema=profile.spec.option_extension_schema,
            )
            assert result.valid_original is True, result.errors
            assert result.errors == ()
            assert result.claims
            if profile_id == "solution_design":
                assert result.options
        analysis_raw = entries["analyst"]["raw_output"]
        analysis = parse_analysis_output(json.loads(analysis_raw))
        assert analysis is not None
        assert analysis.groups
        assert analysis.links
        assert analysis.conflicts
