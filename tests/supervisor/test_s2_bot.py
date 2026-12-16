"""S2 Bot: persistent identity, Bot-level session, home memory injection, rollback."""
from __future__ import annotations

import json

import pytest

from agent.config import AsterwyndConfig, SupervisorConfig
from agent.cost_tracker import CostLedger
from agent.llm import LLMResponse, ToolCallDelta, Usage
from agent.session import SessionStore, is_internal_session_id
from agent.supervisor.service import SupervisorDisabledError, SupervisorService
from tests.support.llm_harness import ScriptedLLM


def _config(enabled: bool = True):
    return AsterwyndConfig(supervisor=SupervisorConfig(enabled=enabled))


def _service(tmp_path, llm, *, config=None):
    return SupervisorService(
        workspace_root=tmp_path,
        llm=llm,
        config=config or _config(),
        cost_ledger=CostLedger(),
        worker_llm=llm,
    )


def test_disabled_supervisor_is_rollback_switch(tmp_path):
    with pytest.raises(SupervisorDisabledError):
        _service(tmp_path, ScriptedLLM(), config=_config(False))


def test_bot_identity_persists_across_restart(tmp_path):
    service = _service(tmp_path, ScriptedLLM(model="bot"))
    bot = service.create_bot(
        name="Aster",
        persona="concise personal assistant",
        system_prompt="Remember user preferences.",
    )
    assert bot.id.startswith("b")
    assert f"bot-{bot.id}" and is_internal_session_id(f"bot-{bot.id}")

    reopened = _service(tmp_path, ScriptedLLM(model="bot"))
    loaded = reopened.get_bot(bot.id)
    assert loaded is not None
    assert loaded.name == "Aster"
    assert loaded.persona == "concise personal assistant"
    assert loaded.system_prompt == "Remember user preferences."
    assert [b.id for b in reopened.list_bots()] == [bot.id]


@pytest.mark.asyncio
async def test_bot_session_is_persistent_separate_from_project_sessions(tmp_path):
    llm1 = ScriptedLLM(
        [LLMResponse(content="hi there", stop_reason="end_turn", usage=Usage(4, 2))],
        model="bot",
    )
    service = _service(tmp_path, llm1)
    bot = service.create_bot(name="Aster")
    first = await service.bot_chat(bot.id, "hello")
    assert first["session_id"] == f"bot-{bot.id}"
    assert first["content"] == "hi there"
    assert is_internal_session_id(first["session_id"])

    bot_store = SessionStore(first["session_dir"])
    snapshot = bot_store.load(first["session_id"])
    assert snapshot is not None
    assert snapshot.kind == "bot_chat"
    assert [m.content for m in snapshot.messages if m.role == "user"] == ["hello"]
    # Not written into the normal project run session store.
    project_store = SessionStore(str(tmp_path / ".asterwynd" / "sessions"))
    assert project_store.load(first["session_id"]) is None

    # New process/service resumes the same Bot session from SessionStore.
    llm2 = ScriptedLLM(
        [LLMResponse(content="remembered", stop_reason="end_turn", usage=Usage(4, 2))],
        model="bot",
    )
    service2 = _service(tmp_path, llm2, config=_config())
    second = await service2.bot_chat(bot.id, "second message")
    assert second["content"] == "remembered"
    seen = llm2.calls[0].messages
    contents = [m.content for m in seen if m.role in {"user", "assistant"}]
    assert "hello" in contents and "hi there" in contents
    assert "second message" in contents
    assert any("Session resumed" in str(c) for c in contents)


@pytest.mark.asyncio
async def test_bot_home_memory_saved_via_tool_is_injected_after_restart(tmp_path):
    llm1 = ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="mem-1",
                        name="SaveMemory",
                        arguments=json.dumps(
                            {
                                "type": "user",
                                "name": "answer-style",
                                "description": "User prefers concise answers",
                                "body": "User prefers concise answers with code examples.",
                            }
                        ),
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(10, 5),
            ),
            LLMResponse(content="noted", stop_reason="end_turn", usage=Usage(5, 3)),
        ],
        model="bot",
    )
    service = _service(tmp_path, llm1)
    bot = service.create_bot(
        name="Aster", persona="assistant", system_prompt="Help the user."
    )
    await service.bot_chat(bot.id, "remember my answer style")
    memory_dir = tmp_path / ".asterwynd" / "supervisor" / "bots" / bot.id / "memory"
    assert (memory_dir / "answer-style.md").is_file()
    assert (memory_dir / "MEMORY.md").is_file()

    # New process: memory persists; ContextBuilder injects identity + Bot Memory.
    llm2 = ScriptedLLM(
        [LLMResponse(content="you like concise answers", stop_reason="end_turn")],
        model="bot",
    )
    service2 = _service(tmp_path, llm2)
    await service2.bot_chat(bot.id, "what is my style?")
    call = llm2.calls[0]
    tool_names = {tool["function"]["name"] for tool in call.tools}
    assert {"SaveMemory", "RecallMemory", "SearchMemory"} <= tool_names
    assert "Bash" not in tool_names and "Edit" not in tool_names
    system_blocks = call.messages[0].content
    if isinstance(system_blocks, list):
        prompt = "\n".join(block.text for block in system_blocks)
    else:
        prompt = str(system_blocks)
    assert "## Bot Identity" in prompt
    assert "Aster" in prompt and "assistant" in prompt and "Help the user." in prompt
    assert "## Bot Memory" in prompt
    assert "answer-style" in prompt or "concise" in prompt


@pytest.mark.asyncio
async def test_bot_memory_is_isolated_between_bots(tmp_path):
    service = _service(tmp_path, ScriptedLLM(model="bot"))
    a = service.create_bot(name="A")
    b = service.create_bot(name="B")
    service.bot_memory(a.id).save(
        type="user", name="secret-a", description="only A", body="secret for A"
    )
    assert "secret for A" in service.bot_memory(a.id).recall()
    assert "secret for A" not in service.bot_memory(b.id).recall()


@pytest.mark.asyncio
async def test_bot_context_injects_bounded_thread_digest(tmp_path):
    llm = ScriptedLLM([LLMResponse(content="ok", stop_reason="end_turn")], model="bot")
    service = _service(tmp_path, llm)
    bot = service.create_bot(name="Aster", persona="assistant")
    thread = service.threads.create_thread(bot.id, goal="fix test_x")
    service.threads.append_user(thread.id, "修 test_x")
    service.threads.append_worker_result(
        thread.id,
        subagent_id="sa-1",
        run_id="run-9",
        status="completed",
        summary="fixed test_x",
        trace_ref=".asterwynd/traces/run-9.json",
        result_ref="artifact://agent/worker-run-9/result",
    )
    await service.bot_chat(bot.id, "what happened?")
    call = llm.calls[0]
    blocks = call.messages[0].content
    prompt = "\n".join(b.text for b in blocks) if isinstance(blocks, list) else str(blocks)
    assert f"Thread {thread.id}" in prompt
    assert "fix test_x" in prompt
    assert "fixed test_x" in prompt
    assert ".asterwynd/traces/run-9.json" in prompt


class _GatedBotLLM:
    def __init__(self):
        self.calls: list[list] = []
        self.started = __import__("asyncio").Event()
        self.gate = __import__("asyncio").Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.calls.append(list(messages))
        if self._first:
            self._first = False
            self.started.set()
            await self.gate.wait()
        user_text = next(
            (str(m.content) for m in reversed(messages) if m.role == "user"), ""
        )
        if "first" in user_text:
            content = "reply first"
        elif "second" in user_text:
            content = "reply second"
        else:
            content = "reply"
        return LLMResponse(
            content=content, stop_reason="end_turn", usage=Usage(2, 1)
        )


@pytest.mark.asyncio
async def test_bot_concurrent_chat_is_serialized_and_snapshot_is_complete(tmp_path):
    """Regression (S2 review MEDIUM): concurrent Bot chat must not interleave."""
    import asyncio

    llm = _GatedBotLLM()
    service = _service(tmp_path, llm)
    bot = service.create_bot(name="Aster")

    first_task = asyncio.create_task(service.bot_chat(bot.id, "first question"))
    await asyncio.wait_for(llm.started.wait(), timeout=2)
    second_task = asyncio.create_task(service.bot_chat(bot.id, "second question"))
    await asyncio.sleep(0.05)
    # Second chat must wait behind the per-Bot lock; no interleaved second LLM call.
    assert len(llm.calls) == 1

    llm.gate.set()
    first_result, second_result = await asyncio.gather(first_task, second_task)
    assert len(llm.calls) == 2
    assert first_result["content"] == "reply first"
    assert second_result["content"] == "reply second"

    second_call = llm.calls[1]
    user_contents = [m.content for m in second_call if m.role == "user"]
    assert "first question" in user_contents
    assert "second question" in user_contents
    assert user_contents.index("first question") < user_contents.index("second question")

    store = SessionStore(first_result["session_dir"])
    snapshot = store.load(first_result["session_id"])
    assert snapshot is not None
    user_msgs = [m.content for m in snapshot.messages if m.role == "user"]
    assert user_msgs == ["first question", "second question"]
    assistant_msgs = [m.content for m in snapshot.messages if m.role == "assistant"]
    assert "reply first" in assistant_msgs and "reply second" in assistant_msgs
