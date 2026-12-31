"""S2 Web API entry: Bot identity / Bot chat / message routing / Thread inspection."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from agent.config import AsterwyndConfig, SupervisorConfig
from agent.llm import LLMResponse, ToolCallDelta, Usage
from tests.support.llm_harness import ScriptedLLM
from web.server import create_app


class _BranchLLM:
    """Routes by tool schema: router has DispatchWorker, worker has Bash, bot has memory only."""

    def __init__(self):
        self.router_calls = 0
        self.worker_calls = 0
        self.bot_calls = 0

    async def chat(self, messages, tools=None, model="gpt-4"):
        names = {t["function"]["name"] for t in (tools or [])}
        if "DispatchWorker" in names:
            self.router_calls += 1
            if self.router_calls == 1:
                return LLMResponse(
                    content=None,
                    tool_calls=[
                        ToolCallDelta(
                            id="r1",
                            name="DispatchWorker",
                            arguments=json.dumps({"goal": "修 test_x", "task": "修 test_x"}),
                        )
                    ],
                    stop_reason="tool_calls",
                    usage=Usage(2, 1),
                )
            return LLMResponse(content="routed", stop_reason="end_turn", usage=Usage(2, 1))
        if "Bash" in names:
            self.worker_calls += 1
            return LLMResponse(
                content=f"fixed test_x (worker {self.worker_calls})",
                stop_reason="end_turn",
                usage=Usage(5, 2),
            )
        self.bot_calls += 1
        return LLMResponse(
            content="bot reply", stop_reason="end_turn", usage=Usage(2, 1)
        )


def _enabled_config():
    return AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))


@pytest.mark.asyncio
async def test_web_supervisor_disabled_by_default(tmp_path):
    app = create_app(ScriptedLLM(), workspace_root=tmp_path)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/supervisor/bots")
    assert resp.status_code == 403
    assert resp.json()["error"] == "supervisor_disabled"


@pytest.mark.asyncio
async def test_web_bot_chat_and_message_routing_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    llm = _BranchLLM()
    app = create_app(llm, config=_enabled_config(), workspace_root=tmp_path)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/supervisor/bots",
            json={"name": "Aster", "persona": "assistant", "system_prompt": "help"},
        )
        assert created.status_code == 200
        bot = created.json()["bot"]
        bot_id = bot["id"]

        listed = await client.get("/api/supervisor/bots")
        assert [b["id"] for b in listed.json()["bots"]] == [bot_id]
        fetched = await client.get(f"/api/supervisor/bots/{bot_id}")
        assert fetched.json()["bot"]["persona"] == "assistant"

        chat = await client.post(
            f"/api/supervisor/bots/{bot_id}/chat",
            json={"message": "hello bot"},
        )
        assert chat.status_code == 200
        assert chat.json()["content"] == "bot reply"
        assert chat.json()["session_id"] == f"bot-{bot_id}"
        assert llm.bot_calls == 1

        routed = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={
                "content": "修 test_x",
                "dedupe_key": "evt-web-1",
                "wait": True,
                "timeout_s": 5,
            },
        )
        assert routed.status_code == 200, routed.text
        payload = routed.json()
        assert payload["route"] == "router"
        assert payload["waited"]["status"] == "completed"
        thread_id = payload["thread_id"]
        assert llm.router_calls == 2
        assert llm.worker_calls == 1

        thread_resp = await client.get(f"/api/supervisor/threads/{thread_id}")
        assert thread_resp.status_code == 200
        thread_payload = thread_resp.json()
        texts = [e["text"] for e in thread_payload["entries"]]
        assert "修 test_x" in texts
        assert any(t.startswith("[completed] fixed test_x") for t in texts)
        trace_refs = thread_payload["thread"]["worker"]["trace_refs"]
        assert trace_refs and (tmp_path / trace_refs[0]).is_file()

        # Fast Path second message via thread_id: Router is not called again.
        second = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={
                "content": "also check lint",
                "thread_id": thread_id,
                "wait": True,
                "timeout_s": 5,
            },
        )
        assert second.status_code == 200, second.text
        assert second.json()["route"] == "fast"
        assert second.json()["waited"]["status"] == "completed"
        assert llm.router_calls == 2
        assert llm.worker_calls == 2

        threads = await client.get("/api/supervisor/threads", params={"bot_id": bot_id})
        assert threads.json()["count"] == 1
        assert threads.json()["threads"][0]["id"] == thread_id


def test_web_server_does_not_import_supervisor_at_module_load():
    repo_root = Path(__file__).resolve().parents[2]
    code = (
        "import sys, web.server; "
        "assert 'agent.supervisor.service' not in sys.modules, "
        "sorted(k for k in sys.modules if k.startswith('agent.supervisor'))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
