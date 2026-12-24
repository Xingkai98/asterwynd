"""I1/I2 regression tests: shared-manager store isolation and terminal cleanup."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent.cost_tracker import CostLedger
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.service import DeliberationService
from agent.llm import Usage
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
async def test_shared_manager_keeps_workspace_stores_isolated_from_bound_deliberation(
    tmp_path, builders
):
    """I1: shared main-session manager must not redirect ordinary workflows/snapshots."""
    bundle_name = _write_code_input(tmp_path, builders)
    workspace_factory = StateStoreFactory(tmp_path / "workspace_state", workspace_root=tmp_path)
    manager = SubAgentManager(
        llm=FakeLLM(model="root-model"),
        config=builders.config(tmp_path),
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=CostLedger(),
        state_store_factory=workspace_factory,
    )
    # Ordinary workflow store/read paths before deliberation.
    normal_before = manager.workflow_store("wf_normal_before", create=True)
    assert normal_before.root == tmp_path / "workspace_state" / "workflows" / "wf_normal_before"
    normal_before.save_result("probe", "before")
    snapshot_before = manager._snapshot_store()
    assert Path(snapshot_before._store._root) == tmp_path / "workspace_state" / "subagents"

    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = _resolver()
    service.start(
        _code_request(bundle_name),
        manager=manager,
        resolve_model=resolver,
        workflow_id="wf_bound_shared",
    )
    rh = await service.wait("wf_bound_shared")
    assert rh.completeness == "complete"
    # Bound workflow artifacts/snapshots live in the deliberation state root.
    bound_store = manager.workflow_store("wf_bound_shared", create=False)
    assert bound_store.root == tmp_path / "state" / "workflows" / "wf_bound_shared"
    assert manager.state_store_factory is workspace_factory
    # Ordinary store routing and cached snapshot store are unchanged.
    assert manager._snapshot_store() is snapshot_before
    normal_after = manager.workflow_store("wf_normal_after", create=True)
    assert normal_after.root == tmp_path / "workspace_state" / "workflows" / "wf_normal_after"
    reopened = manager.workflow_store("wf_normal_before", create=False)
    assert reopened.root == tmp_path / "workspace_state" / "workflows" / "wf_normal_before"
    assert reopened.path_for(reopened.ref("probe")).read_text(encoding="utf-8") == "before"
    # Read-only resolution of an unknown workflow must not create a directory.
    missing_id = "wf_readonly_missing"
    missing = manager.workflow_store(missing_id, create=False)
    assert missing.root == tmp_path / "workspace_state" / "workflows" / missing_id
    assert not missing.root.exists()
    # Bound workflow generic read denial remains after cleanup.
    from agent.tools.builtin.subagents import ReadWorkflowResultTool

    result = json.loads(
        await ReadWorkflowResultTool(manager).execute(
            ref="artifact://workflow/wf_bound_shared/delib.report"
        )
    )
    assert result.get("missing") is True
    assert result.get("reason") == "bound_workflow_requires_deliberation_read_api"
    await service.shutdown()


@pytest.mark.asyncio
async def test_terminal_runs_release_bound_contexts_bindings_and_runs(tmp_path, builders):
    """I2: repeated successful runs must not leak runtime objects."""
    bundle_name = _write_code_input(tmp_path, builders)
    manager = SubAgentManager(
        llm=FakeLLM(model="root-model"),
        config=builders.config(tmp_path),
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=CostLedger(),
    )
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = _resolver()
    for index in range(3):
        wf = f"wf_i2_{index}"
        service.start(
            _code_request(bundle_name), manager=manager, resolve_model=resolver, workflow_id=wf
        )
        state = service._runs[wf]
        assert state is not None
        rh = await service.wait(wf)
        assert rh.completeness == "complete"
        assert wf not in service._runs
        assert wf not in manager._bound_contexts
        assert wf not in manager._bound_workflows
        assert not [b for b in manager._bindings if b.startswith(f"b_{wf}_")]
        assert wf not in manager._workflow_stores
        sup = service.supervisor
        assert wf not in sup._managed
        assert wf not in sup._controllers
        assert wf not in sup._leases
        assert wf not in sup._finalized
        assert wf not in sup._heartbeats
        sched = manager._workflows.get(wf)
        if sched is not None:
            assert sched._collect_handlers == {}
            assert sched._bindings == {}
    await service.shutdown()


@pytest.mark.asyncio
async def test_failed_and_cancelled_runs_also_release_runtime_objects(tmp_path, builders):
    bundle_name = _write_code_input(tmp_path, builders)
    manager = SubAgentManager(
        llm=FakeLLM(model="root-model"),
        config=builders.config(tmp_path),
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
        cost_ledger=CostLedger(),
    )
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    resolver, _ = _resolver()

    # Failure path: participant failure -> fails or incomplete; release regardless.
    service.start(
        _code_request(bundle_name),
        manager=manager,
        resolve_model=resolver,
        workflow_id="wf_i2_failed",
    )
    try:
        await service.wait("wf_i2_failed")
    except DeliberationError:
        pass
    assert "wf_i2_failed" not in service._runs
    assert "wf_i2_failed" not in manager._bound_contexts
    assert not [b for b in manager._bindings if b.startswith("b_wf_i2_failed_")]

    # Cancellation path.
    started = asyncio.Event()
    gate = asyncio.Event()

    class GatedLLM(FakeLLM):
        async def chat(self, messages, tools=None, model="gpt-4"):
            started.set()
            await gate.wait()
            return await super().chat(messages, tools=tools, model=model)

    def gated_factory(model_key: str):
        return GatedLLM(
            model={"M_A": "gpt-4o-mini", "M_B": "claude-haiku-test", "M_C": "gpt-4o-mini"}[model_key],
            payload=ANALYSIS_PAYLOAD if model_key == "M_C" else PASS_PAYLOAD,
            usage=Usage(10, 5),
        )

    service.start(
        _code_request(bundle_name),
        manager=manager,
        resolve_model=Resolver(gated_factory),
        workflow_id="wf_i2_cancel",
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    service.cancel("wf_i2_cancel")
    gate.set()
    try:
        await service.wait("wf_i2_cancel")
    except DeliberationError:
        pass
    assert "wf_i2_cancel" not in service._runs
    assert "wf_i2_cancel" not in manager._bound_contexts
    assert not [b for b in manager._bindings if b.startswith("b_wf_i2_cancel_")]
    await service.shutdown()
