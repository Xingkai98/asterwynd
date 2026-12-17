"""Playwright browser regression for the Supervisor v1 Bots Tab (issue #355)."""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

pytest.importorskip("playwright", reason="playwright not installed")

from agent.config import (  # noqa: E402
    AsterwyndConfig,
    SupervisorConfig,
    TriggerRuleConfig,
    TriggerSourceConfig,
    TriggersConfig,
)
from agent.cost_tracker import CostLedger  # noqa: E402
from agent.llm import LLMResponse, ToolCallDelta, Usage  # noqa: E402
from agent.supervisor.service import SupervisorService  # noqa: E402
from tests.support.llm_harness import ScriptedLLM  # noqa: E402
from web.server import create_app  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _router_dispatch_llm(task: str):
    return ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="browser-route-1",
                        name="DispatchWorker",
                        arguments=json.dumps(
                            {"goal": task, "task": task}, ensure_ascii=False
                        ),
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(2, 1),
            ),
            LLMResponse(content="routed", stop_reason="end_turn", usage=Usage(2, 1)),
        ],
        model="router-mini",
    )


def _make_bot(service: SupervisorService, name: str = "Aster") -> str:
    return service.create_bot(name=name, persona="assistant", system_prompt="help").id


def _build_service(
    tmp_path: Path,
    *,
    config: AsterwyndConfig,
    router_llm,
    worker_llm,
    ledger=None,
) -> SupervisorService:
    return SupervisorService(
        workspace_root=tmp_path,
        llm=worker_llm,
        config=config,
        cost_ledger=ledger or CostLedger(),
        router_llm=router_llm,
        worker_llm=worker_llm,
    )


@contextmanager
def _run_app(app):
    import uvicorn

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"{base_url}/api/debug-status", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        pytest.fail("browser web server failed to start")
    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _build_app(tmp_path: Path, *, config: AsterwyndConfig, router_llm, worker_llm, ledger=None):
    app = create_app(worker_llm, config=config, workspace_root=tmp_path)
    service = _build_service(
        tmp_path,
        config=config,
        router_llm=router_llm,
        worker_llm=worker_llm,
        ledger=ledger or app.state.session_manager.cost_ledger,
    )
    app.state.supervisor_services[str(tmp_path.resolve())] = service
    return app, service


@pytest.fixture
async def page():
    from playwright.async_api import Error as PlaywrightError, async_playwright

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True)
        except PlaywrightError as exc:
            pytest.skip(f"playwright chromium unavailable: {exc}")
        context = await browser.new_context()
        page = await context.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        yield page
        if errors:
            await context.close()
            await browser.close()
            pytest.fail(f"Browser JS errors: {errors}")
        await context.close()
        await browser.close()


async def _open_bots(page, base_url: str):
    await page.goto(base_url)
    await page.wait_for_function(
        "window.AsterwyndChatTest && window.AsterwyndChatTest.initDone === true"
    )
    await page.click("#bots-tab")
    await page.wait_for_selector("#bots-view.active")
    await page.wait_for_selector("#bots-main-head")


@pytest.mark.asyncio
async def test_bots_tab_create_bot_send_compact_transcript_thread_and_trace(page, tmp_path):
    cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))
    router_llm = _router_dispatch_llm("修一下 test_x")
    worker_llm = ScriptedLLM(
        [LLMResponse(content="fixed test_x", stop_reason="end_turn", usage=Usage(5, 2))],
        model="worker-model",
    )
    app, service = _build_app(tmp_path, config=cfg, router_llm=router_llm, worker_llm=worker_llm)
    with _run_app(app) as base_url:
        await _open_bots(page, base_url)
        await page.wait_for_selector("#bots-new-btn")
        await page.click("#bots-new-btn")
        await page.wait_for_selector("#bots-dialog:not([hidden])")
        assert await page.get_attribute("#bots-dialog", "role") == "dialog"
        await page.fill("#bots-new-name", "Aster")
        await page.fill("#bots-new-persona", "assistant")
        await page.fill("#bots-new-system-prompt", "helpful")
        await page.click('#bots-new-bot-form button[type="submit"]')
        await page.wait_for_selector("#bots-dialog", state="hidden")
        await page.wait_for_selector("#bots-list .bot-row.active")
        assert "Aster" in await page.inner_text("#bots-main-name")
        assert await page.inner_text("#bots-main-status") == "idle"

        await page.fill("#bots-input", "修一下 test_x")
        await page.press("#bots-input", "Enter")
        await page.wait_for_selector(".bots-row.reply", timeout=10000)
        reply = page.locator(".bots-row.reply").first
        reply_text = await reply.inner_text()
        assert "Slow Path Router" in reply_text
        assert "completed" in reply_text
        assert "fixed test_x" in reply_text
        assert "Trace" in reply_text and "Thread" in reply_text and "result_ref" in reply_text

        thread_id = await page.evaluate(
            "() => (window.AsterwyndBots._state.threads[0] || {}).id || ''"
        )
        assert thread_id
        await page.wait_for_function(
            "(tid) => { const st = window.AsterwyndBots._state; "
            "return st.threads.some(t => t.id === tid && !t.running && Number(t.inbox_size || 0) === 0) "
            "&& st.bots.some(b => b.status === 'idle' && b.thread_count === 1); }",
            arg=thread_id,
            timeout=10000,
        )
        # Left bot row reflects thread count after refresh.
        assert "1 threads" in await page.inner_text("#bots-list .bot-row.active")

        # Click Trace link -> right Trace tab with step timeline.
        await reply.locator(".bots-actions a", has_text="Trace").click()
        await page.wait_for_selector('.bots-rtab.active[data-bots-right="trace"]')
        await page.wait_for_selector(".bots-trace-step")
        trace_text = await page.inner_text("#bots-rbody")
        assert "completion" in trace_text
        assert "user_message" in trace_text

        # Click Thread link -> Threads view with expanded detail + RoomLog.
        await reply.locator(".bots-actions a", has_text="Thread").click()
        await page.wait_for_selector("#bots-threads-view:not([hidden])")
        await page.wait_for_selector(".bots-thread-detail")
        detail_text = await page.inner_text(".bots-thread-detail")
        assert "修一下 test_x" in detail_text
        assert "fixed test_x" in detail_text
        assert thread_id in detail_text

        # Back to Chat; click reply row to expand detail row.
        await page.click("#bots-chat-tab")
        await page.wait_for_selector("#bots-chat-view:not([hidden])")
        await page.locator(".bots-row.reply .content").first.click(position={"x": 40, "y": 8})
        await page.wait_for_selector(".bots-expand")
        expand_text = await page.inner_text(".bots-expand")
        assert "goal" in expand_text and "result_ref" in expand_text and "run_id" in expand_text

        # Right drawer tabs render read-only evidence.
        await page.click('.bots-rtab[data-bots-right="overview"]')
        overview = await page.inner_text("#bots-rbody")
        assert "Bot 身份" in overview and "Supervisor" in overview
        assert "9/9" in overview
        await page.click('.bots-rtab[data-bots-right="memory"]')
        assert "Home Memory" in await page.inner_text("#bots-rbody")
        await page.click('.bots-rtab[data-bots-right="cost"]')
        assert "今日 Cost" in await page.inner_text("#bots-rbody")
        await page.click('.bots-rtab[data-bots-right="triggers"]')
        assert "只读源" in await page.inner_text("#bots-rbody")


@pytest.mark.asyncio
async def test_bots_tab_queue_feedback_xss_and_mobile_panels(page, tmp_path):
    cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))
    app, service = _build_app(
        tmp_path,
        config=cfg,
        router_llm=ScriptedLLM(model="r"),
        worker_llm=ScriptedLLM(model="w"),
    )
    with _run_app(app) as base_url:
        async def messages_handler(route):
            try:
                payload = route.request.post_data_json or {}
            except Exception:
                payload = {}
            message = payload.get("message") or ""
            if message == "FORCE_QUEUED":
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "status": "inbox_queued",
                            "queued": True,
                            "inbox_position": 2,
                            "thread_id": "t-fake",
                            "route": "fast",
                        }
                    ),
                )
                return
            if message == "FORCE_QUEUE_FULL":
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "status": "queue_full",
                            "route": "fast",
                            "thread_id": "t-fake",
                            "reason": "worker inbox is full",
                        }
                    ),
                )
                return
            await route.continue_()

        await page.route("**/api/supervisor/bots/*/messages", messages_handler)
        await _open_bots(page, base_url)
        await page.click("#bots-new-btn")
        await page.wait_for_selector("#bots-dialog:not([hidden])")
        xss_name = '<img src=x onerror="window.__xss=1">'
        await page.fill("#bots-new-name", xss_name)
        await page.click('#bots-new-bot-form button[type="submit"]')
        await page.wait_for_selector("#bots-dialog", state="hidden")
        await page.wait_for_selector("#bots-list .bot-row.active")
        assert await page.locator("#bots-list img").count() == 0
        assert "<img" in await page.inner_text("#bots-list .bot-row.active")
        assert await page.evaluate("window.__xss === undefined") is True

        # message_queued feedback shows position and clears input.
        await page.fill("#bots-input", "FORCE_QUEUED")
        await page.click("#bots-send-btn")
        await page.wait_for_function(
            "() => Array.from(document.querySelectorAll('.bots-row.event'))"
            ".some(el => el.textContent.includes('已排队 · 位置 2'))"
        )
        assert await page.input_value("#bots-input") == ""

        # queue_full error keeps composer input intact and re-enables send.
        await page.fill("#bots-input", "FORCE_QUEUE_FULL")
        await page.click("#bots-send-btn")
        await page.wait_for_function(
            "() => Array.from(document.querySelectorAll('.bots-row.event'))"
            ".some(el => el.textContent.includes('queue_full') && el.textContent.includes('队列已满'))"
        )
        assert await page.input_value("#bots-input") == "FORCE_QUEUE_FULL"
        assert await page.locator("#bots-send-btn").is_enabled()

        # Narrow viewport: mobile nav appears and switches panels.
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.reload()
        await page.wait_for_function(
            "window.AsterwyndChatTest && window.AsterwyndChatTest.initDone === true"
        )
        await page.click("#bots-tab")
        await page.wait_for_selector("#bots-view.active")
        await page.wait_for_selector(".bots-mobile-nav")
        assert await page.locator(".bots-mobile-nav").is_visible()
        await page.wait_for_function(
            "() => window.AsterwyndBots._state.activeBotId && "
            "document.getElementById('bots-layout').dataset.mobilePanel === 'main'"
        )
        await page.click('.bots-mobile-btn[data-bots-panel="left"]')
        assert await page.evaluate(
            "document.getElementById('bots-layout').dataset.mobilePanel"
        ) == "left"
        await page.wait_for_selector("#bots-list .bot-row.active")
        await page.click("#bots-list .bot-row.active")
        await page.wait_for_function(
            "() => document.getElementById('bots-layout').dataset.mobilePanel === 'main'"
        )
        await page.click('.bots-mobile-btn[data-bots-panel="right"]')
        assert await page.evaluate(
            "document.getElementById('bots-layout').dataset.mobilePanel"
        ) == "right"
        assert await page.locator(".bots-rtabs").is_visible()


@pytest.mark.asyncio
async def test_bots_tab_trigger_run_once_memory_and_workspace_sync(page, tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "input.md").write_text("v1", encoding="utf-8")
    router_llm = ScriptedLLM([], default_response=LLMResponse(content="noted", stop_reason="end_turn"), model="r")
    worker_llm = ScriptedLLM(model="w")
    base_cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))
    tmp_path.mkdir(parents=True, exist_ok=True)
    pre = _build_service(tmp_path, config=base_cfg, router_llm=router_llm, worker_llm=worker_llm)
    bot_id = pre.create_bot(name="Seed", persona="assistant", system_prompt="help").id
    pre.bot_memory(bot_id).save(
        "user", "answer-style", '<script>window.__memxss=1</script>', "concise answers"
    )
    triggers = TriggersConfig(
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
    cfg = AsterwyndConfig(
        supervisor=SupervisorConfig(enabled=True),
        triggers=triggers,
    )
    app, service = _build_app(tmp_path, config=cfg, router_llm=router_llm, worker_llm=worker_llm)
    with _run_app(app) as base_url:
        # Add a second workspace via the API so we can verify selection persistence.
        ws2 = tmp_path.parent / f"{tmp_path.name}-ws2"
        ws2.mkdir()
        req = urllib.request.Request(
            f"{base_url}/api/workspaces",
            data=json.dumps({"path": str(ws2)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=5).read()

        await _open_bots(page, base_url)
        await page.wait_for_selector("#bots-list .bot-row.active")
        assert "Seed" in await page.inner_text("#bots-main-name")
        # Left triggers panel populated, with visible Run once side-effect hint.
        await page.wait_for_function(
            "() => document.getElementById('bots-triggers-panel').textContent.includes('docs-watch')"
        )
        assert "Run once 会派发 Worker" in await page.inner_text("#bots-run-once-note")
        # Memory tab shows seeded entry as plain text (no script execution).
        await page.click('.bots-rtab[data-bots-right="memory"]')
        memory_text = await page.inner_text("#bots-rbody")
        assert "answer-style" in memory_text
        assert await page.evaluate("window.__memxss === undefined") is True
        assert await page.locator("#bots-rbody script").count() == 0

        # Run once baseline then modify file then run once again -> evidence.
        await page.click("#bots-run-once-btn")
        await page.wait_for_function(
            "() => document.getElementById('bots-trigger-result').textContent.includes('polled 0')"
        )
        (docs / "input.md").write_text("v2", encoding="utf-8")
        await page.click("#bots-run-once-btn")
        await page.wait_for_function(
            "() => document.getElementById('bots-trigger-result').textContent.includes('dispatched 1')"
        )
        await page.wait_for_function(
            "() => document.getElementById('bots-last-evidence').textContent.includes('routed')"
        )
        await page.click('.bots-rtab[data-bots-right="triggers"]')
        triggers_text = await page.inner_text("#bots-rbody")
        assert "docs-watch" in triggers_text and "routed" in triggers_text
        assert "Run once 会派发 Worker" in triggers_text

        # Workspace selection persists across Sessions -> Bots navigation.
        await page.select_option("#bots-workspace-select", str(ws2))
        await page.wait_for_function(
            "(ws) => document.getElementById('bots-workspace-select').value === ws",
            arg=str(ws2),
        )
        await page.wait_for_function(
            "(ws) => { const st = window.AsterwyndBots._state; "
            "return st.workspace === ws && st.activeBotId === null; }",
            arg=str(ws2),
        )
        await page.click("#hub-tab")
        await page.wait_for_function(
            "() => document.getElementById('hub-view').classList.contains('active')"
        )
        await page.click("#bots-tab")
        await page.wait_for_selector("#bots-view.active")
        assert await page.input_value("#bots-workspace-select") == str(ws2)

class _ThreadGatedWorkerLLM(ScriptedLLM):
    def __init__(self, responses):
        super().__init__(responses, model="worker-model")
        self.started = threading.Event()
        self.gate = threading.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        if self._first:
            self._first = False
            self.started.set()
            await asyncio.get_running_loop().run_in_executor(None, lambda: self.gate.wait(timeout=15))
        return await super().chat(messages, tools, model)


@pytest.mark.asyncio
async def test_bots_tab_inbox_promotion_polling_and_message_queued_convergence(page, tmp_path):
    cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))
    router_llm = ScriptedLLM(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="promo-route-1",
                        name="DispatchWorker",
                        arguments=json.dumps({"goal": "first task", "task": "first task"}),
                    )
                ],
                stop_reason="tool_calls",
            ),
            LLMResponse(content="routed", stop_reason="end_turn"),
        ],
        model="router-mini",
    )
    worker_llm = _ThreadGatedWorkerLLM(
        [
            LLMResponse(content="first done", stop_reason="end_turn", usage=Usage(5, 2)),
            LLMResponse(content="second done", stop_reason="end_turn", usage=Usage(5, 2)),
        ]
    )
    app, service = _build_app(tmp_path, config=cfg, router_llm=router_llm, worker_llm=worker_llm)
    with _run_app(app) as base_url:
        await _open_bots(page, base_url)
        await page.click("#bots-new-btn")
        await page.wait_for_selector("#bots-dialog:not([hidden])")
        await page.fill("#bots-new-name", "Aster")
        await page.click('#bots-new-bot-form button[type="submit"]')
        await page.wait_for_selector("#bots-list .bot-row.active")

        await page.fill("#bots-input", "first task")
        await page.press("#bots-input", "Enter")
        await page.wait_for_selector(".bots-row.reply", timeout=10000)
        # Wait until the gated worker actually started.
        deadline = time.time() + 5
        while not worker_llm.started.is_set() and time.time() < deadline:
            await asyncio.sleep(0.05)
        assert worker_llm.started.is_set()
        await page.wait_for_function(
            "() => (document.getElementById('bots-main-status').textContent || '').trim() === 'working'"
        )

        # Leaving the Bots view pauses the polling timer; returning resumes it.
        await page.click("#hub-tab")
        await page.wait_for_function(
            "() => document.getElementById('hub-view').classList.contains('active')"
        )
        assert await page.evaluate(
            "window.AsterwyndBots._state.visible === false && "
            "window.AsterwyndBots._state.pollTimer == null"
        ) is True
        await page.click("#bots-tab")
        await page.wait_for_selector("#bots-view.active")
        await page.wait_for_function("() => window.AsterwyndBots._state.visible === true")

        # Synthetic running row has a Thread link but no Trace link (the active
        # run has not written a trace yet); thread detail also hides stale Trace.
        running_row = page.locator(".bots-row.reply").filter(has_text="Worker 运行中")
        await running_row.wait_for(timeout=5000)
        assert await running_row.locator(".bots-actions a", has_text="Trace").count() == 0
        await running_row.locator(".bots-actions a", has_text="Thread").click()
        await page.wait_for_selector(".bots-thread-detail")
        assert await page.locator(".bots-thread-detail button", has_text="查看 Trace").count() == 0
        await page.click("text=在此 Thread 继续发送")
        await page.wait_for_selector("#bots-target-hint:not([hidden])")

        # Send a second message while the worker is busy -> inbox queued.
        await page.fill("#bots-input", "second via inbox")
        await page.press("#bots-input", "Enter")
        await page.wait_for_function(
            "() => Array.from(document.querySelectorAll('.bots-row.event'))"
            ".some(el => el.textContent.includes('已排队 · 位置 1'))"
        )
        await page.wait_for_function(
            "() => document.getElementById('bots-chat-view').textContent.includes('second via inbox')"
        )

        # Release the first run. The second run is promoted from the inbox; the
        # UI must keep polling through the thread.status=idle gap until both
        # worker results land and the message_queued notice converges away.
        worker_llm.gate.set()
        await page.wait_for_function(
            "() => { const text = document.getElementById('bots-chat-view').textContent; "
            "return text.includes('first done') && text.includes('second done'); }",
            timeout=15000,
        )
        await page.wait_for_function(
            "() => { const st = window.AsterwyndBots._state; "
            "return st.threads.length > 0 && st.threads.every(t => !t.running && Number(t.inbox_size || 0) === 0) "
            "&& !st.notices.some(n => n.kind === 'message_queued'); }",
            timeout=15000,
        )
        assert await page.locator(".bots-row.reply.synthetic").count() == 0
        notices_text = await page.inner_text("#bots-chat-view")
        assert "已排队 · 位置 1" not in notices_text
        assert await page.evaluate("window.AsterwyndBots._state.sending") is False
        await page.wait_for_function(
            "() => (document.getElementById('bots-main-status').textContent || '').trim() === 'idle'",
            timeout=15000,
        )



@pytest.mark.asyncio
async def test_bots_tab_run_once_workspace_reset_discards_stale_and_reports_failure(page, tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "input.md").write_text("v1", encoding="utf-8")
    router_llm = ScriptedLLM([], default_response=LLMResponse(content="noted", stop_reason="end_turn"), model="r")
    worker_llm = ScriptedLLM(model="w")
    base_cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))
    pre = _build_service(tmp_path, config=base_cfg, router_llm=router_llm, worker_llm=worker_llm)
    bot_id = _make_bot(pre, "Seed")
    triggers = TriggersConfig(
        enabled=True,
        default_bot_id=bot_id,
        sources=(
            TriggerSourceConfig(
                id="docs-watch", type="fs", bot_id=bot_id, paths=("docs",), prompt="变化 {op}: {path}"
            ),
        ),
        rules=(
            TriggerRuleConfig(
                id="docs-rule", source="fs", source_id="docs-watch", path_prefix="docs/", bot_id=bot_id
            ),
        ),
    )
    cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True), triggers=triggers)
    app, _ = _build_app(tmp_path, config=cfg, router_llm=router_llm, worker_llm=worker_llm)
    ws2 = tmp_path.parent / f"{tmp_path.name}-ws-race"
    ws2.mkdir()
    with _run_app(app) as base_url:
        req = urllib.request.Request(
            f"{base_url}/api/workspaces",
            data=json.dumps({"path": str(ws2)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=5).read()
        started = asyncio.Event()
        mode = {"delay": True}

        async def run_once_handler(route):
            if mode["delay"]:
                started.set()
                await asyncio.sleep(0.5)
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "status": "ok",
                            "dispatched": 5,
                            "polled": 5,
                            "counts": {"polled": 5, "dispatched": 5, "errors": 0},
                            "results": [],
                        }
                    ),
                )
                return
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "ok",
                        "dispatched": 1,
                        "polled": 1,
                        "counts": {"polled": 1, "dispatched": 1, "errors": 1},
                        "results": [{"status": "router_error", "error": "boom"}],
                    }
                ),
            )

        await page.route("**/api/supervisor/triggers/run-once", run_once_handler)
        await _open_bots(page, base_url)
        await page.wait_for_function(
            "() => { const st = window.AsterwyndBots._state; "
            "return st.activeBotId && st.triggers && st.triggers.enabled && "
            "Array.isArray(st.triggers.sources) && st.triggers.sources.length > 0; }"
        )
        await page.wait_for_function("() => !document.getElementById('bots-run-once-btn').disabled")
        await page.click("#bots-run-once-btn")
        await asyncio.wait_for(started.wait(), timeout=3)
        await page.select_option("#bots-workspace-select", str(ws2))
        await page.wait_for_function(
            "(ws) => window.AsterwyndBots._state.workspace === ws", arg=str(ws2)
        )
        await asyncio.sleep(0.7)
        stale = await page.evaluate(
            "() => { const st = window.AsterwyndBots._state; return {workspace: st.workspace, "
            "active: st.activeBotId, result: st.triggerResult, err: st.triggerResultError, "
            "busy: st.runOnceBusy}; }"
        )
        assert stale["workspace"] == str(ws2)
        assert stale["active"] is None
        assert stale["result"] == ""
        assert stale["err"] is False
        assert stale["busy"] is False

        # Switch back to the seeded workspace and check Run once failure detail.
        mode["delay"] = False
        await page.select_option("#bots-workspace-select", str(tmp_path))
        await page.wait_for_function(
            "(ws) => window.AsterwyndBots._state.workspace === ws", arg=str(tmp_path)
        )
        await page.wait_for_function(
            "() => { const st = window.AsterwyndBots._state; "
            "return st.activeBotId && st.triggers && st.triggers.enabled && "
            "!document.getElementById('bots-run-once-btn').disabled; }"
        )
        await page.click("#bots-run-once-btn")
        await page.wait_for_function(
            "() => document.getElementById('bots-trigger-result').textContent.includes('router_error:boom')"
        )
        assert await page.evaluate("window.AsterwyndBots._state.triggerResultError") is True


@pytest.mark.asyncio
async def test_bots_tab_epoch_guard_stale_send_and_dialog_accessibility(page, tmp_path):
    cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))
    app, service = _build_app(
        tmp_path,
        config=cfg,
        router_llm=ScriptedLLM(model="r"),
        worker_llm=ScriptedLLM(model="w"),
    )
    aster_id = service.create_bot(name="Aster", persona="assistant", system_prompt="help").id
    beta_id = service.create_bot(name="Beta", persona="assistant", system_prompt="help").id
    started = asyncio.Event()

    async def messages_handler(route):
        try:
            payload = route.request.post_data_json or {}
        except Exception:
            payload = {}
        if payload.get("message") == "stale send":
            started.set()
            await asyncio.sleep(0.5)
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "running",
                        "route": "fast",
                        "thread_id": "t-stale",
                        "run_id": "r-stale",
                        "queued": False,
                    }
                ),
            )
            return
        await route.continue_()

    await page.route("**/api/supervisor/bots/*/messages", messages_handler)
    with _run_app(app) as base_url:
        await _open_bots(page, base_url)
        await page.wait_for_selector("#bots-list .bot-row.active")
        await page.locator("#bots-list .bot-row", has_text="Aster").click()
        await page.wait_for_function(
            "(id) => window.AsterwyndBots._state.activeBotId === id", arg=aster_id
        )
        await page.fill("#bots-input", "stale send")
        await page.click("#bots-send-btn")
        await asyncio.wait_for(started.wait(), timeout=3)
        await page.locator("#bots-list .bot-row", has_text="Beta").click()
        await page.wait_for_function(
            "(id) => window.AsterwyndBots._state.activeBotId === id", arg=beta_id
        )
        await asyncio.sleep(0.7)
        state = await page.evaluate(
            "() => { const st = window.AsterwyndBots._state; return {active: st.activeBotId, "
            "sending: st.sending, notices: st.notices.length, staleRoute: st.routeByThread['t-stale'] || null}; }"
        )
        assert state["active"] == beta_id
        assert state["sending"] is False
        assert state["notices"] == 0
        assert state["staleRoute"] is None
        assert "stale send" not in await page.inner_text("#bots-chat-view")

        # New-bot dialog focuses the name input and Escape restores focus.
        await page.evaluate("document.getElementById('bots-new-btn').focus()")
        await page.click("#bots-new-btn")
        await page.wait_for_selector("#bots-dialog:not([hidden])")
        assert await page.evaluate("document.activeElement && document.activeElement.id") == "bots-new-name"
        await page.keyboard.press("Escape")
        await page.wait_for_selector("#bots-dialog", state="hidden")
        assert await page.evaluate("window.AsterwyndBots._state.dialogOpen") is False
        assert await page.evaluate("document.activeElement && document.activeElement.id") == "bots-new-btn"


@pytest.mark.asyncio
async def test_bots_tab_mobile_defaults_panel_switches_no_overflow_and_xss(page, tmp_path):
    cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))
    app, service = _build_app(
        tmp_path,
        config=cfg,
        router_llm=ScriptedLLM(model="r"),
        worker_llm=ScriptedLLM(model="w"),
    )
    with _run_app(app) as base_url:
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.goto(base_url)
        await page.wait_for_function(
            "window.AsterwyndChatTest && window.AsterwyndChatTest.initDone === true"
        )
        await page.click("#bots-tab")
        await page.wait_for_selector("#bots-view.active")
        await page.wait_for_function(
            "() => { const st = window.AsterwyndBots._state; return st.initialized && st.bots.length === 0; }"
        )
        await page.wait_for_function(
            "() => document.getElementById('bots-layout').dataset.mobilePanel === 'left'"
        )
        assert await page.locator(".bots-mobile-nav").is_visible()
        widths = await page.evaluate(
            "() => ({doc: document.documentElement.scrollWidth, win: window.innerWidth})"
        )
        assert widths["doc"] <= widths["win"] + 1, widths

        bot = service.create_bot(name="Aster", persona="assistant", system_prompt="help")
        thread = service.threads.create_thread(bot.id, goal="mobile task")
        thread.route = "fast"
        service.threads.save_thread(thread)
        service.threads.append_user(thread.id, "mobile ask")
        xss = '<img src=x onerror="window.__sumxss=1">'
        service.threads.append_worker_result(
            thread.id,
            subagent_id="sa1",
            run_id="mobrun",
            status="completed",
            summary=xss,
            trace_ref=".asterwynd/traces/mobrun.json",
        )
        trace_dir = tmp_path / ".asterwynd" / "traces"
        trace_dir.mkdir(parents=True, exist_ok=True)
        (trace_dir / "mobrun.json").write_text(
            json.dumps(
                {
                    "task_id": "t-mobile",
                    "mode": "build",
                    "session_id": "s-mobile",
                    "run_id": "mobrun",
                    "steps": [
                        {"type": "user_message", "data": {"content": "mobile ask"}},
                        {
                            "type": "tool_result",
                            "data": {
                                "tool_name": "Read",
                                "status": "ok",
                                "observation": '<img src=x onerror="window.__tracexss=1">',
                            },
                        },
                        {
                            "type": "completion",
                            "data": {"status": "completed", "duration_seconds": 1.0, "content": "done"},
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        await page.reload()
        await page.wait_for_function(
            "window.AsterwyndChatTest && window.AsterwyndChatTest.initDone === true"
        )
        await page.click("#bots-tab")
        await page.wait_for_selector("#bots-view.active")
        await page.wait_for_function(
            "() => { const st = window.AsterwyndBots._state; "
            "return st.activeBotId && st.threads.length === 1 && "
            "st.feedRows.some(r => r.type === 'reply'); }"
        )
        await page.wait_for_function(
            "() => document.getElementById('bots-layout').dataset.mobilePanel === 'main'"
        )
        assert await page.locator("#bots-chat-view img").count() == 0
        assert "<img" in await page.inner_text(".bots-row.reply")
        assert await page.evaluate("window.__sumxss === undefined") is True

        # Trace link switches to the right evidence panel on mobile.
        await page.locator(".bots-row.reply .bots-actions a", has_text="Trace").click()
        await page.wait_for_function(
            "() => document.getElementById('bots-layout').dataset.mobilePanel === 'right'"
        )
        await page.wait_for_selector(".bots-trace-step")
        assert await page.locator("#bots-rbody img").count() == 0
        assert await page.evaluate("window.__tracexss === undefined") is True
        assert "<img" in await page.inner_text("#bots-rbody")

        # Thread link switches back to the main panel / Threads view.
        await page.click('.bots-mobile-btn[data-bots-panel="main"]')
        await page.wait_for_function(
            "() => document.getElementById('bots-layout').dataset.mobilePanel === 'main'"
        )
        await page.locator(".bots-row.reply .bots-actions a", has_text="Thread").click()
        await page.wait_for_function(
            "() => document.getElementById('bots-layout').dataset.mobilePanel === 'main'"
        )
        await page.wait_for_selector(".bots-thread-detail")

        for panel in ("main", "right"):
            await page.click(f'.bots-mobile-btn[data-bots-panel="{panel}"]')
            await page.wait_for_function(
                "(p) => document.getElementById('bots-layout').dataset.mobilePanel === p",
                arg=panel,
            )
            widths = await page.evaluate(
                "() => ({doc: document.documentElement.scrollWidth, "
                "win: window.innerWidth, body: document.body.scrollWidth})"
            )
            assert widths["doc"] <= widths["win"] + 1, widths
            assert widths["body"] <= widths["win"] + 1, widths


@pytest.mark.asyncio
async def test_bots_tab_route_priority_and_route_cache_only_fast_or_router(page, tmp_path):
    cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))
    app, service = _build_app(
        tmp_path,
        config=cfg,
        router_llm=ScriptedLLM(model="r"),
        worker_llm=ScriptedLLM(model="w"),
    )
    bot = service.create_bot(name="Aster", persona="assistant", system_prompt="help")
    thread = service.threads.create_thread(bot.id, goal="route thread")
    thread.route = "fast"
    service.threads.save_thread(thread)
    service.threads.append_user(thread.id, "hello")
    service.threads.append_worker_result(
        thread.id, subagent_id="sa1", run_id="r1", status="completed", summary="ok"
    )

    async def messages_handler(route):
        try:
            payload = route.request.post_data_json or {}
        except Exception:
            payload = {}
        message = payload.get("message") or ""
        if message == "FAST":
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {"status": "running", "thread_id": "t-fast", "route": "fast", "run_id": "r1"}
                ),
            )
            return
        if message == "DUP":
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {"status": "duplicate", "thread_id": "t-dup", "route": "dedupe"}
                ),
            )
            return
        await route.continue_()

    await page.route("**/api/supervisor/bots/*/messages", messages_handler)
    with _run_app(app) as base_url:
        await _open_bots(page, base_url)
        await page.wait_for_function(
            "() => window.AsterwyndBots._state.threads.length === 1"
        )
        await page.evaluate(
            "(tid) => { window.AsterwyndBots._state.routeByThread[tid] = 'router'; }",
            thread.id,
        )
        await page.click("#bots-threads-tab")
        await page.wait_for_selector(f'.bots-trow[data-thread-id="{thread.id}"]')
        row_text = await page.inner_text(f'.bots-trow[data-thread-id="{thread.id}"]')
        assert "Fast" in row_text
        assert "Slow" not in row_text

        await page.click("#bots-chat-tab")
        await page.fill("#bots-input", "FAST")
        await page.click("#bots-send-btn")
        await page.wait_for_function(
            "() => window.AsterwyndBots._state.routeByThread['t-fast'] === 'fast'"
        )
        await page.wait_for_function("() => window.AsterwyndBots._state.sending === false")
        await page.fill("#bots-input", "DUP")
        await page.click("#bots-send-btn")
        await page.wait_for_function(
            "() => document.getElementById('bots-chat-view').textContent.includes('已去重')"
        )
        cache = await page.evaluate(
            "() => ({fast: window.AsterwyndBots._state.routeByThread['t-fast'] || null, "
            "dup: window.AsterwyndBots._state.routeByThread['t-dup'] || null})"
        )
        assert cache == {"fast": "fast", "dup": None}


@pytest.mark.asyncio
async def test_bots_tab_run_once_survives_bot_switch_without_wedging(page, tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "input.md").write_text("v1", encoding="utf-8")
    router_llm = ScriptedLLM([], default_response=LLMResponse(content="noted", stop_reason="end_turn"), model="r")
    worker_llm = ScriptedLLM(model="w")
    base_cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True))
    pre = _build_service(tmp_path, config=base_cfg, router_llm=router_llm, worker_llm=worker_llm)
    seed_id = _make_bot(pre, "Seed")
    other_id = _make_bot(pre, "Other")
    triggers = TriggersConfig(
        enabled=True,
        default_bot_id=seed_id,
        sources=(
            TriggerSourceConfig(
                id="docs-watch", type="fs", bot_id=seed_id, paths=("docs",), prompt="变化 {op}: {path}"
            ),
        ),
    )
    cfg = AsterwyndConfig(supervisor=SupervisorConfig(enabled=True), triggers=triggers)
    app, _ = _build_app(tmp_path, config=cfg, router_llm=router_llm, worker_llm=worker_llm)
    with _run_app(app) as base_url:
        started = asyncio.Event()

        async def run_once_handler(route):
            started.set()
            await asyncio.sleep(0.5)
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "ok",
                        "dispatched": 3,
                        "polled": 3,
                        "counts": {"polled": 3, "dispatched": 3, "errors": 0},
                        "results": [],
                    }
                ),
            )

        await page.route("**/api/supervisor/triggers/run-once", run_once_handler)
        await _open_bots(page, base_url)
        await page.wait_for_function(
            "() => { const st = window.AsterwyndBots._state; "
            "return st.activeBotId && st.triggers && st.triggers.enabled && "
            "!document.getElementById('bots-run-once-btn').disabled; }"
        )
        await page.click("#bots-run-once-btn")
        await asyncio.wait_for(started.wait(), timeout=3)
        await page.locator("#bots-list .bot-row", has_text="Other").click()
        await page.wait_for_function(
            "(id) => window.AsterwyndBots._state.activeBotId === id", arg=other_id
        )
        assert await page.evaluate("window.AsterwyndBots._state.runOnceBusy") is True
        await page.wait_for_function(
            "() => document.getElementById('bots-trigger-result').textContent.includes('polled 3')"
        )
        state = await page.evaluate(
            "() => { const st = window.AsterwyndBots._state; return {active: st.activeBotId, "
            "busy: st.runOnceBusy, err: st.triggerResultError, result: st.triggerResult}; }"
        )
        assert state["active"] == other_id
        assert state["busy"] is False
        assert state["err"] is False
        assert "polled 3" in state["result"]
        await page.click('.bots-rtab[data-bots-right="triggers"]')
        await page.wait_for_function(
            "() => !document.getElementById('bots-run-once-btn').disabled && "
            "Array.from(document.querySelectorAll('#bots-rbody button')).every(b => !b.disabled)"
        )
