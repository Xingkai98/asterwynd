"""S2 Slow Path Router: per-request read_only, exact 9-tool whitelist, router_model."""
from __future__ import annotations

import json

import pytest

from agent.config import AsterwyndConfig, SupervisorConfig
from agent.cost_tracker import CostLedger
from agent.llm import LLMResponse, ToolCallDelta
from agent.question import QuestionAnswer
from agent.supervisor.router import SupervisorRouter, clone_llm_for_model
from agent.supervisor.service import SupervisorService
from agent.supervisor.tools import ROUTER_TOOL_NAMES, RouterContext
from agent.supervisor.models import SupervisorRequest
from tests.support.llm_harness import ScriptedLLM


def _service(tmp_path, *, router_llm=None, worker_llm=None, config=None):
    base = worker_llm or ScriptedLLM(model="worker-base")
    return SupervisorService(
        workspace_root=tmp_path,
        llm=base,
        config=config or AsterwyndConfig(supervisor=SupervisorConfig(enabled=True)),
        cost_ledger=CostLedger(),
        router_llm=router_llm,
        worker_llm=worker_llm or base,
    )


def test_router_tool_whitelist_is_exactly_nine_and_no_write_tools(tmp_path):
    router_llm = ScriptedLLM([LLMResponse(content="ok", stop_reason="end_turn")], model="r")
    service = _service(tmp_path, router_llm=router_llm)
    request = SupervisorRequest(bot_id="b1", text="hello")
    loop1 = SupervisorRouter(service, request).build_loop(RouterContext(bot_id="b1"))
    loop2 = SupervisorRouter(service, request).build_loop(RouterContext(bot_id="b1"))
    assert loop1 is not loop2
    names = {schema["function"]["name"] for schema in loop1.tool_registry.get_all_schemas()}
    assert names == set(ROUTER_TOOL_NAMES)
    assert len(ROUTER_TOOL_NAMES) == 9
    assert names == {
        "ListThreads",
        "ReadThread",
        "DispatchWorker",
        "SteerWorker",
        "CancelRun",
        "AskUser",
        "UpdateThread",
        "GetWorkflow",
        "ReadArtifact",
    }
    assert not ({"Bash", "Edit", "Write"} & names)
    for name in names:
        assert loop1.tool_registry.get_tool(name).name == name
    with pytest.raises(KeyError):
        loop1.tool_registry.get_tool("Bash")


def test_router_does_not_write_router_state_file(tmp_path):
    router_llm = ScriptedLLM([LLMResponse(content="done", stop_reason="end_turn")], model="r")
    service = _service(tmp_path, router_llm=router_llm)
    bot = service.create_bot(name="main")
    import asyncio

    result = asyncio.run(
        SupervisorRouter(
            service, SupervisorRequest(bot_id=bot.id, text="just chat")
        ).route()
    )
    assert result["status"] == "router_completed"
    state_files = list(tmp_path.rglob("router_state.json"))
    assert state_files == []


def test_router_model_config_clones_without_mutating_base(tmp_path):
    base = ScriptedLLM([LLMResponse(content="x")], model="base-model")
    service = SupervisorService(
        workspace_root=tmp_path,
        llm=base,
        config=AsterwyndConfig(
            supervisor=SupervisorConfig(enabled=True, router_model="router-mini")
        ),
        cost_ledger=CostLedger(),
    )
    assert base.model == "base-model"
    assert service.router_llm is not base
    assert service.router_llm.model == "router-mini"
    assert clone_llm_for_model(base, "").model == "base-model"


class _AnswerHandler:
    async def ask_question(self, question):
        return QuestionAnswer(question_id=question.question_id, answer="yes please")


@pytest.mark.asyncio
async def test_router_tools_metadata_and_ask_user(tmp_path):
    service = _service(tmp_path, router_llm=ScriptedLLM(model="r"))
    service.question_handler = _AnswerHandler()
    bot = service.create_bot(name="main")
    ctx = RouterContext(bot_id=bot.id, origin_text="task")
    thread = service.threads.create_thread(bot.id, goal="old")
    from agent.supervisor.tools import build_router_tools

    tools = {tool.name: tool for tool in build_router_tools(service, ctx)}

    listed = json.loads(await tools["ListThreads"].execute())
    assert listed["count"] == 1
    assert listed["threads"][0]["id"] == thread.id

    updated = json.loads(
        await tools["UpdateThread"].execute(
            thread_id=thread.id, goal="new goal", gate="passed", subscriber_mode="live"
        )
    )
    assert updated["thread"]["goal"] == "new goal"
    assert updated["thread"]["gate"] == "passed"
    assert updated["thread"]["subscriber_mode"] == "live"

    read = json.loads(await tools["ReadThread"].execute(thread_id=thread.id))
    assert read["thread"]["id"] == thread.id
    assert ctx.thread_id == thread.id

    unknown = json.loads(await tools["ReadThread"].execute(thread_id="missing"))
    assert unknown["error"] == "unknown_thread"

    asked = json.loads(
        await tools["AskUser"].execute(title="Which?", body="Pick one", options=["yes", "no"])
    )
    assert asked["answer"] == "yes please"

    artifact = json.loads(
        await tools["ReadArtifact"].execute(ref="artifact://agent/missing/result")
    )
    assert artifact["missing"] is True

    workflow = json.loads(await tools["GetWorkflow"].execute(workflow_id="missing-wf"))
    assert isinstance(workflow, dict)


@pytest.mark.asyncio
async def test_router_tools_enforce_bot_ownership(tmp_path):
    """Regression (S2 review MEDIUM): cross-Bot List/Read/Update/Steer/Cancel/Artifact denied."""
    from agent.artifact_store import AgentArtifactStore
    from agent.supervisor.tools import build_router_tools

    service = _service(tmp_path, router_llm=ScriptedLLM(model="r"))
    bot_a = service.create_bot(name="A")
    bot_b = service.create_bot(name="B")
    thread_a = service.threads.create_thread(bot_a.id, goal="a")
    thread_b = service.threads.create_thread(bot_b.id, goal="secret-b")
    service.threads.append_user(thread_b.id, "secret log line")
    # Wire a worker run + artifact owned by Bot B.
    artifact_store = AgentArtifactStore.for_workspace(tmp_path, "worker-runb")
    result_ref_b = artifact_store.save_result("result", "secret B result")
    service.threads.append_worker_result(
        thread_b.id,
        subagent_id="sa-b",
        run_id="runb",
        status="completed",
        summary="secret B result",
        result_ref=result_ref_b,
    )
    # Minimal workflow owner evidence for Bot B.
    class _State:
        subagent_id = "sa-b"
        subagent_ids = []
        item_runs = []

    class _Scheduler:
        workflow_id = "wf-b"
        _states = {"n": _State()}

    service.subagent_manager.register_workflow(_Scheduler())

    ctx_a = RouterContext(bot_id=bot_a.id)
    tools_a = {tool.name: tool for tool in build_router_tools(service, ctx_a)}

    cross_list = json.loads(await tools_a["ListThreads"].execute(bot_id=bot_b.id))
    assert cross_list["error"] == "forbidden_bot"
    assert "threads" not in cross_list

    own_list = json.loads(await tools_a["ListThreads"].execute())
    assert [t["id"] for t in own_list["threads"]] == [thread_a.id]

    cross_read = json.loads(
        await tools_a["ReadThread"].execute(thread_id=thread_b.id)
    )
    assert cross_read["error"] == "thread_not_owned"
    assert "entries" not in cross_read
    assert ctx_a.thread_id is None

    cross_update = json.loads(
        await tools_a["UpdateThread"].execute(
            thread_id=thread_b.id, goal="hacked", gate="passed"
        )
    )
    assert cross_update["error"] == "thread_not_owned"
    assert service.threads.get_thread(thread_b.id).goal == "secret-b"
    assert service.threads.get_thread(thread_b.id).gate == "open"

    cross_dispatch = json.loads(
        await tools_a["DispatchWorker"].execute(
            thread_id=thread_b.id, task="hijack"
        )
    )
    assert cross_dispatch["error"] == "thread_not_owned"
    assert len(service.threads.entries(thread_b.id)) == 2  # user + worker, unchanged

    cross_steer = json.loads(
        await tools_a["SteerWorker"].execute(
            thread_id=thread_b.id, message="steer hijack"
        )
    )
    assert cross_steer["status"] == "error"
    assert cross_steer["error"] == "thread_not_owned"

    cross_cancel = json.loads(
        await tools_a["CancelRun"].execute(thread_id=thread_b.id)
    )
    assert cross_cancel["status"] == "error"
    assert cross_cancel["error"] == "thread_not_owned"

    cross_artifact = json.loads(
        await tools_a["ReadArtifact"].execute(ref=result_ref_b)
    )
    assert cross_artifact["forbidden"] is True
    assert cross_artifact["error"] == "artifact_not_owned"
    assert cross_artifact["content"] == ""

    own_artifact = json.loads(
        await tools_a["ReadArtifact"].execute(ref=result_ref_b)
    )
    assert own_artifact["forbidden"] is True

    cross_workflow = json.loads(
        await tools_a["GetWorkflow"].execute(workflow_id="wf-b")
    )
    assert cross_workflow["error"] == "workflow_not_owned"

    # Bot B can still read its own thread and artifact.
    ctx_b = RouterContext(bot_id=bot_b.id)
    tools_b = {tool.name: tool for tool in build_router_tools(service, ctx_b)}
    own_read = json.loads(
        await tools_b["ReadThread"].execute(thread_id=thread_b.id)
    )
    assert own_read["thread"]["id"] == thread_b.id
    b_artifact = json.loads(
        await tools_b["ReadArtifact"].execute(ref=result_ref_b)
    )
    assert b_artifact["content"] == "secret B result"
    assert not b_artifact.get("forbidden")


class _GatedWorkerLLM:
    def __init__(self):
        import asyncio

        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.started.set()
        await self.gate.wait()
        return LLMResponse(content="done", stop_reason="end_turn")


def _bind_worker(service, thread, subagent_id: str, run_id: str = "run-x") -> None:
    thread.worker["subagent_id"] = subagent_id
    thread.worker["run_id"] = run_id
    thread.worker["run_ids"] = [run_id]
    service.threads.save_thread(thread)


@pytest.mark.asyncio
async def test_steer_cancel_reject_cross_bot_subagent_even_with_own_thread(tmp_path):
    """Regression (S2 final review MEDIUM): subagent ownership checked independently."""
    import asyncio
    from agent.supervisor.tools import build_router_tools

    worker_llm = _GatedWorkerLLM()
    service = _service(
        tmp_path,
        router_llm=ScriptedLLM(model="r"),
        worker_llm=worker_llm,
    )
    bot_a = service.create_bot(name="A")
    bot_b = service.create_bot(name="B")
    thread_a = service.threads.create_thread(bot_a.id, goal="a")
    thread_a2 = service.threads.create_thread(bot_a.id, goal="a2")
    thread_b = service.threads.create_thread(bot_b.id, goal="b")

    sa_a = service.subagent_manager.create_subagent(name="wa")["subagent_id"]
    sa_a2 = service.subagent_manager.create_subagent(name="wa2")["subagent_id"]
    _bind_worker(service, thread_a, sa_a, "run-a")
    _bind_worker(service, thread_a2, sa_a2, "run-a2")

    # Start a real active Worker run for Bot B (gated LLM).
    first_b = await service.send_message(bot_b.id, "b task", thread_id=thread_b.id)
    await asyncio.wait_for(worker_llm.started.wait(), timeout=3)
    sa_b = service.threads.get_thread(thread_b.id).worker["subagent_id"]
    assert sa_b != sa_a
    assert service.subagent_manager.active_run(sa_b) is not None
    entries_b_before = [e.text for e in service.threads.entries(thread_b.id)]

    ctx_a = RouterContext(bot_id=bot_a.id)
    tools_a = {tool.name: tool for tool in build_router_tools(service, ctx_a)}

    # Own thread_id + other Bot's subagent_id must be denied.
    mixed_steer = json.loads(
        await tools_a["SteerWorker"].execute(
            thread_id=thread_a.id, subagent_id=sa_b, message="hijack"
        )
    )
    assert mixed_steer["status"] == "error"
    assert mixed_steer["error"] == "thread_not_owned"
    assert service.subagent_manager.inbox_size(sa_b) == 0
    mixed_cancel = json.loads(
        await tools_a["CancelRun"].execute(
            thread_id=thread_a.id, subagent_id=sa_b
        )
    )
    assert mixed_cancel["status"] == "error"
    assert mixed_cancel["error"] == "thread_not_owned"
    assert service.subagent_manager.active_run(sa_b) is not None
    assert [e.text for e in service.threads.entries(thread_b.id)] == entries_b_before

    # Subagent-only cross-B attempts are denied too.
    by_subagent = service.steer_worker(
        subagent_id=sa_b, message="hijack", bot_id=bot_a.id
    )
    assert by_subagent["error"] == "thread_not_owned"
    cancel_by_subagent = await service.cancel_run(
        subagent_id=sa_b, bot_id=bot_a.id
    )
    assert cancel_by_subagent["error"] == "thread_not_owned"
    assert service.subagent_manager.inbox_size(sa_b) == 0
    assert service.subagent_manager.active_run(sa_b) is not None

    # Same Bot but thread/subagent binding mismatch is also rejected.
    mismatch_steer = json.loads(
        await tools_a["SteerWorker"].execute(
            thread_id=thread_a.id, subagent_id=sa_a2, message="wrong thread"
        )
    )
    assert mismatch_steer["status"] == "error"
    assert mismatch_steer["error"] == "thread_subagent_mismatch"
    assert service.subagent_manager.inbox_size(sa_a2) == 0
    mismatch_cancel = json.loads(
        await tools_a["CancelRun"].execute(
            thread_id=thread_a.id, subagent_id=sa_a2
        )
    )
    assert mismatch_cancel["status"] == "error"
    assert mismatch_cancel["error"] == "thread_subagent_mismatch"

    # Own thread + own subagent passes ownership (then reports no active run).
    own_steer = service.steer_worker(
        thread_id=thread_a.id, subagent_id=sa_a, message="ok", bot_id=bot_a.id
    )
    assert own_steer["status"] == "no_active_run"

    worker_llm.gate.set()
    waited = await service.wait_for_thread(thread_b.id, timeout_s=5)
    assert waited["status"] == "completed"
    assert first_b["route"] == "fast"


@pytest.mark.asyncio
async def test_workflow_artifact_access_fails_closed_when_scheduler_unregistered(tmp_path):
    """Regression (S2 final review MEDIUM): unknown workflow ownership is denied."""
    from agent.subagent.workflow_store import WorkflowStore
    from agent.supervisor.tools import build_router_tools

    service = _service(tmp_path, router_llm=ScriptedLLM(model="r"))
    bot_a = service.create_bot(name="A")
    bot_b = service.create_bot(name="B")
    thread_b = service.threads.create_thread(bot_b.id, goal="secret")
    _bind_worker(service, thread_b, "sa-b", "run-b")
    wf_store = WorkflowStore.for_workspace(tmp_path, "wf-secret")
    wf_ref = wf_store.save_result("root", "secret workflow body")

    ctx_a = RouterContext(bot_id=bot_a.id)
    tools_a = {tool.name: tool for tool in build_router_tools(service, ctx_a)}
    read_unregistered = json.loads(
        await tools_a["ReadArtifact"].execute(ref=wf_ref)
    )
    assert read_unregistered["forbidden"] is True
    assert read_unregistered["error"] == "artifact_not_owned"
    assert read_unregistered["reason"] == "workflow_ownership_unavailable"
    assert read_unregistered["content"] == ""
    gw_unregistered = json.loads(
        await tools_a["GetWorkflow"].execute(workflow_id="wf-secret")
    )
    assert gw_unregistered["error"] == "workflow_ownership_unavailable"

    # With scheduler registered and owner evidence pointing to Bot B:
    class _State:
        subagent_id = "sa-b"
        subagent_ids = []
        item_runs = []

    class _Scheduler:
        workflow_id = "wf-secret"
        _states = {"n": _State()}

    service.subagent_manager.register_workflow(_Scheduler())
    cross_read = json.loads(
        await tools_a["ReadArtifact"].execute(ref=wf_ref)
    )
    assert cross_read["forbidden"] is True
    assert cross_read["error"] == "artifact_not_owned"
    assert cross_read["reason"] == "workflow_not_owned"
    assert cross_read["content"] == ""
    ctx_b = RouterContext(bot_id=bot_b.id)
    tools_b = {tool.name: tool for tool in build_router_tools(service, ctx_b)}
    own_read = json.loads(await tools_b["ReadArtifact"].execute(ref=wf_ref))
    assert own_read["content"] == "secret workflow body"
    assert not own_read.get("forbidden")

    # Restart: a fresh service has no in-memory scheduler registry -> fail closed
    # even for reads that were previously owner-verified.
    restarted = _service(tmp_path, router_llm=ScriptedLLM(model="r"))
    ctx_a2 = RouterContext(bot_id=bot_a.id)
    tools_a2 = {tool.name: tool for tool in build_router_tools(restarted, ctx_a2)}
    after_restart = json.loads(
        await tools_a2["ReadArtifact"].execute(ref=wf_ref)
    )
    assert after_restart["forbidden"] is True
    assert after_restart["reason"] == "workflow_ownership_unavailable"
    assert after_restart["content"] == ""
    ctx_b2 = RouterContext(bot_id=bot_b.id)
    tools_b2 = {tool.name: tool for tool in build_router_tools(restarted, ctx_b2)}
    own_after_restart = json.loads(
        await tools_b2["ReadArtifact"].execute(ref=wf_ref)
    )
    assert own_after_restart["forbidden"] is True
    assert own_after_restart["content"] == ""


@pytest.mark.asyncio
async def test_own_worker_spill_artifact_allowed_and_other_bot_denied(tmp_path):
    """Regression (S2 final review NIT): run_id-scoped tool-spill refs belong to owner."""
    from agent.artifact_store import AgentArtifactStore
    from agent.supervisor.tools import build_router_tools

    service = _service(tmp_path, router_llm=ScriptedLLM(model="r"))
    bot_a = service.create_bot(name="A")
    bot_b = service.create_bot(name="B")
    thread_a = service.threads.create_thread(bot_a.id, goal="a")
    _bind_worker(service, thread_a, "sa-a", "run-a")
    spill_store = AgentArtifactStore.for_workspace(tmp_path, "run-a")
    spill_ref = spill_store.save_result("spill-key", "own worker spill body")
    bot_store = AgentArtifactStore.for_workspace(tmp_path, f"bot-{bot_a.id}")
    bot_ref = bot_store.save_result("bot-key", "own bot spill body")

    tools_a = {
        tool.name: tool
        for tool in build_router_tools(service, RouterContext(bot_id=bot_a.id))
    }
    tools_b = {
        tool.name: tool
        for tool in build_router_tools(service, RouterContext(bot_id=bot_b.id))
    }
    for ref, expected in (
        (spill_ref, "own worker spill body"),
        (bot_ref, "own bot spill body"),
    ):
        own = json.loads(await tools_a["ReadArtifact"].execute(ref=ref))
        assert own["content"] == expected
        assert not own.get("forbidden")
        other = json.loads(await tools_b["ReadArtifact"].execute(ref=ref))
        assert other["forbidden"] is True
        assert other["error"] == "artifact_not_owned"
        assert other["content"] == ""
