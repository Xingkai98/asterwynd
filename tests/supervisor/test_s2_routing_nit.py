"""S2 review NIT regressions: bounded Thread text, explicit_action, /thread rule."""
from __future__ import annotations

import asyncio

import pytest

from agent.config import AsterwyndConfig, SupervisorConfig
from agent.cost_tracker import CostLedger
from agent.llm import LLMResponse, Usage
from agent.supervisor.service import SupervisorService
from agent.supervisor.threads import THREAD_LOG_TEXT_LIMIT, ThreadManager
from tests.support.llm_harness import ScriptedLLM


def _service(tmp_path, worker_llm):
    return SupervisorService(
        workspace_root=tmp_path,
        llm=worker_llm,
        config=AsterwyndConfig(supervisor=SupervisorConfig(enabled=True)),
        cost_ledger=CostLedger(),
        router_llm=ScriptedLLM(model="router"),
        worker_llm=worker_llm,
    )


class _GatedLLM(ScriptedLLM):
    def __init__(self, responses):
        super().__init__(responses, model="worker")
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        if self._first:
            self._first = False
            self.started.set()
            await self.gate.wait()
        return await super().chat(messages, tools, model)


def test_thread_log_text_is_bounded_summary(tmp_path):
    manager = ThreadManager(tmp_path)
    thread = manager.create_thread("b-1", goal="g")
    long_text = "U" * 1000
    entry = manager.append_user(thread.id, long_text)
    assert len(entry.text) == THREAD_LOG_TEXT_LIMIT
    assert entry.text.endswith("…")
    assert long_text not in entry.text
    sys_entry = manager.append_system(thread.id, "S" * 1000)
    assert len(sys_entry.text) <= THREAD_LOG_TEXT_LIMIT
    short = manager.append_user(thread.id, "short")
    assert short.text == "short"


@pytest.mark.asyncio
async def test_long_user_input_is_bounded_in_thread_but_full_in_worker_task(tmp_path):
    llm = ScriptedLLM(
        [LLMResponse(content="handled", stop_reason="end_turn", usage=Usage(3, 1))],
        model="worker",
    )
    service = _service(tmp_path, llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="long")
    long_text = "T" * 1200
    result = await service.send_message(bot.id, long_text, thread_id=thread.id)
    assert result["route"] == "fast"
    await service.wait_for_thread(thread.id, timeout_s=5)

    worker_users = [m for m in llm.calls[0].messages if m.role == "user"]
    assert worker_users[0].content == long_text
    entries = service.threads.entries(thread.id)
    assert len(entries[0].text) <= THREAD_LOG_TEXT_LIMIT
    assert long_text not in entries[0].text


@pytest.mark.asyncio
async def test_unknown_explicit_action_is_rejected_not_dispatched(tmp_path):
    llm = ScriptedLLM([LLMResponse(content="must not run")], model="worker")
    service = _service(tmp_path, llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="g")
    result = await service.send_message(
        bot.id, "do it", thread_id=thread.id, explicit_action="explode"
    )
    assert result["status"] == "error"
    assert result["error"] == "unknown_action"
    assert result["action"] == "explode"
    assert result["route"] == "fast"
    assert llm.call_count == 0
    assert service.threads.entries(thread.id) == []
    assert service.threads.get_thread(thread.id).dedupe_key is None

    missing = await service.send_message(
        bot.id, "steer something", explicit_action="steer"
    )
    assert missing["status"] == "error"
    assert missing["error"] == "missing_thread_id"
    assert llm.call_count == 0


@pytest.mark.asyncio
async def test_explicit_cancel_logs_message_and_attaches_dedupe(tmp_path):
    llm = _GatedLLM(
        [LLMResponse(content="late", stop_reason="end_turn", usage=Usage(2, 1))]
    )
    service = _service(tmp_path, llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="cancel")
    started = await service.send_message(bot.id, "long task", thread_id=thread.id)
    await asyncio.wait_for(llm.started.wait(), timeout=3)

    cancelled = await service.send_message(
        bot.id,
        "please cancel",
        thread_id=thread.id,
        explicit_action="cancel",
        dedupe_key="cancel-1",
    )
    assert cancelled["route"] == "fast"
    assert cancelled["status"] == "cancelled"
    meta = service.threads.get_thread(thread.id)
    assert "user:cancel-1" in meta.dedupe_keys
    assert meta.dedupe_key == "user:cancel-1"
    texts = [e.text for e in service.threads.entries(thread.id)]
    assert "please cancel" in texts
    assert any(t.startswith("[cancelled]") for t in texts)
    # The first run was cancelled while gated before its provider call returned.
    assert llm.call_count == 0

    again = await service.send_message(
        bot.id,
        "cancel again",
        thread_id=thread.id,
        explicit_action="cancel",
        dedupe_key="cancel-1",
    )
    assert again["status"] == "duplicate"
    assert again["deduplicated"] is True
    texts_after = [e.text for e in service.threads.entries(thread.id)]
    assert "cancel again" not in texts_after
    assert started["run_id"] == service.threads.get_thread(thread.id).worker["run_id"]


@pytest.mark.asyncio
async def test_thread_rule_without_body_is_rejected_without_command_leak(tmp_path):
    llm = ScriptedLLM([LLMResponse(content="must not run")], model="worker")
    service = _service(tmp_path, llm)
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="rule")
    for text in (f"/thread {thread.id}", f"@thread:{thread.id}"):
        result = await service.send_message(bot.id, text)
        assert result["status"] == "error"
        assert result["error"] == "empty_message"
        assert result["route"] == "rule"
        assert result["thread_id"] == thread.id
    assert llm.call_count == 0
    assert service.threads.entries(thread.id) == []


@pytest.mark.asyncio
async def test_summary_chars_only_caps_worker_result_not_fixed_thread_log_limit(tmp_path):
    llm = ScriptedLLM(
        [
            LLMResponse(
                content="W" * 200,
                stop_reason="end_turn",
                usage=Usage(3, 2),
            )
        ],
        model="worker",
    )
    service = SupervisorService(
        workspace_root=tmp_path,
        llm=llm,
        config=AsterwyndConfig(
            supervisor=SupervisorConfig(enabled=True, summary_chars=20)
        ),
        cost_ledger=CostLedger(),
        router_llm=ScriptedLLM(model="router"),
        worker_llm=llm,
    )
    bot = service.create_bot(name="main")
    thread = service.threads.create_thread(bot.id, goal="limits")
    long_text = "U" * 1000
    await service.send_message(bot.id, long_text, thread_id=thread.id)
    await service.wait_for_thread(thread.id, timeout_s=5)
    entries = service.threads.entries(thread.id)
    # Thread log text limit is the fixed THREAD_LOG_TEXT_LIMIT (240), not summary_chars.
    assert len(entries[0].text) == THREAD_LOG_TEXT_LIMIT
    assert THREAD_LOG_TEXT_LIMIT != 20
    worker_entries = [e for e in entries if e.speaker and e.speaker.startswith("worker:")]
    assert len(worker_entries) == 1
    summary_part = worker_entries[0].text.split("] ", 1)[1].split(" | trace:", 1)[0]
    assert len(summary_part) <= 20
    assert summary_part.startswith("W")
