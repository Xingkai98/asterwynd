"""Web API additions for the Supervisor v1 Bots Tab (issue #355).

Covers the read-only evidence APIs (cost / triggers status / traces / bot
memory + supervisor overview), derived Bot/Thread activity fields, Thread
route display metadata, disabled-precedence/lazy-import constraints, and the
real Slow/Fast response shapes the frontend classifies.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from agent.config import (
    AsterwyndConfig,
    CostBudgetConfig,
    SupervisorConfig,
    TriggerRuleConfig,
    TriggerSourceConfig,
    TriggersConfig,
)
from agent.cost_tracker import CostLedger
from agent.llm import LLMResponse, ToolCallDelta, Usage
from agent.supervisor.models import Thread
from agent.supervisor.service import SupervisorService
from agent.supervisor.tools import ROUTER_TOOL_NAMES
from agent.triggers.paths import self_writes_path
from agent.triggers.self_write import SelfWriteRegistry
from agent.triggers.store import TriggerStateStore
from tests.support.llm_harness import ScriptedLLM
from web.server import create_app


def _enabled_config(**kwargs) -> AsterwyndConfig:
    supervisor = kwargs.pop("supervisor", SupervisorConfig(enabled=True))
    return AsterwyndConfig(supervisor=supervisor, **kwargs)


def _router_dispatch_llm(task: str, *, thread_id: str | None = None, goal: str | None = None):
    args = {"goal": goal or task, "task": task}
    if thread_id:
        args["thread_id"] = thread_id
    return ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="route-1",
                        name="DispatchWorker",
                        arguments=json.dumps(args, ensure_ascii=False),
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(2, 1),
            ),
            LLMResponse(content="routed", stop_reason="end_turn", usage=Usage(2, 1)),
        ],
        model="router-mini",
    )


def _worker_llm(text: str = "worker done"):
    return ScriptedLLM(
        [LLMResponse(content=text, stop_reason="end_turn", usage=Usage(5, 2))],
        model="worker-model",
    )


class _GatedWorkerLLM(ScriptedLLM):
    def __init__(self, responses):
        super().__init__(responses, model="worker-model")
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        if self._first:
            self._first = False
            self.started.set()
            await self.gate.wait()
        return await super().chat(messages, tools, model)


def _inject_service(tmp_path, *, router_llm, worker_llm, config=None, ledger=None):
    """Create the app and pre-populate its per-workspace SupervisorService.

    Lets tests supply separate router/worker scripted LLMs and gated workers
    while exercising the real HTTP routes (which reuse the cached service).
    """
    cfg = config or _enabled_config()
    worker_base = worker_llm or ScriptedLLM(model="worker-base")
    Path(tmp_path).mkdir(parents=True, exist_ok=True)
    app = create_app(worker_base, config=cfg, workspace_root=tmp_path)
    service = SupervisorService(
        workspace_root=tmp_path,
        llm=worker_base,
        config=cfg,
        cost_ledger=ledger or app.state.session_manager.cost_ledger,
        router_llm=router_llm,
        worker_llm=worker_base,
    )
    app.state.supervisor_services[str(Path(tmp_path).resolve())] = service
    return app, service


@pytest.mark.asyncio
async def test_bots_tab_endpoints_disabled_and_module_lazy_import(tmp_path):
    app = create_app(ScriptedLLM(), workspace_root=tmp_path)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for path in (
            "/api/supervisor/cost",
            "/api/supervisor/triggers/status",
            "/api/supervisor/traces",
            "/api/supervisor/traces/run-1",
            "/api/supervisor/bots/b1",
        ):
            resp = await client.get(path)
            assert resp.status_code == 403, (path, resp.text)
            assert resp.json()["error"] == "supervisor_disabled"
        run_once = await client.post("/api/supervisor/triggers/run-once", json={})
        assert run_once.status_code == 403
        assert run_once.json()["error"] == "supervisor_disabled"

    repo_root = Path(__file__).resolve().parents[2]
    code = (
        "import sys, web.server; "
        "assert 'agent.supervisor' not in sys.modules, sorted(k for k in sys.modules if k.startswith('agent.supervisor')); "
        "assert 'agent.triggers' not in sys.modules, sorted(k for k in sys.modules if k.startswith('agent.triggers'))"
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


@pytest.mark.asyncio
async def test_bot_detail_memory_supervisor_overview_and_derived_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    app, service = _inject_service(
        tmp_path, router_llm=ScriptedLLM(model="r"), worker_llm=ScriptedLLM(model="w")
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/supervisor/bots",
            json={"name": "Aster", "persona": "assistant", "system_prompt": "be brief"},
        )
        assert created.status_code == 200
        bot = created.json()["bot"]
        assert bot["status"] == "idle"
        assert bot["thread_count"] == 0
        assert bot["active_threads"] == 0
        assert bot["queued_threads"] == 0
        assert bot["latest_thread"] is None
        assert bot["memory_count"] == 0

        memory = service.bot_memory(bot["id"])
        assert memory.save("user", "zeta", "zeta desc", "z" * 500).startswith("Memory 'zeta'")
        assert memory.save("project", "alpha", "alpha desc", "short body").startswith("Memory 'alpha'")

        listed = await client.get("/api/supervisor/bots")
        assert listed.json()["bots"][0]["memory_count"] == 2

        detail = await client.get(f"/api/supervisor/bots/{bot['id']}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["bot"]["id"] == bot["id"]
        assert body["bot"]["memory_count"] == 2
        mem = body["memory"]
        assert mem["dir"] == f".asterwynd/supervisor/bots/{bot['id']}/memory"
        assert mem["count"] == 2
        assert [e["name"] for e in mem["entries"]] == ["alpha", "zeta"]
        zeta = next(e for e in mem["entries"] if e["name"] == "zeta")
        assert zeta["body_preview"].endswith("…")
        assert len(zeta["body_preview"]) <= 401
        assert mem["entries_truncated"] is False
        assert mem["context_sources"] == ["BotIdentity", "MemoryIndex", "ThreadDigest"]
        assert mem["injection"] == {
            "context_builder": True,
            "memory_index": True,
            "scope": "bot_session_only",
        }
        assert "Thread/Worker" in mem["note"]

        sup = body["supervisor"]
        assert sup["enabled"] is True
        assert sup["read_only"] is True
        assert sup["tool_whitelist"] == list(ROUTER_TOOL_NAMES)
        assert len(sup["tool_whitelist"]) == 9
        assert sup["worker_license"] == {
            "max_active": 5,
            "max_queued_runs": 20,
            "max_depth": 3,
        }
        assert sup["worker_inbox_enabled"] is True
        assert sup["worker_mode"] == "build"
        assert "thread_id" in sup["fast_path"]

        # Queued-only Bot status: a thread whose subagent has inbox items but no
        # active run (e.g. between runs) reports status=queued.
        queued_thread = service.threads.create_thread(bot["id"], goal="queued work")
        subagent = service.subagent_manager.create_subagent(
            name="worker-queued", description="queued work"
        )
        queued_thread.worker["subagent_id"] = subagent["subagent_id"]
        queued_thread.worker["run_id"] = None
        service.threads.save_thread(queued_thread)
        item = service.subagent_manager.enqueue_worker_inbox(
            subagent["subagent_id"],
            "queued task",
            source="inbox",
            thread_id=queued_thread.id,
        )
        assert item is not None
        bots_queued = (await client.get("/api/supervisor/bots")).json()
        bot_queued = bots_queued["bots"][0]
        assert bot_queued["status"] == "queued"
        assert bot_queued["active_threads"] == 0
        assert bot_queued["queued_threads"] == 1
        assert bot_queued["thread_count"] == 1
        assert bot_queued["latest_thread"]["id"] == queued_thread.id


@pytest.mark.asyncio
async def test_memory_entries_truncated_at_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    app, service = _inject_service(
        tmp_path, router_llm=ScriptedLLM(model="r"), worker_llm=ScriptedLLM(model="w")
    )
    bot = service.create_bot(name="Aster")

    class _FakeEntry:
        def __init__(self, i):
            from datetime import datetime, timezone

            self.name = f"m{i:03d}"
            self.description = f"desc {i}"
            self.type = "project"
            self.importance = 3
            self.created_at = datetime(2026, 12, 17, tzinfo=timezone.utc)
            self.last_accessed_at = None
            self.body = f"body {i}"

    memory = service.bot_memory(bot.id)
    monkeypatch.setattr(
        type(memory),
        "load_entries",
        lambda self, include_archived=False: [_FakeEntry(i) for i in range(101)],
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(f"/api/supervisor/bots/{bot.id}")
    assert resp.status_code == 200
    mem = resp.json()["memory"]
    assert mem["count"] == 101
    assert len(mem["entries"]) == 100
    assert mem["entries_truncated"] is True
    assert mem["entries"][0]["name"] == "m000"
    assert mem["entries"][-1]["name"] == "m099"


@pytest.mark.asyncio
async def test_thread_and_bot_activity_fields_cover_inbox_promotion_window(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    router_llm = _router_dispatch_llm("修 test_x")
    worker_llm = _GatedWorkerLLM(
        [
            LLMResponse(content="first done", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(content="second done", stop_reason="end_turn", usage=Usage(5, 2)),
        ]
    )
    app, service = _inject_service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        sent = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "修 test_x", "wait": False},
        )
        assert sent.status_code == 200, sent.text
        payload = sent.json()
        assert payload["status"] == "routed"
        assert payload["route"] == "router"
        thread_id = payload["thread_id"]
        assert payload["dispatched"]["status"] == "running"

        await asyncio.wait_for(worker_llm.started.wait(), timeout=3)
        threads = (await client.get("/api/supervisor/threads", params={"bot_id": bot_id})).json()
        assert threads["threads"][0]["route"] == "router"
        assert threads["threads"][0]["running"] is True
        assert threads["threads"][0]["active_run_id"]
        assert threads["threads"][0]["inbox_size"] == 0

        bots_now = (await client.get("/api/supervisor/bots")).json()
        assert bots_now["bots"][0]["status"] == "working"
        assert bots_now["bots"][0]["active_threads"] == 1
        assert bots_now["bots"][0]["thread_count"] == 1
        assert bots_now["bots"][0]["latest_thread"]["id"] == thread_id

        detail = (await client.get(f"/api/supervisor/threads/{thread_id}")).json()
        assert detail["thread"]["route"] == "router"
        assert detail["activity"]["running"] is True
        assert detail["activity"]["active_run_id"] == threads["threads"][0]["active_run_id"]

        # Simulate the gap where the terminal listener already flipped
        # thread.status to idle but the promoted follow-up run is still active.
        thread = service.threads.get_thread(thread_id)
        thread.status = "idle"
        service.threads.save_thread(thread)
        threads_mid = (await client.get("/api/supervisor/threads", params={"bot_id": bot_id})).json()
        assert threads_mid["threads"][0]["running"] is True

        # Fast Path follow-up while busy queues into the worker inbox.
        queued = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "also check lint", "thread_id": thread_id, "wait": False},
        )
        assert queued.status_code == 200, queued.text
        q = queued.json()
        assert q["status"] == "inbox_queued"
        assert q["queued"] is True
        assert q["inbox_position"] == 1
        assert q["route"] == "fast"

        threads_busy = (await client.get("/api/supervisor/threads", params={"bot_id": bot_id})).json()
        item = threads_busy["threads"][0]
        assert item["route"] == "fast"
        assert item["inbox_size"] == 1
        assert item["queued"] is True

        worker_llm.gate.set()
        waited = await service.wait_for_thread(thread_id, timeout_s=5)
        assert waited["status"] == "completed"

        threads_done = (await client.get("/api/supervisor/threads", params={"bot_id": bot_id})).json()
        item_done = threads_done["threads"][0]
        assert item_done["running"] is False
        assert item_done["inbox_size"] == 0
        assert item_done["queued"] is False
        assert item_done["route"] == "fast"
        bots_done = (await client.get("/api/supervisor/bots")).json()
        assert bots_done["bots"][0]["status"] == "idle"
        assert bots_done["bots"][0]["active_threads"] == 0
        assert len(service.threads.get_thread(thread_id).worker["run_ids"]) == 2


@pytest.mark.asyncio
async def test_cost_endpoint_shared_ledger_and_budget_boundaries(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    router_llm = _router_dispatch_llm("task")
    worker_llm = _worker_llm("done")
    app, service = _inject_service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        sent = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "跑一下", "wait": True, "timeout_s": 5},
        )
        assert sent.status_code == 200
        cost = (await client.get("/api/supervisor/cost")).json()
        snap = service.cost_ledger.daily_budget_snapshot()
        assert cost["snapshot"]["date"] == snap["date"]
        assert cost["snapshot"]["used_usd"] == snap["used_usd"]
        assert cost["snapshot"]["enforced"] is False
        assert cost["budget_exceeded"] is False
        assert cost["recent"], "expected recent ledger entries"
        assert cost["recent"][0].get("phase")
        assert "model" in cost["recent"][0]

    ledger = CostLedger(daily_usd_limit=0.000001, ledger_path=None)
    ledger.record(
        "gpt-4o",
        input_tokens=10_000,
        output_tokens=1_000,
        session_id="s1",
        phase="worker",
        ts=datetime.now(timezone.utc).isoformat(),
    )
    cfg = _enabled_config(cost_budget=CostBudgetConfig(daily_usd=0.000001))
    app2, _ = _inject_service(
        tmp_path / "ws2",
        router_llm=ScriptedLLM(model="r"),
        worker_llm=ScriptedLLM(model="w"),
        config=cfg,
        ledger=ledger,
    )
    transport2 = ASGITransport(app=app2)
    async with AsyncClient(transport=transport2, base_url="http://test") as client:
        cost2 = (await client.get("/api/supervisor/cost")).json()
        assert cost2["snapshot"]["enforced"] is True
        assert cost2["snapshot"]["used_usd"] > 0
        assert cost2["budget_exceeded"] is True


def _fs_triggers_config(bot_id: str) -> TriggersConfig:
    return TriggersConfig(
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
                id="docs-rule",
                source="fs",
                source_id="docs-watch",
                path_prefix="docs/",
                bot_id=bot_id,
            ),
        ),
    )


@pytest.mark.asyncio
async def test_triggers_status_and_run_once_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "input.md").write_text("v1", encoding="utf-8")
    # Router gets called by the fs rule (Slow Path) and just replies.
    router_llm = ScriptedLLM([LLMResponse(content="noted", stop_reason="end_turn")], model="r")
    worker_llm = ScriptedLLM(model="w")
    pre_service = SupervisorService(
        workspace_root=tmp_path,
        llm=worker_llm,
        config=_enabled_config(),
        cost_ledger=CostLedger(),
        router_llm=router_llm,
        worker_llm=worker_llm,
    )
    bot_id = pre_service.create_bot(name="Aster").id
    cfg = _enabled_config(triggers=_fs_triggers_config(bot_id))
    app, service = _inject_service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm, config=cfg
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:

        # Baseline poll (first fs poll only builds the snapshot).
        first = await client.post(
            "/api/supervisor/triggers/run-once", json={"wait": False}
        )
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert first_body["status"] == "ok"
        assert first_body["dispatched"] == 0

        (docs / "input.md").write_text("v2", encoding="utf-8")
        second = await client.post(
            "/api/supervisor/triggers/run-once", json={"wait": False}
        )
        assert second.status_code == 200, second.text
        second_body = second.json()
        assert second_body["status"] == "ok"
        assert second_body["dispatched"] == 1
        assert second_body["counts"]["errors"] == 0

        status = (await client.get("/api/supervisor/triggers/status")).json()
        assert status["enabled"] is True
        assert status["config"]["sources"][0]["id"] == "docs-watch"
        src = status["sources"][0]
        assert src["state"]["initialized"] is True
        assert src["state"]["tracked_files"] == 1
        assert src["state"]["seq"] >= 1
        assert src["pending"] == 0
        assert src["last_triggered_at"]
        assert status["evidence_total"] >= 1
        assert status["error_count"] == 0
        assert status["last_evidence"]["summary"] == "routed"
        assert status["recent_evidence"]
        assert "files" not in src["state"]
        assert status["self_writes"]["count"] == 0

        # >20 evidence window: last_triggered_at for docs-watch must still come
        # from the full evidence list, not only recent_evidence.
        store = TriggerStateStore(tmp_path)
        for i in range(21):
            store.append_evidence(
                {
                    "source": "cron",
                    "source_id": "noise-source",
                    "summary": "routed",
                    "route": "fast",
                    "status": "routed",
                    "ts": f"2026-12-17T01:{i % 60:02d}:00+00:00",
                }
            )
        status2 = (await client.get("/api/supervisor/triggers/status")).json()
        assert status2["evidence_total"] >= 22
        assert len(status2["recent_evidence"]) == 20
        docs_src = next(s for s in status2["sources"] if s["id"] == "docs-watch")
        assert docs_src["last_triggered_at"]

        unknown = await client.post(
            "/api/supervisor/triggers/run-once", json={"source": "nope", "wait": False}
        )
        assert unknown.status_code == 200
        assert unknown.json()["status"] == "error"
        assert unknown.json()["error"] == "unknown_source"


@pytest.mark.asyncio
async def test_triggers_disabled_when_supervisor_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = _enabled_config()  # triggers disabled by default
    app, _ = _inject_service(
        tmp_path, router_llm=ScriptedLLM(model="r"), worker_llm=ScriptedLLM(model="w"), config=cfg
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status = await client.get("/api/supervisor/triggers/status")
        assert status.status_code == 200
        assert status.json()["enabled"] is False
        run_once = await client.post("/api/supervisor/triggers/run-once", json={})
        assert run_once.status_code == 400
        assert run_once.json()["error"] == "triggers_disabled"


@pytest.mark.asyncio
async def test_run_once_reports_dispatch_failure_in_counts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("v1", encoding="utf-8")
    router_llm = ScriptedLLM([RuntimeError("router exploded")], model="r")
    worker_llm = ScriptedLLM(model="w")
    pre_service = SupervisorService(
        workspace_root=tmp_path,
        llm=worker_llm,
        config=_enabled_config(),
        cost_ledger=CostLedger(),
        router_llm=router_llm,
        worker_llm=worker_llm,
    )
    bot_id = pre_service.create_bot(name="Aster").id
    cfg = _enabled_config(triggers=_fs_triggers_config(bot_id))
    app, service = _inject_service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm, config=cfg
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/api/supervisor/triggers/run-once", json={"wait": False})
        (docs / "a.md").write_text("v2", encoding="utf-8")
        resp = await client.post("/api/supervisor/triggers/run-once", json={"wait": False})
        body = resp.json()
        assert body["status"] == "ok"
        assert body["counts"]["errors"] == 1
        assert body["results"][0]["status"] == "router_error"
        # The error is visible to the UI/evidence even though top status is ok.
        status = (await client.get("/api/supervisor/triggers/status")).json()
        assert status["error_count"] >= 1


@pytest.mark.asyncio
async def test_slow_and_fast_response_shapes_and_thread_route(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    router_llm = _router_dispatch_llm("慢路径任务")
    worker_llm = _worker_llm("fixed it")
    app, service = _inject_service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        slow = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "慢路径任务", "wait": True, "timeout_s": 5},
        )
        assert slow.status_code == 200, slow.text
        body = slow.json()
        assert body["status"] == "routed"
        assert body["route"] == "router"
        assert body["dispatched"]["status"] in {"running", "completed"}
        thread_id = body["thread_id"]
        thread = service.threads.get_thread(thread_id)
        assert thread.route == "router"
        listed = (await client.get("/api/supervisor/threads", params={"bot_id": bot_id})).json()
        assert listed["threads"][0]["route"] == "router"
        detail = (await client.get(f"/api/supervisor/threads/{thread_id}")).json()
        assert detail["thread"]["route"] == "router"

        # Fast Path second message updates route to fast.
        fast = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "fast follow-up", "thread_id": thread_id, "wait": True, "timeout_s": 5},
        )
        assert fast.status_code == 200, fast.text
        assert fast.json()["route"] == "fast"
        assert service.threads.get_thread(thread_id).route == "fast"
        detail2 = (await client.get(f"/api/supervisor/threads/{thread_id}")).json()
        assert detail2["thread"]["route"] == "fast"

        # Fast Path unknown_thread is an HTTP 200 status error without error field.
        unknown = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "x", "thread_id": "tmissing"},
        )
        assert unknown.status_code == 200
        assert unknown.json()["status"] == "unknown_thread"

        # Old Thread JSON without route reads back empty string.
        old = Thread.from_dict({"id": "told", "bot_id": bot_id, "goal": "g"})
        assert old.route == ""
        assert old.to_dict()["route"] == ""


@pytest.mark.asyncio
async def test_slow_path_dispatch_error_and_router_completed_shapes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # Slow Path Router dispatches to a missing thread -> dispatched.status=error
    # while Router top-level status remains "routed" (the frontend must treat
    # this as an error because error takes precedence).
    router_error_dispatch = ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="route-bad",
                        name="DispatchWorker",
                        arguments=json.dumps({"thread_id": "tmissing", "task": "x"}),
                    )
                ],
                stop_reason="tool_calls",
            ),
            LLMResponse(content="routed", stop_reason="end_turn"),
        ],
        model="r",
    )
    app, _ = _inject_service(
        tmp_path,
        router_llm=router_error_dispatch,
        worker_llm=ScriptedLLM(model="w"),
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        resp = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages", json={"message": "x"}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "routed"
        assert body["dispatched"]["status"] == "error"
        assert body["dispatched"]["error"] == "unknown_thread"

    router_completed = ScriptedLLM(
        [LLMResponse(content="just chatting", stop_reason="end_turn")], model="r"
    )
    app2, _ = _inject_service(
        tmp_path / "ws2",
        router_llm=router_completed,
        worker_llm=ScriptedLLM(model="w"),
    )
    transport2 = ASGITransport(app=app2)
    async with AsyncClient(transport=transport2, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        resp = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages", json={"message": "hello"}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "router_completed"
        assert body["router_response"] == "just chatting"
        assert body["actions"] == []
        assert body["dispatched"] is None


@pytest.mark.asyncio
async def test_slow_path_inbox_queued_position_is_nested(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    router_llm = ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="route-inbox",
                        name="DispatchWorker",
                        arguments=json.dumps({"thread_id": None, "task": "first"}),
                    )
                ],
                stop_reason="tool_calls",
            ),
            LLMResponse(content="routed", stop_reason="end_turn"),
        ],
        model="r",
    )
    worker_llm = _GatedWorkerLLM(
        [
            LLMResponse(content="first done", stop_reason="end_turn"),
            LLMResponse(content="second done", stop_reason="end_turn"),
        ]
    )
    app, service = _inject_service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        # Create the thread + start the gated worker via Fast Path.
        thread = service.threads.create_thread(bot_id, goal="inbox")
        first = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "first", "thread_id": thread.id, "wait": False},
        )
        assert first.status_code == 200
        await asyncio.wait_for(worker_llm.started.wait(), timeout=3)

        # Slow Path now routes a second dispatch to the same busy thread.
        router_llm.responses = [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="route-inbox-2",
                        name="DispatchWorker",
                        arguments=json.dumps({"thread_id": thread.id, "task": "second"}),
                    )
                ],
                stop_reason="tool_calls",
            ),
            LLMResponse(content="routed again", stop_reason="end_turn"),
        ]
        router_llm._next_index = 0
        second = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "second via slow", "wait": False},
        )
        assert second.status_code == 200, second.text
        body = second.json()
        assert body["status"] == "routed"
        assert body["route"] == "router"
        assert body["queued"] is True
        assert "inbox_position" not in body
        assert body["dispatched"]["status"] == "inbox_queued"
        assert body["dispatched"]["inbox_position"] == 1
        worker_llm.gate.set()
        await service.wait_for_thread(thread.id, timeout_s=5)


@pytest.mark.asyncio
async def test_traces_list_detail_and_path_boundaries(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    router_llm = _router_dispatch_llm("trace task")
    worker_llm = _worker_llm("done")
    app, service = _inject_service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        other_id = (
            await client.post("/api/supervisor/bots", json={"name": "Other"})
        ).json()["bot"]["id"]
        sent = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "trace task", "wait": True, "timeout_s": 5},
        )
        assert sent.status_code == 200
        thread_id = sent.json()["thread_id"]
        thread = service.threads.get_thread(thread_id)
        run_id = thread.worker["run_id"]
        trace_dir = tmp_path / ".asterwynd" / "traces"
        assert (trace_dir / f"{run_id}.json").is_file()

        listed = await client.get("/api/supervisor/traces", params={"bot_id": bot_id})
        assert listed.status_code == 200
        body = listed.json()
        assert body["count"] == 1
        assert body["matched_total"] == 1
        assert body["truncated"] is False
        tr = body["traces"][0]
        assert tr["run_id"] == run_id
        assert tr["trace_ref"] == f".asterwynd/traces/{run_id}.json"
        assert tr["status"] == "completed"
        assert tr["thread_id"] == thread_id
        assert tr["step_count"] >= 4
        assert "duration_seconds" in tr
        assert tr["updated_at"].endswith("+00:00")

        other = await client.get("/api/supervisor/traces", params={"bot_id": other_id})
        assert other.json()["count"] == 0
        unknown_bot = await client.get(
            "/api/supervisor/traces", params={"bot_id": "bunknown"}
        )
        assert unknown_bot.status_code == 404
        assert unknown_bot.json()["error"] == "unknown_bot"

        detail = await client.get(f"/api/supervisor/traces/{run_id}")
        assert detail.status_code == 200
        assert detail.json()["run_id"] == run_id
        assert detail.json()["trace"]["steps"]

        # Corrupt/invalid/symlink files are skipped by the list, never 500.
        (trace_dir / "broken.json").write_text("{not json", encoding="utf-8")
        (trace_dir / "badtxt.json").write_bytes(b"\xff\xfe")
        (trace_dir / "bad name.json").write_text("{}", encoding="utf-8")
        alias = trace_dir / "alias.json"
        alias.symlink_to(trace_dir / f"{run_id}.json")
        listed2 = (await client.get("/api/supervisor/traces", params={"bot_id": bot_id})).json()
        assert listed2["count"] == 1
        assert listed2["traces"][0]["run_id"] == run_id
        # Without a bot_id filter there is no allowed-run whitelist: corrupt,
        # invalid-name and symlink entries must still be skipped safely.
        listed_all = (await client.get("/api/supervisor/traces")).json()
        assert listed_all["count"] == 1
        assert listed_all["traces"][0]["run_id"] == run_id

        alias_detail = await client.get("/api/supervisor/traces/alias")
        assert alias_detail.status_code == 400
        assert alias_detail.json()["error"] == "invalid_run_id"
        corrupt = await client.get("/api/supervisor/traces/broken")
        assert corrupt.status_code == 500
        assert corrupt.json()["error"] == "trace_corrupt"
        corrupt_text = await client.get("/api/supervisor/traces/badtxt")
        assert corrupt_text.status_code == 500
        assert corrupt_text.json()["error"] == "trace_corrupt"
        missing = await client.get("/api/supervisor/traces/tnotfound")
        assert missing.status_code == 404
        assert missing.json()["error"] == "trace_not_found"
        bad_id = await client.get("/api/supervisor/traces/bad!id")
        assert bad_id.status_code == 400
        assert bad_id.json()["error"] == "invalid_run_id"
        reserved = await client.get("/api/supervisor/traces/CON")
        assert reserved.status_code == 400
        assert reserved.json()["error"] == "invalid_run_id"

        limited = await client.get(
            "/api/supervisor/traces", params={"bot_id": bot_id, "limit": 0}
        )
        assert limited.status_code == 200
        assert limited.json()["count"] == 1

    # A symlinked .asterwynd/traces directory pointing outside the workspace is
    # ignored by the list and rejected by the detail endpoint.
    ws_link = tmp_path / "linkws"
    ws_link.mkdir()
    external = tmp_path / "external-traces"
    external.mkdir()
    (external / "runlink.json").write_text(
        json.dumps({"steps": [{"type": "completion", "data": {"status": "completed"}}]}),
        encoding="utf-8",
    )
    (ws_link / ".asterwynd").mkdir()
    (ws_link / ".asterwynd" / "traces").symlink_to(external, target_is_directory=True)
    app_link, _ = _inject_service(
        ws_link,
        router_llm=ScriptedLLM(model="r"),
        worker_llm=ScriptedLLM(model="w"),
    )
    transport_link = ASGITransport(app=app_link)
    async with AsyncClient(transport=transport_link, base_url="http://test") as client:
        listed_link = (
            await client.get("/api/supervisor/traces", params={"workspace": str(ws_link)})
        ).json()
        assert listed_link["count"] == 0
        detail_link = await client.get(
            "/api/supervisor/traces/runlink", params={"workspace": str(ws_link)}
        )
        assert detail_link.status_code == 400
        assert detail_link.json()["error"] == "invalid_run_id"


@pytest.mark.asyncio
async def test_triggers_status_cron_pending_self_writes_and_bool_epoch(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    base_cfg = _enabled_config()
    pre_service = SupervisorService(
        workspace_root=tmp_path,
        llm=ScriptedLLM(model="w"),
        config=base_cfg,
        cost_ledger=CostLedger(),
        router_llm=ScriptedLLM(model="r"),
        worker_llm=ScriptedLLM(model="w"),
    )
    bot_id = pre_service.create_bot(name="Aster").id
    triggers = TriggersConfig(
        enabled=True,
        default_bot_id=bot_id,
        sources=(
            TriggerSourceConfig(
                id="cron-job", type="cron", bot_id=bot_id, every_seconds=60
            ),
            TriggerSourceConfig(
                id="docs-watch", type="fs", bot_id=bot_id, paths=("docs",)
            ),
        ),
    )
    cfg = _enabled_config(triggers=triggers)
    app, _ = _inject_service(
        tmp_path,
        router_llm=ScriptedLLM(model="r"),
        worker_llm=ScriptedLLM(model="w"),
        config=cfg,
    )
    store = TriggerStateStore(tmp_path)
    store.save_source_state(
        "cron-job",
        {
            "version": 2,
            "mode": "every",
            "last_evaluated": "1700000000",
            "pending": ["1700000000", "1700000060"],
        },
    )
    store.save_source_state(
        "docs-watch",
        {"version": 2, "initialized": True, "seq": "not-an-int", "files": {}},
    )
    docs = tmp_path / "docs"
    docs.mkdir()
    target = docs / "note.md"
    target.write_text("hello", encoding="utf-8")
    registry = SelfWriteRegistry(tmp_path)
    recorded = registry.record(target, tool="Write", actor_run_id="run-1")
    assert recorded is not None

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status = (await client.get("/api/supervisor/triggers/status")).json()
        by_id = {item["id"]: item for item in status["sources"]}
        cron = by_id["cron-job"]
        assert cron["pending"] == 2
        assert cron["state"]["pending"] == 2
        assert cron["state"]["pending_buckets"] == ["1700000000", "1700000060"]
        assert cron["state"]["mode"] == "every"
        assert cron["state"]["last_evaluated"] == "1700000000"
        fs = by_id["docs-watch"]
        assert fs["state"]["seq"] == 0
        assert fs["state"]["initialized"] is True
        assert status["self_writes"]["count"] == 1
        entry = status["self_writes"]["entries"][0]
        assert entry["relative_path"] == "docs/note.md"
        assert entry["recorded_at"].endswith("+00:00")
        assert entry["tool"] == "Write"

        # bool is never coerced to epoch 0/1 for recorded_at.
        raw_path = self_writes_path(tmp_path)
        raw_path.write_text(
            json.dumps(
                {
                    "schema": "trigger-self-writes/v1",
                    "entries": [
                        {
                            "relative_path": "docs/bool.md",
                            "recorded_at": True,
                            "tool": "Write",
                            "actor_run_id": "run-2",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        status_bool = (await client.get("/api/supervisor/triggers/status")).json()
        assert status_bool["self_writes"]["entries"][0]["recorded_at"] is None


class _GatedRouterLLM(ScriptedLLM):
    def __init__(self, responses):
        super().__init__(responses, model="r")
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        if self._first:
            self._first = False
            self.started.set()
            await self.gate.wait()
        return await super().chat(messages, tools, model)


@pytest.mark.asyncio
async def test_run_once_concurrent_calls_are_serialized(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("v1", encoding="utf-8")
    router_llm = _GatedRouterLLM(
        [LLMResponse(content="noted", stop_reason="end_turn")]
    )
    worker_llm = ScriptedLLM(model="w")
    pre_service = SupervisorService(
        workspace_root=tmp_path,
        llm=worker_llm,
        config=_enabled_config(),
        cost_ledger=CostLedger(),
        router_llm=router_llm,
        worker_llm=worker_llm,
    )
    bot_id = pre_service.create_bot(name="Aster").id
    cfg = _enabled_config(triggers=_fs_triggers_config(bot_id))
    app, _ = _inject_service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm, config=cfg
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        baseline = await client.post(
            "/api/supervisor/triggers/run-once", json={"wait": False}
        )
        assert baseline.status_code == 200
        (docs / "a.md").write_text("v2", encoding="utf-8")

        first = asyncio.create_task(
            client.post("/api/supervisor/triggers/run-once", json={"wait": False})
        )
        await asyncio.wait_for(router_llm.started.wait(), timeout=3)
        second = asyncio.create_task(
            client.post("/api/supervisor/triggers/run-once", json={"wait": False})
        )
        await asyncio.sleep(0.05)
        # Per-workspace asyncio.Lock holds the second call until the first
        # releases; without it the second would complete immediately.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(second), timeout=0.4)
        assert not second.done()

        router_llm.gate.set()
        first_resp, second_resp = await asyncio.gather(first, second)
        assert first_resp.status_code == 200
        assert second_resp.status_code == 200
        assert first_resp.json()["dispatched"] == 1
        assert second_resp.json()["dispatched"] == 0
        assert first_resp.json()["counts"]["errors"] == 0
        assert second_resp.json()["counts"]["errors"] == 0


@pytest.mark.asyncio
async def test_router_completed_side_effect_action_and_router_error_after_dispatch(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    router_llm = ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="upd-1",
                        name="UpdateThread",
                        arguments=json.dumps({"thread_id": "PLACEHOLDER", "goal": "new goal", "gate": "passed"}),
                    )
                ],
                stop_reason="tool_calls",
            ),
            LLMResponse(content="updated thread", stop_reason="end_turn"),
        ],
        model="r",
    )
    app, service = _inject_service(
        tmp_path,
        router_llm=router_llm,
        worker_llm=ScriptedLLM(model="w"),
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        thread = service.threads.create_thread(bot_id, goal="old goal")
        router_llm.responses[0].tool_calls[0].arguments = json.dumps(
            {"thread_id": thread.id, "goal": "new goal", "gate": "passed"}
        )
        resp = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "update that thread", "wait": False},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "router_completed"
        assert body["route"] == "router"
        assert body["dispatched"] is None
        assert any(action.get("action") == "UpdateThread" for action in body["actions"])
        updated = service.threads.get_thread(thread.id)
        assert updated.goal == "new goal"
        assert updated.gate == "passed"

    # Router error after DispatchWorker has already created/started a thread:
    # response is router_error while actions records DispatchWorker.
    ws2 = tmp_path / "ws2"
    router_dispatch_then_fail = ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="disp-then-fail",
                        name="DispatchWorker",
                        arguments=json.dumps({"goal": "g", "task": "after dispatch"}),
                    )
                ],
                stop_reason="tool_calls",
            ),
            RuntimeError("router exploded after dispatch"),
        ],
        model="r",
    )
    worker_llm = ScriptedLLM(
        [LLMResponse(content="worker finished", stop_reason="end_turn")],
        model="w",
    )
    app2, service2 = _inject_service(
        ws2,
        router_llm=router_dispatch_then_fail,
        worker_llm=worker_llm,
    )
    transport2 = ASGITransport(app=app2)
    async with AsyncClient(transport=transport2, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        resp = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "dispatch then explode", "wait": False},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "router_error"
        assert body["route"] == "router"
        assert "RuntimeError: router exploded after dispatch" in body["reason"]
        assert any(action.get("action") == "DispatchWorker" for action in body["actions"])
        assert body["thread_id"]
        await service2.wait_for_thread(body["thread_id"], timeout_s=5)


@pytest.mark.asyncio
async def test_slow_path_queue_full_when_worker_inbox_is_full(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    router_llm = ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="route-qf",
                        name="DispatchWorker",
                        arguments=json.dumps({"goal": "third", "task": "third"}),
                    )
                ],
                stop_reason="tool_calls",
            ),
            LLMResponse(content="routed", stop_reason="end_turn"),
        ],
        model="r",
    )
    worker_llm = _GatedWorkerLLM(
        [
            LLMResponse(content="first done", stop_reason="end_turn"),
            LLMResponse(content="second done", stop_reason="end_turn"),
            LLMResponse(content="third done", stop_reason="end_turn"),
        ]
    )
    cfg = _enabled_config(
        supervisor=SupervisorConfig(enabled=True, max_inbox_items=1)
    )
    app, service = _inject_service(
        tmp_path, router_llm=router_llm, worker_llm=worker_llm, config=cfg
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bot_id = (
            await client.post("/api/supervisor/bots", json={"name": "Aster"})
        ).json()["bot"]["id"]
        thread = service.threads.create_thread(bot_id, goal="full inbox")
        router_llm.responses[0].tool_calls[0].arguments = json.dumps(
            {"thread_id": thread.id, "goal": "third", "task": "third"}
        )
        first = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "first", "thread_id": thread.id, "wait": False},
        )
        assert first.status_code == 200, first.text
        await asyncio.wait_for(worker_llm.started.wait(), timeout=3)
        second = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "second", "thread_id": thread.id, "wait": False},
        )
        assert second.status_code == 200, second.text
        assert second.json()["status"] == "inbox_queued"
        assert second.json()["inbox_position"] == 1

        third = await client.post(
            f"/api/supervisor/bots/{bot_id}/messages",
            json={"message": "third via slow", "wait": False},
        )
        assert third.status_code == 200, third.text
        body = third.json()
        assert body["status"] == "queue_full"
        assert body["route"] == "router"
        assert body["thread_id"] == thread.id
        assert body["queued"] is False
        assert body["dispatched"]["status"] == "queue_full"
        assert body["dispatched"]["reason"]
        assert "worker inbox is full" in body["dispatched"]["reason"]
        assert any(action.get("action") == "DispatchWorker" for action in body["actions"])
        worker_llm.gate.set()
        await service.wait_for_thread(thread.id, timeout_s=5)
