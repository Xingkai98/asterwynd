from __future__ import annotations

import asyncio
import copy
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.config import DeliberationLimitsConfig, DeliberationModelConfig
from agent.cost_tracker import CostLedger
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.finalize import FinalizeError, RunIndex, finalize
from agent.deliberation.runtime.request import load_request_file
from agent.deliberation.runtime.scope import DeliberationScope
from agent.deliberation.runtime.service import DeliberationService
from agent.deliberation.runtime.views import read_deliberation_state, read_report_view
from agent.llm import LLMResponse, Usage
from agent.state_store import PersistenceError, StateStoreFactory
from agent.subagent.manager import SubAgentManager
from agent.subagent.scheduler import TruncationSummarizer
from agent.subagent.workflow_budget import WorkflowBudgetExceeded
from agent.workspace_policy import WorkspacePolicy
from tests.deliberation.conftest import FakeLLM, Resolver

PASS_PAYLOAD = {
    "schema_version": "deliberation.pass.v1",
    "coverage": ["app.py"],
    "claims": [
        {
            "id": "c1",
            "object_refs": [
                {"object_id": "file:app.py:new", "kind": "file", "revision": "head222", "locator": "app.py"}
            ],
            "claim_type": "fact",
            "category": "correctness",
            "criterion_ids": ["C1"],
            "statement": "parse calls missing_call which is undefined",
            "stance": "affirm",
            "assertions": [
                {
                    "assertion_id": "a1",
                    "assertion_key": {
                        "predicate": "symbol_exists",
                        "object_refs": [
                            {"object_id": "file:app.py:new", "kind": "file", "revision": "head222", "locator": "app.py"}
                        ],
                        "params": {"symbol": "missing_call", "file": "app.py", "side": "new"},
                        "scope": "app.py",
                    },
                    "expected": "not_holds",
                    "role": "finding",
                }
            ],
            "impact": "high",
            "evidence_requests": [
                {"target_claim_id": "c1", "target_assertion_id": "a1", "check_id": "symbol_definition"}
            ],
            "extension": {"path": "app.py", "side": "new", "symbol": "missing_call", "introduced": "yes"},
        }
    ],
    "options": [],
    "questions": [],
    "limitations": ["RAW_ONLY_LIMITATION_MARKER"],
    "truncated": False,
}

ANALYSIS_PAYLOAD = {
    "schema_version": "deliberation.analysis.v1",
    "groups": [],
    "links": [],
    "conflicts": [],
    "challenges": [],
    "comparisons": [],
    "proposed_choice": None,
    "open_questions": [],
    "omitted_ids": [],
}


def _write_code_input(tmp_path: Path, builders) -> str:
    path = tmp_path / "pr1.json"
    path.write_text(json.dumps(builders.code_bundle()), encoding="utf-8")
    return "pr1.json"


def _code_request(bundle_name="pr1.json", *, participants=None, analyst=None, limits=None, debate=None):
    req = {
        "profile": {"id": "code_review", "version": "1.0.0"},
        "input": {"kind": "pr_snapshot", "bundle": bundle_name},
        "participants": participants
        if participants is not None
        else [
            {"id": "p1", "role": "correctness", "model_key": "M_A", "limits": {"max_calls": 2}},
            {"id": "p2", "role": "regression", "model_key": "M_B", "limits": {"max_calls": 2}},
        ],
        "analyst": analyst
        if analyst is not None
        else {"id": "a1", "role": "critic", "model_key": "M_C", "limits": {"max_calls": 2}},
    }
    if limits is not None:
        req["limits"] = limits
    if debate is not None:
        req["debate"] = debate
    return req


def _resolver(participant_payload=None, analysis_payload=None, *, usage=True):
    created: dict[str, FakeLLM] = {}

    def factory(model_key: str):
        model = {
            "M_A": "gpt-4o-mini",
            "M_B": "claude-haiku-test",
            "M_C": "gpt-4o-mini",
        }.get(model_key, f"model-{model_key}")
        payload = analysis_payload if model_key == "M_C" else participant_payload
        if payload is None:
            payload = ANALYSIS_PAYLOAD if model_key == "M_C" else PASS_PAYLOAD
        llm = FakeLLM(
            model=model,
            payload=payload,
            usage=Usage(100, 50) if usage else None,
        )
        created[model_key] = llm
        return llm

    return Resolver(factory), created


@pytest.mark.asyncio
async def test_start_success_manifest_costs_and_three_denominators(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    config = builders.config(tmp_path)
    service = DeliberationService.from_config(config, workspace=tmp_path)
    resolver, llms = _resolver()
    handle = service.start(
        _code_request(bundle_name), resolve_model=resolver, workflow_id="wf_ok"
    )
    assert handle.deliberation_id == handle.workflow_id == "wf_ok"
    assert handle.status == "running"
    assert handle.owner_pid == os.getpid()
    rh = await service.wait("wf_ok")
    assert rh.workflow_id == "wf_ok"
    assert rh.completeness == "complete"
    assert rh.workflow_status == "completed"
    assert rh.counts["expected_participants"] == 2
    assert rh.counts["valid_originals"] == 2
    assert rh.counts["conclusions"] == 2
    await service.shutdown()

    # Every configured model key was called on its own client and ledger entries
    # carry participant/node/run attribution and the resolved model.
    assert set(llms) == {"M_A", "M_B", "M_C"}
    manifest = service.store.read_artifact_json("wf_ok", "delib.manifest")
    assert manifest["aggregation_llm_calls"] == 0
    assert manifest["accounting_status"]["accounting_incomplete"] is False
    assert manifest["workflow_status"] == "completed"
    assert manifest["completeness"] == "complete"
    assert manifest["terminal_digest"]
    assert service.store.read_artifact_json("wf_ok", "delib.plan")["workflow_id"] == "wf_ok"
    assert service.store.read_artifact_json("wf_ok", "delib.input")["subject_id"] == "PR #7 fix parser"
    detail = service.detail("wf_ok")
    assert detail["denominators"] == {
        "expected_participants": 2,
        "valid_originals": 2,
        "checks_covered": "0/0",
    }
    assert detail["accounting_status"]["aggregation_llm_calls"] == 0
    assert detail["accounting_status"]["phase_workflow_aggregation_count"] == 0
    assert detail["accounting_status"]["workflow_id_null_count"] == 0
    assert detail["published"] is True
    # Participants resolved per binding and match ledger/run records.
    participants = {p["participant_id"]: p for p in detail["participants"]}
    assert participants["p1"]["model_key"] == "M_A"
    assert participants["p2"]["model_key"] == "M_B"
    runs = manifest["runs"]
    assert runs["p1"]["resolved_model"] == "gpt-4o-mini"
    assert runs["p2"]["resolved_model"] == "claude-haiku-test"
    assert runs["analyst"]["model_key"] == "M_C"
    entries = service.report_view("wf_ok", view="cost")["items"]
    assert len(entries) == 4
    assert {e["participant_id"] for e in entries} == {"p1", "p2", "a1"}
    assert {e["node_id"] for e in entries} == {"p1", "p2", "analyst"}
    assert all(e["run_id"] for e in entries)
    assert all(e["phase"] != "workflow_aggregation" for e in entries)


@pytest.mark.asyncio
async def test_live_handle_contract_and_event_timeline(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = _resolver()
    handle = service.start(_code_request(bundle_name), resolve_model=resolver, workflow_id="wf_events")
    mid = service.get("wf_events")
    assert mid.status in ("running", "complete")
    rh = await service.wait("wf_events")
    assert rh.completeness == "complete"
    trace = service.report_view("wf_events", view="trace", limit=20000)
    types = [item["type"] for item in trace["items"]]
    assert "frozen" in types
    assert types.count("pass_validated") == 2
    assert "evidence_checked" in types
    assert "decision" in types
    assert "debate_skipped" in types
    assert types.count("report_ready") == 1
    # report_ready is an independent event after workflow_terminal, not forged
    # by the scheduler's terminal event.
    events_file = service.store.workflow_store("wf_events").read_events()
    delib_events = [e for e in events_file if e.get("schema_version") == "deliberation.event.v1"]
    assert [e["type"] for e in delib_events][-1] == "report_ready"
    wf_terminal = next(e for e in events_file if e.get("type") == "workflow_terminal")
    assert wf_terminal["seq"] < delib_events[-1]["seq"]
    await service.shutdown()


@pytest.mark.asyncio
async def test_per_run_llm_routing_does_not_mutate_manager_root_llm(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    root_llm = FakeLLM(model="root-model", payload={"unused": True})
    ledger = CostLedger(ledger_path=tmp_path / "state" / "ledger.jsonl")
    manager = SubAgentManager(
        llm=root_llm,
        config=builders.config(tmp_path),
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=ledger,
    )
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, llms = _resolver()
    handle = service.start(
        _code_request(bundle_name),
        manager=manager,
        resolve_model=resolver,
        workflow_id="wf_route",
    )
    assert manager.llm is root_llm
    state = service._runs["wf_route"]
    rh = await service.wait("wf_route")
    assert rh.completeness == "complete"
    assert manager.llm is root_llm
    assert root_llm.calls == 0  # root model never used by bound graph
    # I2: terminal runs release their in-memory RunState.
    assert "wf_route" not in service._runs
    # Every run built its own loop/llm and cost entry model matches binding.
    assert state.runner_error is None
    records = state.listener.records
    by_node = {rec["node_id"]: rec for rec in records.values()}
    assert by_node["p1"]["resolved_model"] == "gpt-4o-mini"
    assert by_node["p2"]["resolved_model"] == "claude-haiku-test"
    assert by_node["analyst"]["resolved_model"] == "gpt-4o-mini"
    assert by_node["p1"]["model_key"] == "M_A"
    assert by_node["p2"]["model_key"] == "M_B"
    assert by_node["analyst"]["model_key"] == "M_C"
    # The root snapshot remains safe metadata only; no raw output leaked there.
    assert all("RAW_ONLY_LIMITATION_MARKER" not in json.dumps(r) for r in records.values())
    # Bound scheduler's aggregator must be truncation-only (never LLM).
    sched = state.scheduler
    assert isinstance(sched._aggregator.summarizer, TruncationSummarizer)
    await service.shutdown()


@pytest.mark.asyncio
async def test_restricted_loop_mode_ceiling_whitelist_and_no_nested_spawn(tmp_path, builders):
    from agent.deliberation.runtime.compiler import compile_deliberation, register_plan_with_manager
    from agent.deliberation.runtime.tools import build_restricted_loop
    from agent.deliberation.runtime.limits import resolve_effective_limits, resolve_lanes
    from agent.deliberation.runtime.request import parse_request_config, freeze_input, resolve_profile
    from agent.subagent.budget import BudgetTracker
    from agent.run_config import AgentMode

    config = builders.config(tmp_path)
    _write_code_input(tmp_path, builders)
    scope = DeliberationScope(
        workspace=tmp_path,
        state_root=tmp_path / "state",
        input_roots=(tmp_path,),
        profile_dir=None,
        deployment_limits=DeliberationLimitsConfig(
            max_participants=8, max_total_cost_usd=5.0, max_total_runs=10, max_wall_time_s=7200, max_concurrent_deliberations=3
        ),
        models={
            "M_A": DeliberationModelConfig(key="M_A", provider="openai", model="gpt-4o-mini", family="family-a"),
            "M_B": DeliberationModelConfig(key="M_B", provider="anthropic", model="claude-haiku-test", family="family-b"),
            "M_C": DeliberationModelConfig(key="M_C", provider="openai", model="gpt-4o-mini", family="family-a"),
        },
        system_budget={},
        structure_limits={"recursion_limit": 100, "max_nodes": 200, "max_runs": 300},
    )
    store = scope.store_factory()
    store.ensure_writable()
    profile = builders.profile("code_review")
    comps = builders.components
    req = parse_request_config(_code_request())
    snap, _, _ = freeze_input(profile, comps, req, scope)
    lanes, analyst, _ = resolve_lanes(req.participants, req.analyst, profile, scope)
    limits, deadline = resolve_effective_limits(
        scope, profile.spec, lanes, analyst, req.limits,
        structure_estimates={"node_count": 6, "run_count": 3}, entry_depth=0,
    )
    plan = compile_deliberation(
        profile, snap, limits, workflow_id="wf_loop", lanes=lanes,
        analyst_lane=analyst, time_budget=deadline, components=comps, store_factory=store,
    )
    manager = SubAgentManager(
        llm=FakeLLM(model="root-model"),
        config=config,
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=CostLedger(),
    )
    register_plan_with_manager(manager, plan)
    fake_llm = FakeLLM(model="gpt-4o-mini", payload=PASS_PAYLOAD)
    # Participant loop
    loop = build_restricted_loop(
        manager=manager,
        session=SimpleNamespace(subagent_id="s1", mode=AgentMode.READ_ONLY, messages=[]),
        run=SimpleNamespace(
            workflow_id="wf_loop", node_id="p1", participant_id="p1",
            task="Independent pass task", run_id="r1",
        ),
        binding=plan.bindings["p1"],
        tracker=BudgetTracker(max_tokens=24000, max_time_s=120),
        llm=fake_llm,
    )
    assert loop.runtime_state.current_mode is AgentMode.READ_ONLY
    assert loop.tool_registry.mode_policy.mode is AgentMode.READ_ONLY
    assert loop.runtime_tool_defaults is False
    assert loop.inbox_drainer is None
    assert loop.restricted is True
    assert loop.manage_subagent_llm is False
    names = {schema["function"]["name"] for schema in loop.tool_registry.get_all_schemas()}
    assert names == {"ReadSnapshotObject", "FindInSnapshot", "ReadCriterion", "ReadEvidenceRecord"}
    assert "RunDeliberation" not in names and "CreateSubagent" not in names
    assert "Bash" not in names and "Read" not in names
    # mode migration is refused and emits capability_violation without new tools.
    before = set(names)
    with pytest.raises(PermissionError):
        await loop.set_mode(AgentMode.PLAN, source="test")
    assert loop.runtime_state.current_mode is AgentMode.READ_ONLY
    after = {schema["function"]["name"] for schema in loop.tool_registry.get_all_schemas()}
    assert after == before
    # Analyst loop gets only ReadPacket and receives packet ref (no raw catalog).
    analyst_loop = build_restricted_loop(
        manager=manager,
        session=SimpleNamespace(subagent_id="s2", mode=AgentMode.READ_ONLY, messages=[]),
        run=SimpleNamespace(
            workflow_id="wf_loop", node_id="analyst", participant_id="a1",
            task="Compare anonymized records", run_id="r2",
        ),
        binding=plan.bindings["analyst"],
        tracker=BudgetTracker(max_tokens=24000, max_time_s=120),
        llm=FakeLLM(model="gpt-4o-mini", payload=ANALYSIS_PAYLOAD),
    )
    analyst_names = {s["function"]["name"] for s in analyst_loop.tool_registry.get_all_schemas()}
    assert analyst_names == {"ReadPacket"}
    # No ASTER.md/broad tool prompt injection: context builder is restricted minimal.
    assert "ReadPacket" in getattr(analyst_loop.context_builder, "_system_text", "")


@pytest.mark.asyncio
async def test_tools_receive_restricted_whitelist_and_no_cross_participant_markers(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    seen_tools: list[tuple[str, list[str], str]] = []

    def factory(model_key: str):
        model = {"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}[model_key]
        payload = ANALYSIS_PAYLOAD if model_key == "M_C" else PASS_PAYLOAD

        class CaptureLLM(FakeLLM):
            async def chat(self, messages, tools=None, model="gpt-4"):
                prompt_text = "\n".join(
                    str(getattr(m, "content", "")) for m in messages
                )
                captured_tools = [
                    t.get("function", {}).get("name")
                    for t in (tools or [])
                    if isinstance(t, dict)
                ]
                seen_tools.append((model_key, captured_tools, prompt_text))
                return await super().chat(messages, tools=tools, model=model)

        return CaptureLLM(model=model, payload=payload, usage=Usage(100, 50))

    resolver = Resolver(factory)
    await asyncio.wait_for(
        asyncio.sleep(0), timeout=1
    )
    handle = service.start(_code_request(bundle_name), resolve_model=resolver, workflow_id="wf_iso")
    rh = await service.wait("wf_iso")
    assert rh.completeness == "complete"
    assert len(seen_tools) == 4
    assert {entry[0] for entry in seen_tools} == {"M_A", "M_B", "M_C"}
    for model_key, tool_names, prompt_text in seen_tools:
        if model_key == "M_C":
            assert tool_names == ["ReadPacket"]
        else:
            assert set(tool_names) == {
                "ReadSnapshotObject",
                "FindInSnapshot",
                "ReadCriterion",
                "ReadEvidenceRecord",
            }
        assert "RunDeliberation" not in tool_names
        assert "CreateSubagent" not in tool_names
        assert "Bash" not in tool_names
        assert "RAW_ONLY_LIMITATION_MARKER" not in prompt_text
    # Scrub/closing check: protected raw output/transcript is never served by
    # generic artifact reads.
    from agent.artifact_store import ArtifactResolver

    resolver_art = ArtifactResolver(
        tmp_path,
        workflow_store=lambda wid: service.store.workflow_store(wid),
    )
    page = resolver_art.read("artifact://workflow/wf_iso/delib.report")
    assert page["missing"] is True
    assert page["reason"] == "bound_workflow_requires_deliberation_read_api"
    await service.shutdown()


@pytest.mark.asyncio
async def test_read_side_isolation_for_bound_runs(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    root_llm = FakeLLM(model="root-model")
    ledger = CostLedger()
    manager = SubAgentManager(
        llm=root_llm,
        config=builders.config(tmp_path),
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=ledger,
    )
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = _resolver()
    service.start(
        _code_request(bundle_name),
        manager=manager,
        resolve_model=resolver,
        workflow_id="wf_read",
    )
    sched = service._runs["wf_read"].scheduler
    await service.wait("wf_read")
    # Find restricted run records in the manager.
    runs = [run for session in manager._sessions.values() for run in session.runs]
    assert runs
    for run in runs:
        assert run.restricted is True
        assert run.result_ref is None
        assert run.transcript_ref is None
        assert run.summary_ref is None
        assert "RAW_ONLY_LIMITATION_MARKER" not in (run.summary or "")
        assert "RAW_ONLY_LIMITATION_MARKER" not in (run.task or "")
        assert "RAW_ONLY_LIMITATION_MARKER" not in json.dumps(run.trace or {})
    session = next(iter(manager._sessions.values()))
    run = session.runs[0]
    envelope = await manager.get_subagent_run(subagent_id=session.subagent_id, run_id=run.run_id)
    assert envelope["restricted"] is True
    assert envelope.get("safe_projection") is True
    assert "RAW_ONLY_LIMITATION_MARKER" not in json.dumps(envelope)
    assert envelope["summary"].startswith("deliberation_pass_protected")
    transcript = manager.inspect_transcript(
        subagent_id=session.subagent_id, scope="recent_messages", include_tool_results=True
    )
    assert transcript["restricted"] is True
    assert transcript["messages"] == []
    assert "RAW_ONLY_LIMITATION_MARKER" not in json.dumps(transcript)
    # Resume is rejected for bound runs.
    with pytest.raises(PermissionError, match="restricted_run_not_resumable"):
        await manager.resume_subagent(
            subagent_id=session.subagent_id, run_id=run.run_id, task=run.task
        )
    # Scheduler parent envelope and status contain safe summaries only.
    for env in (sched.parent_envelope(), sched.status()):
        assert "RAW_ONLY_LIMITATION_MARKER" not in json.dumps(env)
        for node in env.get("nodes", []):
            assert "result_ref" not in node
    # Generic workflow tools / GetWorkflow detail nodes do not expose raw refs.
    from agent.tools.builtin.subagents import GetWorkflowTool, ReadWorkflowResultTool, _node_refs

    wf_payload = json.loads(await GetWorkflowTool(manager).execute(workflow_id="wf_read", detail="nodes"))
    assert "RAW_ONLY_LIMITATION_MARKER" not in json.dumps(wf_payload)
    assert all("result_ref" not in node for node in wf_payload["nodes"])
    assert _node_refs(sched) == {}
    page = json.loads(
        await ReadWorkflowResultTool(manager).execute(
            ref="artifact://workflow/wf_read/delib.report"
        )
    )
    assert page["missing"] is True
    assert page["reason"] == "bound_workflow_requires_deliberation_read_api"
    # Protected namespace holds originals; generic artifact tree contains no
    # raw output marker.
    state_root = tmp_path / "state"
    for path in state_root.rglob("*"):
        if not path.is_file():
            continue
        if "protected" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        assert "RAW_ONLY_LIMITATION_MARKER" not in text, f"raw marker leaked to {path}"
    await service.shutdown()


@pytest.mark.asyncio
async def test_accounting_incomplete_blocks_manifest_publication(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    ledger = CostLedger(ledger_path=tmp_path / "state" / "ledger.jsonl")
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)

    def factory(model_key: str):
        model = {"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}[model_key]

        class BadLedgerLLM(FakeLLM):
            async def chat(self, messages, tools=None, model="gpt-4"):
                # Simulate a hidden aggregation call with no workflow attribution.
                ledger.record(
                    model=model,
                    input_tokens=10,
                    output_tokens=5,
                    session_id="workflow:wf_account",
                    phase="workflow_aggregation",
                    tool_name="WorkflowAggregator",
                    workflow_id=None,
                )
                return await super().chat(messages, tools=tools, model=model)

        return BadLedgerLLM(
            model=model,
            payload=ANALYSIS_PAYLOAD if model_key == "M_C" else PASS_PAYLOAD,
            usage=Usage(100, 50),
        )

    resolver = Resolver(factory)
    with pytest.raises(DeliberationError) as excinfo:
        # start uses service-created manager; attach the prebuilt ledger via a
        # manager sharing the same ledger so injected entries are observed.
        manager = SubAgentManager(
            llm=None,
            config=builders.config(tmp_path),
            workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
            cost_ledger=ledger,
        )
        service.start(
            _code_request(bundle_name),
            manager=manager,
            resolve_model=resolver,
            workflow_id="wf_account",
        )
        await service.wait("wf_account")
    assert excinfo.value.code == "accounting_incomplete"
    assert service.store.read_artifact_json("wf_account", "delib.manifest") is None
    report = service.store.read_artifact_json("wf_account", "delib.report")
    assert report["accounting_status"]["accounting_incomplete"] is True
    assert report["accounting_status"]["aggregation_llm_calls"] > 0
    # Reads surface incomplete publication instead of a normal terminal result.
    state = read_deliberation_state(service.store, "wf_account")
    assert state["published"] is False
    assert state["publication_status"] == "incomplete"
    assert state["completeness"] == "incomplete"
    detail = service.detail("wf_account")
    assert detail["published"] is False
    assert detail["accounting_incomplete"] is True
    # No report view should claim completed terminal payload.
    view = read_report_view(service.store, "wf_account", view="report")
    assert view["published"] is False
    assert view["completeness"] == "incomplete"
    await service.shutdown()


@pytest.mark.asyncio
async def test_usage_missing_is_explicit_and_not_estimated_as_zero(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, llms = _resolver(usage=False)
    service.start(
        _code_request(bundle_name, analyst={"enabled": False}),
        resolve_model=resolver,
        workflow_id="wf_nousage",
    )
    rh = await service.wait("wf_nousage")
    assert rh.completeness == "complete"
    detail = service.detail("wf_nousage")
    assert detail["usage_unknown"] is True
    assert detail["accounting_status"]["usage_unknown"] is True
    cost = service.report_view("wf_nousage", view="cost", limit=20000)
    assert any(e.get("usage_missing") for e in cost["items"])
    assert all("usage_missing" in e for e in cost["items"])
    manifest = service.store.read_artifact_json("wf_nousage", "delib.manifest")
    assert manifest["accounting_status"]["usage_unknown"] is True
    await service.shutdown()


@pytest.mark.asyncio
async def test_dynamic_n_layering_and_dry_run_has_no_side_effects(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    max_models = (
        DeliberationModelConfig(key="M_A", provider="openai", model="gpt-4o-mini", family="family-a"),
        DeliberationModelConfig(key="M_B", provider="anthropic", model="claude-haiku-test", family="family-b"),
        DeliberationModelConfig(key="M_C", provider="openai", model="gpt-4o-mini", family="family-a"),
    )
    config = builders.config(
        tmp_path,
        limits=DeliberationLimitsConfig(
            max_participants=12,
            max_total_cost_usd=10.0,
            max_total_runs=20,
            max_wall_time_s=7200,
            max_concurrent_deliberations=3,
        ),
        models=max_models,
    )
    service = DeliberationService.from_config(config, workspace=tmp_path)
    many = [
        {"id": f"p{i + 1}", "role": "correctness", "model_key": "M_A" if i % 2 == 0 else "M_B"}
        for i in range(11)
    ]
    info = service.dry_run(
        _code_request(
            bundle_name,
            participants=many,
            analyst={"id": "a1", "role": "critic", "model_key": "M_C"},
        )
    )
    assert info["graph"]["participant_count"] == 11
    assert info["graph"]["gather_nodes"] > 0
    assert info["graph"]["expected_runs"] == 12
    assert info["graph"]["node_count"] == 11 + 4 + info["graph"]["gather_nodes"]
    assert info["model_calls_made"] == 0
    assert info["artifacts_created"] is False
    assert info["effective_spawn_bucket"] == 2 * info["graph"]["structure_limits"]["max_runs"]
    assert info["max_depth"] == 1
    # No state artifacts or directories were created by dry-run.
    assert not (tmp_path / "state").exists()
    # N=1 and analyst disabled still compiles; graph node count N+2.
    single = service.dry_run(
        _code_request(
            bundle_name,
            participants=[{"id": "p1", "role": "correctness", "model_key": "M_A"}],
            analyst={"enabled": False},
        )
    )
    assert single["graph"]["expected_runs"] == 1
    assert single["graph"]["node_count"] == 3
    assert single["participants"][0]["node_id"] == "p1"


def test_request_and_limit_validation_failures_are_structured(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)

    with pytest.raises(DeliberationError) as exc:
        service.dry_run(
            {
                "profile": {"id": "code_review", "version": "1.0.0"},
                "input": {"kind": "pr_snapshot", "bundle": "pr1.json"},
                "workspace": str(tmp_path),
            }
        )
    assert exc.value.code == "forbidden_config_field"
    assert exc.value.exit_code == 4 or exc.value.exit_code is None

    with pytest.raises(DeliberationError) as exc2:
        service.dry_run(_code_request("../outside.json"))
    assert exc2.value.code == "invalid_input_path"

    with pytest.raises(DeliberationError) as exc3:
        service.dry_run(_code_request("/etc/passwd"))
    assert exc3.value.code == "invalid_input_path"

    with pytest.raises(DeliberationError) as exc4:
        service.dry_run(_code_request(debate={"enabled": True}))
    assert exc4.value.code == "debate_not_supported_phase1"

    with pytest.raises(DeliberationError) as exc5:
        service.dry_run(
            _code_request(
                participants=[{"id": "p1", "role": "correctness", "model_key": "UNKNOWN_KEY"}]
            )
        )
    assert exc5.value.code == "model_not_allowed"

    # Deployment ceiling cannot be exceeded by the request.
    with pytest.raises(DeliberationError) as exc6:
        service.dry_run(_code_request(limits={"max_total_cost_usd": 999.0}))
    assert exc6.value.code == "limit_exceeds_deployment"

    # Total gate below per-lane sum is rejected unless explicit oversubscription.
    with pytest.raises(DeliberationError) as exc7:
        service.dry_run(_code_request(limits={"max_total_tokens": 1000}))
    assert exc7.value.code == "limit_oversubscription_rejected"
    info = service.dry_run(
        _code_request(limits={"max_total_tokens": 1000, "allow_oversubscription": True})
    )
    assert info["oversubscription"]
    assert any(item.get("affected_arms") for item in info["oversubscription"])

    # Missing cost limit when deployment also has no default is rejected.
    cfg_no_cost = builders.config(
        tmp_path,
        limits=DeliberationLimitsConfig(
            max_participants=8,
            max_total_cost_usd=None,
            max_total_runs=10,
            max_wall_time_s=7200,
            max_concurrent_deliberations=3,
        ),
    )
    svc2 = DeliberationService.from_config(cfg_no_cost, workspace=tmp_path)
    with pytest.raises(DeliberationError) as exc8:
        svc2.dry_run(_code_request())
    assert exc8.value.code == "missing_cost_limit"


@pytest.mark.asyncio
async def test_batch_deadline_cancels_pending_arms_with_exact_reason(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)

    class SlowLLM(FakeLLM):
        async def chat(self, messages, tools=None, model="gpt-4"):
            await asyncio.sleep(5)
            return await super().chat(messages, tools=tools, model=model)

    def factory(model_key: str):
        return SlowLLM(
            model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}[model_key],
            payload=ANALYSIS_PAYLOAD if model_key == "M_C" else PASS_PAYLOAD,
            usage=Usage(10, 5),
        )

    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    started = time.monotonic()
    service.start(
        _code_request(
            bundle_name,
            limits={
                "max_active": 1,
                "max_queued_runs": 1,
                "max_wall_time_s": 0.25,
                "allow_oversubscription": True,
            },
        ),
        resolve_model=Resolver(factory),
        workflow_id="wf_deadline",
    )
    sched = service._runs["wf_deadline"].scheduler
    rh = await service.wait("wf_deadline")
    elapsed = time.monotonic() - started
    assert elapsed < 3.0
    assert rh.completeness in ("partial", "insufficient")
    assert rh.completeness != "cancelled"
    state = service.store.read_artifact_json("wf_deadline", "delib.decisions")
    plan_nodes = sched.status()["nodes"]
    pending_arms = [n for n in plan_nodes if n["id"] in ("p1", "p2")]
    assert pending_arms
    # No pending/blocked arm with a generic cancellation fallback reason.
    for node in pending_arms:
        assert node["status"] != "pending"
        if node["status"] == "cancelled":
            assert node["reason"] == "cancelled: batch deadline"
        assert "blocked" not in str(node["status"])
    assert any(
        node["status"] == "cancelled" and node["reason"] == "cancelled: batch deadline"
        for node in pending_arms
    )
    manifest = service.store.read_artifact_json("wf_deadline", "delib.manifest")
    assert manifest["workflow_status"] in ("cancelled", "budget_exceeded")
    report = service.store.read_artifact_json("wf_deadline", "delib.report")
    assert report["missing"]
    await service.shutdown()


@pytest.mark.asyncio
async def test_cancel_lifecycle_owner_and_already_terminal_and_orphan(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    started_event = asyncio.Event()
    gate = asyncio.Event()

    class GatedLLM(FakeLLM):
        async def chat(self, messages, tools=None, model="gpt-4"):
            started_event.set()
            await gate.wait()
            return await super().chat(messages, tools=tools, model=model)

    def factory(model_key: str):
        return GatedLLM(
            model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}[model_key],
            payload=ANALYSIS_PAYLOAD if model_key == "M_C" else PASS_PAYLOAD,
            usage=Usage(10, 5),
        )

    config = builders.config(tmp_path)
    service = DeliberationService.from_config(config, workspace=tmp_path)
    service.start(
        _code_request(bundle_name),
        resolve_model=Resolver(factory),
        workflow_id="wf_cancel",
    )
    await asyncio.wait_for(started_event.wait(), timeout=2)
    # Another service instance in the same process does not own the background task.
    service2 = DeliberationService.from_config(config, workspace=tmp_path)
    with pytest.raises(DeliberationError) as exc:
        service2.cancel("wf_cancel")
    assert exc.value.code == "not_owner"

    handle = service.cancel("wf_cancel", reason="user requested")
    assert handle.status == "running"
    assert "cancel" in handle.preview
    rh = await service.wait("wf_cancel")
    assert rh.completeness == "cancelled"
    report = service.store.read_artifact_json("wf_cancel", "delib.report")
    assert report["recommendation"] is None
    with pytest.raises(DeliberationError) as exc2:
        service.cancel("wf_cancel")
    assert exc2.value.code == "already_terminal"
    with pytest.raises(DeliberationError) as exc3:
        service2.cancel("wf_cancel")
    assert exc3.value.code == "already_terminal"
    gate.set()
    await service.shutdown()

    # Orphaned lease: no live owner / expired lease, manifest unpublished.
    store = service.store
    wf = "wf_orphan"
    store.ensure_writable()
    store.write_required_json(
        wf, "delib.plan", {"workflow_id": wf, "workspace_root": str(tmp_path)}
    )
    store.write_required_json(
        wf,
        "delib.lease",
        {
            "schema_version": "deliberation.lease.v1",
            "workflow_id": wf,
            "owner_pid": 999999,
            "started_at": "2026-01-01T00:00:00+00:00",
            "heartbeat_at": "2026-01-01T00:00:00+00:00",
            "batch_deadline": "2026-01-01T00:01:00+00:00",
            "lease_expires_at": "2026-01-01T00:00:30+00:00",
            "status": "running",
        },
    )
    detail = service.detail(wf)
    assert detail["orphaned"] is True
    assert detail["status"] == "orphaned"
    assert detail["publication_status"] == "incomplete"
    handle = service.get(wf)
    assert handle.status == "orphaned"
    with pytest.raises(DeliberationError) as exc4:
        service.cancel(wf)
    assert exc4.value.code == "orphaned"


@pytest.mark.asyncio
async def test_idempotent_finalize_and_event_counts(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = _resolver()
    service.start(_code_request(bundle_name), resolve_model=resolver, workflow_id="wf_idem")
    state = service._runs["wf_idem"]
    rh = await service.wait("wf_idem")
    assert "wf_idem" not in service._runs
    manifest_before = service.store.read_artifact_json("wf_idem", "delib.manifest")
    events_before = len(service.store.workflow_store("wf_idem").read_events())
    result = finalize(
        state.listener,
        plan=state.plan,
        store=service.store,
        ledger=state.manager.cost_ledger,
        scheduler_envelope=state.scheduler.status(),
        stop_reason=state.stop_reason,
        workflow_status=state.scheduler.status().get("status"),
    )
    assert result.get("idempotent") is True
    assert result["handle"].completeness == rh.completeness
    assert service.store.read_artifact_json("wf_idem", "delib.manifest") == manifest_before
    assert len(service.store.workflow_store("wf_idem").read_events()) == events_before
    await service.shutdown()


@pytest.mark.asyncio
async def test_persistence_error_blocks_completion_and_manifest_last(tmp_path, builders, monkeypatch):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = _resolver()
    orig = StateStoreFactory.write_required

    def failing_report(self, workflow_id, key, text):
        if key == "delib.report":
            raise PersistenceError("disk full", key=key)
        return orig(self, workflow_id, key, text)

    monkeypatch.setattr(StateStoreFactory, "write_required", failing_report)
    service.start(_code_request(bundle_name), resolve_model=resolver, workflow_id="wf_fail_report")
    with pytest.raises(DeliberationError) as exc:
        await service.wait("wf_fail_report")
    assert exc.value.code == "persistence_error"
    assert service.store.read_artifact_json("wf_fail_report", "delib.manifest") is None
    state = read_deliberation_state(service.store, "wf_fail_report")
    assert state["published"] is False
    assert state["completeness"] == "incomplete"
    await service.shutdown()

    # Manifest write failure: report exists but manifest last is absent -> error.
    service2 = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver2, _ = _resolver()

    def failing_manifest(self, workflow_id, key, text):
        if key == "delib.manifest":
            raise PersistenceError("manifest write failed", key=key)
        return orig(self, workflow_id, key, text)

    monkeypatch.setattr(StateStoreFactory, "write_required", failing_manifest)
    service2.start(_code_request(bundle_name), resolve_model=resolver2, workflow_id="wf_fail_manifest")
    with pytest.raises(DeliberationError) as exc2:
        await service2.wait("wf_fail_manifest")
    assert exc2.value.code == "persistence_error"
    assert service2.store.read_artifact_json("wf_fail_manifest", "delib.manifest") is None
    assert service2.store.read_artifact_json("wf_fail_manifest", "delib.report") is not None
    await service2.shutdown()


@pytest.mark.asyncio
async def test_root_missing_is_diagnostic_not_publication_blocker(tmp_path, builders, monkeypatch):
    from agent.subagent.workflow_store import WorkflowStore

    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = _resolver()
    orig_save = WorkflowStore.save_result

    def failing_root(self, key, text):
        if key == "root":
            raise OSError("root disk error")
        return orig_save(self, key, text)

    monkeypatch.setattr(WorkflowStore, "save_result", failing_root)
    service.start(_code_request(bundle_name), resolve_model=resolver, workflow_id="wf_root_missing")
    rh = await service.wait("wf_root_missing")
    assert rh.completeness == "complete"
    detail = service.detail("wf_root_missing")
    assert detail["accounting_status"]["root_missing"] is True
    manifest = service.store.read_artifact_json("wf_root_missing", "delib.manifest")
    assert manifest["accounting_status"]["root_missing"] is True
    assert service.store.read_artifact_json("wf_root_missing", "delib.report")["coverage"]["root_missing"] is True
    assert service.store.read_artifact("wf_root_missing", "root") is None
    await service.shutdown()


def test_route_safe_text_sanitizes_closed_labels_and_collisions():
    from agent.deliberation.runtime.handlers import _route_safe_text

    # Non-colliding lines are prefixed with "| " so no line lstrip().upper()
    # starts with any closed route label.
    lines = ["ANALYZE", "ANALYZER", "gate=ok", "__DELIB_STOP__x"]
    text, collision = _route_safe_text(
        "__DELIB_ANALYZE__",
        ["ANALYZE", "ANALYZER", "prefix __DELIB_STOP__ mid-sentence", "gate=ok"],
    )
    assert collision is False
    assert text.splitlines()[0] == "__DELIB_ANALYZE__"
    for line in text.splitlines()[1:]:
        assert line.startswith("| ")
        assert not line.lstrip().upper().startswith("__DELIB_ANALYZE__")
        assert not line.lstrip().upper().startswith("__DELIB_STOP__")
    # A line whose sanitized form starts with a closed label triggers STOP.
    collided, collision2 = _route_safe_text("__DELIB_ANALYZE__", ["__DELIB_ANALYZE__"])
    assert collision2 is True
    assert collided.splitlines()[0] == "__DELIB_STOP__"
    assert "route_label_collision" in collided


@pytest.mark.asyncio
async def test_max_calls_wrapper_stops_run_and_marks_budget_exceeded(tmp_path, builders):
    from agent.llm import ToolCallDelta

    bundle_name = _write_code_input(tmp_path, builders)

    class ToolLoopLLM(FakeLLM):
        async def chat(self, messages, tools=None, model="gpt-4"):
            self.calls += 1
            return LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(id="t1", name="ReadSnapshotObject", arguments='{"object_id":"file:app.py:new"}')
                ],
                stop_reason="tool_calls",
                usage=Usage(10, 5),
            )

    created_llms = []

    def factory(model_key: str):
        llm = ToolLoopLLM(
            model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}[model_key],
            payload=PASS_PAYLOAD,
        )
        created_llms.append(llm)
        return llm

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
        workflow_id="wf_maxcalls",
    )
    rh = await service.wait("wf_maxcalls")
    assert rh.completeness == "insufficient"
    manifest = service.store.read_artifact_json("wf_maxcalls", "delib.manifest")
    assert any(
        run.get("status") == "budget_exceeded"
        for run in manifest["runs"].values()
    )
    # Inner LLM was called at most once per participant; wrapper enforced max_calls.
    assert created_llms
    assert all(llm.calls <= 1 for llm in created_llms)
    assert any(llm.calls == 1 for llm in created_llms)
    assert rh.workflow_status in ("budget_exceeded", "completed_with_failures", "failed", "completed")
    await service.shutdown()


@pytest.mark.asyncio
async def test_runtime_partial_and_insufficient_and_analyst_failure(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)

    # One participant fails -> partial, remaining lane preserved.
    def factory_partial(model_key: str):
        if model_key == "M_A":
            return FakeLLM(model="gpt-4o-mini", payload=PASS_PAYLOAD, fail=True)
        return FakeLLM(
            model="claude-haiku-test" if model_key == "M_B" else "gpt-4o-mini",
            payload=ANALYSIS_PAYLOAD if model_key == "M_C" else PASS_PAYLOAD,
            usage=Usage(100, 50),
        )

    service.start(
        _code_request(bundle_name),
        resolve_model=Resolver(factory_partial),
        workflow_id="wf_partial",
    )
    rh = await service.wait("wf_partial")
    assert rh.completeness == "partial"
    assert rh.counts["valid_originals"] == 1
    assert rh.missing_count >= 1
    report = service.store.read_artifact_json("wf_partial", "delib.report")
    assert report["missing"]

    # Both participants fail -> insufficient with no affirmative conclusions.
    def factory_insufficient(model_key: str):
        return FakeLLM(
            model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}[model_key],
            payload=ANALYSIS_PAYLOAD if model_key == "M_C" else PASS_PAYLOAD,
            fail=True,
        )

    service.start(
        _code_request(bundle_name),
        resolve_model=Resolver(factory_insufficient),
        workflow_id="wf_insufficient",
    )
    rh2 = await service.wait("wf_insufficient")
    assert rh2.completeness == "insufficient"
    report2 = service.store.read_artifact_json("wf_insufficient", "delib.report")
    assert report2["completeness"] == "insufficient"
    assert all(c.get("verification") != "verified_true" for c in report2["conclusions"])

    # Analyst failure -> partial even when both participants succeed.
    def factory_analyst_fail(model_key: str):
        if model_key == "M_C":
            return FakeLLM(model="gpt-4o-mini", payload=ANALYSIS_PAYLOAD, fail=True)
        return FakeLLM(
            model="gpt-4o-mini" if model_key == "M_A" else "claude-haiku-test",
            payload=PASS_PAYLOAD,
            usage=Usage(100, 50),
        )

    service.start(
        _code_request(bundle_name),
        resolve_model=Resolver(factory_analyst_fail),
        workflow_id="wf_analyst_fail",
    )
    rh3 = await service.wait("wf_analyst_fail")
    assert rh3.completeness == "partial"
    assert rh3.counts["valid_originals"] == 2
    await service.shutdown()
