"""S3 Web supervisor Worker self-write suppression regression."""
from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from agent.config import (
    AsterwyndConfig,
    SupervisorConfig,
    TriggerRuleConfig,
    TriggerSourceConfig,
    TriggersConfig,
)
from agent.llm import LLMResponse, ToolCallDelta, Usage
from agent.triggers.runtime import TriggerRuntime
from agent.triggers.self_write import SelfWriteRegistry
from agent.triggers.sources import FsTriggerSource
from agent.triggers.store import TriggerStateStore
from web.server import create_app


class _WebWriteWorkerLLM:
    """Router creates a thread; Worker writes docs/web-generated.md via Write."""

    def __init__(self):
        self.router_calls = 0
        self.worker_calls = 0

    async def chat(self, messages, tools=None, model="gpt-4"):
        names = {tool["function"]["name"] for tool in (tools or [])}
        if "DispatchWorker" in names:
            self.router_calls += 1
            if self.router_calls == 1:
                return LLMResponse(
                    content=None,
                    tool_calls=[
                        ToolCallDelta(
                            id="route-web-1",
                            name="DispatchWorker",
                            arguments=json.dumps(
                                {"goal": "写文件", "task": "写文件"},
                                ensure_ascii=False,
                            ),
                        )
                    ],
                    stop_reason="tool_calls",
                    usage=Usage(2, 1),
                )
            return LLMResponse(content="routed", stop_reason="end_turn", usage=Usage(2, 1))
        self.worker_calls += 1
        if self.worker_calls == 1:
            return LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="worker-write-1",
                        name="Write",
                        arguments=json.dumps(
                            {
                                "path": "docs/web-generated.md",
                                "content": "web worker output",
                            },
                            ensure_ascii=False,
                        ),
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(5, 2),
            )
        return LLMResponse(
            content="web worker wrote file",
            stop_reason="end_turn",
            usage=Usage(5, 2),
        )


def _enabled_config():
    return AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))


@pytest.mark.asyncio
async def test_web_supervisor_worker_write_suppressed_by_later_fs_poll(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "input.md").write_text("v1", encoding="utf-8")
    fs_config = TriggerSourceConfig(
        id="docs-watch", type="fs", bot_id="", paths=("docs",), prompt="变化 {op}: {path}"
    )
    state_store = TriggerStateStore(tmp_path)
    baseline = FsTriggerSource(
        fs_config,
        workspace_root=tmp_path,
        state_store=state_store,
        self_writes=SelfWriteRegistry(tmp_path),
    )
    assert baseline.poll(1000) == []

    llm = _WebWriteWorkerLLM()
    app = create_app(llm, config=_enabled_config(), workspace_root=tmp_path)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/supervisor/bots",
            json={"name": "Aster", "persona": "assistant"},
        )
        assert created.status_code == 200, created.text
        bot_id = created.json()["bot"]["id"]
        routed = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"content": "写文件", "wait": True, "timeout_s": 5},
        )
        assert routed.status_code == 200, routed.text
        payload = routed.json()
        assert payload["route"] == "router"
        assert payload["waited"]["status"] == "completed"
        thread_id = payload["thread_id"]

    assert (docs / "web-generated.md").read_text(encoding="utf-8") == "web worker output"
    service = app.state.supervisor_services[str(tmp_path.resolve())]
    run_id = service.threads.get_thread(thread_id).worker["run_id"]
    assert run_id
    registry_entries = json.loads(
        (tmp_path / ".asterwynd" / "supervisor" / "triggers" / "self_writes.json").read_text(
            encoding="utf-8"
        )
    )["entries"]
    assert any(
        entry["relative_path"] == "docs/web-generated.md"
        and entry["actor_run_id"] == run_id
        and entry["tool"] == "Write"
        for entry in registry_entries
    )

    runtime = TriggerRuntime(
        service,
        config=TriggersConfig(
            enabled=True,
            default_bot_id=bot_id,
            sources=(
                TriggerSourceConfig(
                    id="docs-watch",
                    type="fs",
                    bot_id=bot_id,
                    paths=("docs",),
                    prompt="变化 {op}: {path}",
                ),
            ),
            rules=(
                TriggerRuleConfig(
                    id="docs-to-thread",
                    source="fs",
                    source_id="docs-watch",
                    path_prefix="docs/",
                    bot_id=bot_id,
                    thread_id=thread_id,
                ),
            ),
        ),
    )
    polled = await runtime.run_once(now=1001, wait=True, timeout_s=5)
    assert polled["dispatched"] == 0
    assert polled["counts"]["self_write_suppressed"] == 1
    assert polled["suppressed"][0]["actor_run_id"] == run_id
    assert llm.worker_calls == 2
    assert llm.router_calls == 2
    entries = service.threads.entries(thread_id)
    assert len(entries) == 2  # original user message + worker completed summary
