"""Browser regression: queue_full is a non-terminal error in the Chat UI.

Verifies that a ``queue_full`` error event emitted while a run is active shows
the readable Chinese message without clearing the streaming assistant message
cursor, settling unpaired tool rows, or re-enabling the send button.
"""

import socket
import threading
import time
import urllib.request

import pytest

pytest.importorskip("playwright", reason="playwright not installed")

from agent.llm import LLMResponse
from tests.support.llm_harness import ScriptedLLM
from web.server import create_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def s0_browser_server(tmp_path_factory):
    import uvicorn

    workspace = tmp_path_factory.mktemp("s0-browser-workspace")
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(
        ScriptedLLM([LLMResponse(content="Fake browser response", stop_reason="end_turn")]),
        workspace_root=workspace,
    )
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="off",
    ))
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
        pytest.fail("web server failed to start")
    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5)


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
            pytest.fail(f"Browser JS errors: {errors}")
        await context.close()
        await browser.close()


INPUT_SELECTOR = ".tab-pane.active .user-input"
SEND_SELECTOR = ".tab-pane.active .send-btn"


async def _open_chat(page, base_url):
    await page.goto(base_url)
    await page.wait_for_function(
        "window.AsterwyndChatTest && window.AsterwyndChatTest.initDone === true"
    )
    await page.wait_for_selector("#hub-view.active")
    await page.click("#hub-new-btn")
    await page.wait_for_selector(INPUT_SELECTOR)
    await page.wait_for_function(
        "document.querySelector('#status').textContent === 'connected'"
    )


@pytest.mark.asyncio
async def test_queue_full_error_is_non_terminal_for_ui(page, s0_browser_server):
    await _open_chat(page, s0_browser_server)

    # 1) Streaming assistant continuity across queue_full.
    await page.evaluate(
        "window.AsterwyndChatTest.dispatch({type:'assistant_delta',"
        "data:{delta:'部分输出', content:'部分输出'}})"
    )
    await page.wait_for_selector(".message.assistant")
    await page.evaluate(
        "window.AsterwyndChatTest.dispatch({type:'error', data:{"
        "message:'follow-up message queue is full', code:'queue_full'}})"
    )
    await page.wait_for_function(
        "Array.from(document.querySelectorAll('.message.error'))"
        ".some(el => el.textContent.includes('待处理消息队列已满'))"
    )
    assistant_count = await page.locator(".message.assistant").count()
    await page.evaluate(
        "window.AsterwyndChatTest.dispatch({type:'assistant_delta',"
        "data:{delta:'继续', content:'部分输出继续'}})"
    )
    assert await page.locator(".message.assistant").count() == assistant_count
    assert "继续" in await page.locator(".message.assistant").last.inner_text()

    # 2) Unpaired tool row + send-button state survive a second queue_full.
    await page.evaluate(
        "window.AsterwyndChatTest.dispatch({type:'tool_call',"
        "data:{name:'Bash', arguments:{cmd:'sleep 1'}}})"
    )
    assert await page.evaluate("window.AsterwyndChatTest.pendingToolRowCount()") == 1
    await page.evaluate("""() => {
        document.querySelector('.tab-pane.active .send-btn').disabled = true;
        document.querySelector('#status').textContent = 'thinking...';
    }""")
    await page.evaluate(
        "window.AsterwyndChatTest.dispatch({type:'error', data:{"
        "message:'follow-up message queue is full', code:'queue_full'}})"
    )
    assert await page.evaluate("window.AsterwyndChatTest.pendingToolRowCount()") == 1
    assert await page.locator(SEND_SELECTOR).is_disabled()
    assert await page.locator("#status").inner_text() == "thinking..."

    # 3) Busy-run rejection (run_in_progress) is non-terminal too.
    await page.evaluate(
        "window.AsterwyndChatTest.dispatch({type:'error', data:{"
        "message:'another run is already in progress', code:'run_in_progress'}})"
    )
    assert await page.evaluate("window.AsterwyndChatTest.pendingToolRowCount()") == 1
    assert await page.locator(SEND_SELECTOR).is_disabled()
    assert await page.locator("#status").inner_text() == "thinking..."
