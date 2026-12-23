# tests/web_tests/test_deliberation_browser.py
"""Real-browser smoke for the Deliberation tab (Matters, progress, revoke)."""
from __future__ import annotations

import json
import socket
import threading

import pytest

pytest.importorskip("playwright", reason="playwright not installed")

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles


HTML = """<!doctype html>
<html><body>
<div id="status"></div>
<div id="deliberation-view">
  <button id="delib-refresh-btn"></button>
  <select id="delib-workspace-select"></select>
  <select id="delib-status-filter"><option value=""></option></select>
  <div id="delib-list"></div>
  <div id="delib-detail-header"></div>
  <div id="delib-detail-body" hidden>
    <div id="delib-header-badges"></div>
    <div id="delib-denominators"></div>
    <div id="delib-participants"></div>
    <div class="delib-actions" hidden>
      <button id="delib-cancel-btn"></button>
      <button id="delib-export-md-btn"></button>
      <button id="delib-download-json-btn"></button>
    </div>
    <div class="delib-subtabs">
      <button class="delib-subtab active" data-delib-subtab="report">报告</button>
      <button class="delib-subtab" data-delib-subtab="opinions">观点对比</button>
      <button class="delib-subtab" data-delib-subtab="conflicts">冲突</button>
      <button class="delib-subtab" data-delib-subtab="evidence">证据</button>
      <button class="delib-subtab" data-delib-subtab="trace">Trace</button>
      <button class="delib-subtab" data-delib-subtab="cost">成本</button>
    </div>
    <div id="delib-report-controls"></div>
    <div id="delib-content"></div>
  </div>
</div>
<script src="/static/deliberation.js"></script>
<script>
window.addEventListener("load", () => {
  if (window.AsterwyndDeliberation) window.AsterwyndDeliberation.render();
});
</script>
</body></html>
"""


@pytest.fixture
def static_server():
    import uvicorn

    from pathlib import Path

    web_static = Path(__file__).resolve().parents[2] / "web" / "static"
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=str(web_static)), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return HTMLResponse(HTML)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        import time
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
async def browser_page():
    from playwright.async_api import Error as PlaywrightError, async_playwright

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True)
        except PlaywrightError as exc:
            pytest.skip(f"playwright chromium unavailable: {exc}")
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        yield page
        await browser.close()
        if errors:
            pytest.fail(f"Browser JS errors: {errors}")


@pytest.mark.asyncio
async def test_deliberation_tab_matters_progress_and_group_revoke_in_browser(
    browser_page, static_server
):
    page = browser_page
    state = {"revoked": False}

    async def route_api(route):
        url = route.request.url
        method = route.request.method
        if "/api/workspaces" in url:
            return await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"workspaces": [{"path": "/tmp/ws"}]}),
            )
        if method == "POST" and "/groups/G1/revoke" in url:
            state["revoked"] = True
            return await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True, "group_id": "G1", "revoked": True}),
            )
        if "/workflow" in url:
            return await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "nodes": [
                            {"id": "p1", "kind": "subagent", "status": "completed"},
                            {"id": "out", "kind": "aggregate", "status": "completed"},
                        ],
                        "edges": [
                            {"source": "p1", "target": "out", "channel": "summary", "required": True}
                        ],
                    }
                ),
            )
        if "/report" in url:
            if "view=report" in url:
                groups = [] if state["revoked"] else [
                    {
                        "id": "G1",
                        "origin": "host",
                        "relation": "related",
                        "validation": "valid",
                        "revocable": True,
                        "members": ["c1", "c2"],
                        "rationale": ["shared mechanism"],
                    }
                ]
                return await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "profile": {"id": "code_review", "version": "1.0.0"},
                            "completeness": "complete",
                            "workflow_status": "completed",
                            "evidence_scope": "snapshot_only",
                            "denominators": {
                                "expected_participants": 2,
                                "valid_originals": 2,
                                "checks_covered": "0/0",
                            },
                            "matters": [
                                {
                                    "id": "M1",
                                    "kind": "criterion",
                                    "statement": "parser safety",
                                    "ref": "C1",
                                    "positions": [{"claim_ids": ["c1"], "option_ids": []}],
                                }
                            ],
                            "groups": groups,
                            "options": [],
                            "recommendation": {"verdict": "pending_verification", "text": "human decides"},
                            "unmentioned_by_analyst": [],
                            "unassigned": [],
                        },
                    ),
                )
            return await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "items": [
                            {
                                "id": "D1",
                                "kind": "assertion",
                                "disposition": "pending_verification",
                                "verification": "unsubstantiated",
                                "display_status": "unsubstantiated",
                                "proposition": "parser statement",
                                "claim_ids": ["c1"],
                                "assertion_ids": ["a1"],
                                "evidence_ids": [],
                                "assertion_view": {
                                    "assertion_id": "a1",
                                    "predicate": "symbol_exists",
                                    "expected": "not_holds",
                                    "scope": "app.py",
                                    "params": {},
                                    "validation": "valid",
                                    "verification": "unsubstantiated",
                                    "evidence": [],
                                },
                            }
                        ]
                    }
                ),
            )
        if "/api/deliberations/wf1" in url and method == "GET":
            return await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "deliberation_id": "wf1",
                        "workflow_id": "wf1",
                        "subject": "PR #1 smoke",
                        "status": "complete",
                        "completeness": "complete",
                        "workflow_status": "completed",
                        "published": True,
                        "terminal": True,
                        "profile": {"id": "code_review", "version": "1.0.0"},
                        "denominators": {
                            "expected_participants": 2,
                            "valid_originals": 2,
                            "checks_covered": "0/0",
                        },
                        "accounting_status": {
                            "aggregation_llm_calls": 0,
                            "phase_workflow_aggregation_count": 0,
                            "workflow_id_null_count": 0,
                        },
                        "participants": [
                            {"participant_id": "p1", "role": "correctness", "model_key": "M_A"}
                        ],
                    }
                ),
            )
        if "/api/deliberations" in url and method == "GET":
            return await route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "deliberations": [
                            {
                                "deliberation_id": "wf1",
                                "subject": "PR #1 smoke",
                                "status": "complete",
                                "workflow_status": "completed",
                                "profile": {"id": "code_review", "version": "1.0.0"},
                                "participants_count": 2,
                            }
                        ]
                    }
                ),
            )
        return await route.fulfill(
            status=200, content_type="application/json", body=json.dumps({})
        )

    await page.route("**/api/**", route_api)
    await page.goto(static_server, wait_until="load")
    await page.wait_for_selector(".delib-list-item")
    await page.click(".delib-list-item")
    await page.wait_for_selector(".delib-matter-card")
    content = await page.inner_text("#delib-content")
    assert "Matters" in content
    assert "M1" in content
    assert "进度 / 阶段状态" in content
    # Switch to opinions and revoke the display group.
    await page.click('button[data-delib-subtab="opinions"]')
    await page.wait_for_selector("text=group G1")
    await page.click("text=撤销展示分组（仅展示层）")
    await page.wait_for_function(
        "() => document.querySelector('#delib-content').innerText.includes('无可撤销展示分组')"
    )
    assert state["revoked"] is True
