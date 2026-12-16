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
