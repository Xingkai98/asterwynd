"""End-to-end WebSocket tests for Super-agent S0 seams (queue + trace).

Uses a real uvicorn server in a background thread and real websockets clients,
matching tests/web_tests/test_reconnect_pending_interaction.py (the same
rationale: TestClient cancels the app task on context exit, hiding run
continuation semantics).
"""

import asyncio
import json
import socket
import threading
import time
import urllib.request
from contextlib import contextmanager

import pytest
from websockets.asyncio.client import connect

from agent.config import AsterwyndConfig, SkillsConfig, WebConfig
from agent.llm import LLMResponse, ToolCallDelta
from agent.session import CURRENT_SCHEMA_VERSION, SessionSnapshot, SessionStore
from agent.run_config import AgentMode
from agent.message import Message
from tests.support.llm_harness import ScriptedLLM
from web.server import create_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Server:
    def __init__(self, app, port: int):
        self.app = app
        self.port = port

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"


@contextmanager
def _run_server(app):
    import uvicorn

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="off",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/debug-status", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        pytest.fail("web server failed to start")
    try:
        yield _Server(app, port)
    finally:
        server.should_exit = True
        thread.join(timeout=5)


async def _recv(ws, timeout: float = 10.0) -> dict:
    return json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))


async def _recv_types(ws, count: int, timeout: float = 10.0) -> list[dict]:
    return [await _recv(ws, timeout=timeout) for _ in range(count)]


async def _collect_until(ws, predicate, limit: int = 400, timeout: float = 15.0) -> list[dict]:
    events: list[dict] = []
    for _ in range(limit):
        event = await _recv(ws, timeout=timeout)
        events.append(event)
        if predicate(events):
            return events
    raise AssertionError(f"predicate not satisfied: {[e.get('type') for e in events]}")


async def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


class _FirstCallGatedLLM(ScriptedLLM):
    def __init__(self, responses):
        super().__init__(responses)
        self.started = threading.Event()
        self.release = threading.Event()
        self._first = True

    async def chat(self, messages, tools=None, model="gpt-4"):
        if self._first:
            self._first = False
            self.started.set()
            await asyncio.get_running_loop().run_in_executor(None, self.release.wait)
        return await super().chat(messages, tools, model)


def _users(llm) -> list[str]:
    return [
        [m.content for m in call.messages if m.role == "user"][-1]
        for call in llm.calls
    ]


def _trace_payloads(tmp_path):
    traces = tmp_path / ".asterwynd" / "traces"
    out = []
    if traces.exists():
        for path in sorted(traces.glob("*.json")):
            out.append(json.loads(path.read_text(encoding="utf-8")))
    return out


@pytest.mark.asyncio
async def test_same_websocket_three_messages_queued_in_order(tmp_path):
    llm = _FirstCallGatedLLM([
        LLMResponse(content="one"),
        LLMResponse(content="two"),
        LLMResponse(content="three"),
    ])
    app = create_app(llm, workspace_root=tmp_path)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws:
            created = await _recv(ws)
            sid = created["session_id"]
            await ws.send(json.dumps({"type": "chat", "content": "one"}))
            assert await _wait_for(llm.started.is_set)
            await ws.send(json.dumps({"type": "chat", "content": "two"}))
            await ws.send(json.dumps({"type": "chat", "content": "three"}))
            head = await _collect_until(
                ws,
                lambda evs: sum(1 for e in evs if e["type"] == "message_queued") >= 2,
            )
            queued = [e for e in head if e["type"] == "message_queued"]
            assert [e["data"]["position"] for e in queued] == [1, 2]
            llm.release.set()
            rest = await _collect_until(
                ws,
                lambda evs: sum(1 for e in evs if e["type"] == "done") >= 3,
                timeout=15,
            )
        assert not [e for e in rest if e["type"] == "error"]

    assert llm.call_count == 3
    assert _users(llm) == ["one", "two", "three"]
    session = app.state.session_manager.get_session(sid)
    assert [m.content for m in session.messages if m.role == "user"] == [
        "one", "two", "three",
    ]
    payloads = _trace_payloads(tmp_path)
    assert len(payloads) == 3
    by_user = {}
    for data in payloads:
        assert data["steps"][0]["type"] == "run_started"
        assert data["steps"][1]["type"] == "user_message"
        assert data["steps"][-1]["type"] == "completion"
        by_user[data["steps"][1]["data"]["content"]] = data["steps"][-1]["data"]["status"]
    assert by_user == {"one": "completed", "two": "completed", "three": "completed"}


@pytest.mark.asyncio
async def test_second_connection_queues_instead_of_rejecting(tmp_path):
    llm = _FirstCallGatedLLM([LLMResponse(content="first"), LLMResponse(content="second")])
    app = create_app(llm, workspace_root=tmp_path)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws1:
            sid = (await _recv(ws1))["session_id"]
            await ws1.send(json.dumps({"type": "chat", "content": "first"}))
            assert await _wait_for(llm.started.is_set)
            async with connect(f"{server.ws_url}/ws/{sid}") as ws2:
                head = await _recv_types(ws2, 2)
                assert [e["type"] for e in head] == ["session_resumed", "session_history"]
                await ws2.send(json.dumps({"type": "chat", "content": "second"}))
                ack = await _collect_until(ws2, lambda evs: any(e["type"] == "message_queued" for e in evs))
                ack_event = next(e for e in ack if e["type"] == "message_queued")
                assert ack_event["data"]["position"] == 1
                assert not [e for e in ack if e["type"] == "error"]
                llm.release.set()
                ws2_events = await _collect_until(
                    ws2,
                    lambda evs: sum(1 for e in evs if e["type"] == "done") >= 2,
                    timeout=15,
                )
                assert not [e for e in ws2_events if e["type"] == "error"]
            await ws1.close()

    assert llm.call_count == 2
    assert _users(llm) == ["first", "second"]


@pytest.mark.asyncio
async def test_queue_full_only_reaches_submitter(tmp_path):
    config = AsterwyndConfig(web=WebConfig(followup_queue_max_size=1))
    llm = _FirstCallGatedLLM([LLMResponse(content="first"), LLMResponse(content="second")])
    app = create_app(llm, workspace_root=tmp_path, config=config)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws1:
            sid = (await _recv(ws1))["session_id"]
            await ws1.send(json.dumps({"type": "chat", "content": "first"}))
            assert await _wait_for(llm.started.is_set)
            async with connect(f"{server.ws_url}/ws/{sid}") as ws2:
                await _recv_types(ws2, 2)
                await ws2.send(json.dumps({"type": "chat", "content": "second"}))
                await _collect_until(ws2, lambda evs: any(e["type"] == "message_queued" for e in evs))
                await ws2.send(json.dumps({"type": "chat", "content": "third"}))
                ws2_events = await _collect_until(
                    ws2, lambda evs: any(e["type"] == "error" for e in evs)
                )
                err = next(e for e in ws2_events if e["type"] == "error")
                assert err["data"]["code"] == "queue_full"

                # ws1 must not see queue_full; ping still works during run.
                await ws1.send(json.dumps({"type": "ping"}))
                ws1_events = await _collect_until(
                    ws1, lambda evs: any(e["type"] == "pong" for e in evs)
                )
                assert not [
                    e for e in ws1_events
                    if e["type"] == "error" and e.get("data", {}).get("code") == "queue_full"
                ]
                llm.release.set()
                await _collect_until(
                    ws1, lambda evs: sum(1 for e in evs if e["type"] == "done") >= 2,
                    timeout=15,
                )
            await ws1.close()

    assert llm.call_count == 2
    assert _users(llm) == ["first", "second"]
    session = app.state.session_manager.get_session(sid)
    assert "third" not in [m.content for m in session.messages if m.role == "user"]


@pytest.mark.asyncio
async def test_disabled_queue_rejects_second_connection(tmp_path):
    config = AsterwyndConfig(web=WebConfig(followup_queue_enabled=False))
    llm = _FirstCallGatedLLM([LLMResponse(content="first")])
    app = create_app(llm, workspace_root=tmp_path, config=config)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws1:
            sid = (await _recv(ws1))["session_id"]
            await ws1.send(json.dumps({"type": "chat", "content": "first"}))
            assert await _wait_for(llm.started.is_set)
            async with connect(f"{server.ws_url}/ws/{sid}") as ws2:
                await _recv_types(ws2, 2)
                await ws2.send(json.dumps({"type": "chat", "content": "second"}))
                events = await _collect_until(ws2, lambda evs: any(e["type"] == "error" for e in evs))
                err = next(e for e in events if e["type"] == "error")
                assert err["data"]["code"] == "run_in_progress"
                assert not [e for e in events if e["type"] == "message_queued"]
                llm.release.set()
                await _collect_until(ws1, lambda evs: any(e["type"] == "done" for e in evs))
            await ws1.close()
    assert llm.call_count == 1


def _make_skill_root(tmp_path):
    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "code-review"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: code-review\n"
        "description: 审查代码变更\n"
        "argument_hint: <request>\n"
        "user_invocable: true\n"
        "---\n"
        "Review instructions\n",
        encoding="utf-8",
    )
    return skills_root


@pytest.mark.asyncio
async def test_slash_skill_rejected_does_not_leak_activation_to_queued_followup(tmp_path):
    skills_root = _make_skill_root(tmp_path)
    config = AsterwyndConfig(skills=SkillsConfig(roots=(skills_root,)))
    llm = _FirstCallGatedLLM([
        LLMResponse(content="first"),
        LLMResponse(content="follow-up"),
    ])
    app = create_app(llm, workspace_root=tmp_path, config=config)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws1:
            sid = (await _recv(ws1))["session_id"]
            await ws1.send(json.dumps({"type": "chat", "content": "first"}))
            assert await _wait_for(llm.started.is_set)
            async with connect(f"{server.ws_url}/ws/{sid}") as ws2:
                await _recv_types(ws2, 2)
                await ws2.send(json.dumps({"type": "chat", "content": "follow-up"}))
                await _collect_until(ws2, lambda evs: any(e["type"] == "message_queued" for e in evs))

                await ws2.send(json.dumps({
                    "type": "chat",
                    "content": "/code-review 帮我审一下这个 change",
                }))
                reject_events = await _collect_until(
                    ws2, lambda evs: any(e["type"] == "error" for e in evs)
                )
                assert any(e["type"] == "command_result" for e in reject_events)
                err = next(e for e in reject_events if e["type"] == "error")
                assert err["data"]["code"] == "run_in_progress"

                llm.release.set()
                await _collect_until(
                    ws2,
                    lambda evs: sum(1 for e in evs if e["type"] == "done") >= 2,
                    timeout=15,
                )
            await ws1.close()

    session = app.state.session_manager.get_session(sid)
    assert "code-review" not in session.agent.skill_runtime.active_skill_names
    assert _users(llm) == ["first", "follow-up"]


@pytest.mark.asyncio
async def test_slash_command_run_suspends_chat_queue(tmp_path):
    skills_root = _make_skill_root(tmp_path)
    config = AsterwyndConfig(skills=SkillsConfig(roots=(skills_root,)))
    llm = _FirstCallGatedLLM([LLMResponse(content="slash done")])
    app = create_app(llm, workspace_root=tmp_path, config=config)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws1:
            sid = (await _recv(ws1))["session_id"]
            await ws1.send(json.dumps({
                "type": "chat",
                "content": "/code-review 帮我审一下这个 change",
            }))
            pre = await _collect_until(ws1, lambda evs: any(e["type"] == "run_started" for e in evs))
            assert any(e["type"] == "command_result" for e in pre)
            assert await _wait_for(llm.started.is_set)

            await ws1.send(json.dumps({"type": "chat", "content": "follow same"}))
            same_events = await _collect_until(
                ws1, lambda evs: any(e["type"] == "error" for e in evs)
            )
            same_err = next(e for e in same_events if e["type"] == "error")
            assert same_err["data"]["code"] == "run_in_progress"
            assert not [e for e in same_events if e["type"] == "message_queued"]

            async with connect(f"{server.ws_url}/ws/{sid}") as ws2:
                await _recv_types(ws2, 2)
                await ws2.send(json.dumps({"type": "chat", "content": "follow other"}))
                other_events = await _collect_until(
                    ws2, lambda evs: any(e["type"] == "error" for e in evs)
                )
                other_err = next(e for e in other_events if e["type"] == "error")
                assert other_err["data"]["code"] == "run_in_progress"
                assert not [e for e in other_events if e["type"] == "message_queued"]

            llm.release.set()
            await _collect_until(ws1, lambda evs: any(e["type"] == "done" for e in evs))
            await ws1.close()

    session = app.state.session_manager.get_session(sid)
    assert session.followup_queue_enabled is True
    assert len(session.followup_queue) == 0
    assert [m.content for m in session.messages if m.role == "user"] == [
        "帮我审一下这个 change",
    ]
    assert llm.call_count == 1


@pytest.mark.asyncio
async def test_reset_during_run_clears_pending_queue(tmp_path):
    llm = _FirstCallGatedLLM([LLMResponse(content="first")])
    app = create_app(llm, workspace_root=tmp_path)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws:
            created = await _recv(ws)
            sid = created["session_id"]
            await ws.send(json.dumps({"type": "chat", "content": "first"}))
            assert await _wait_for(llm.started.is_set)
            await ws.send(json.dumps({"type": "chat", "content": "queued-1"}))
            await ws.send(json.dumps({"type": "chat", "content": "queued-2"}))
            await _collect_until(
                ws, lambda evs: sum(1 for e in evs if e["type"] == "message_queued") >= 2
            )
            await ws.send(json.dumps({"type": "reset"}))
            session = app.state.session_manager.get_session(sid)
            assert await _wait_for(lambda: len(session.followup_queue) == 0)
            llm.release.set()
            await _collect_until(ws, lambda evs: any(e["type"] == "done" for e in evs))
    assert llm.call_count == 1
    assert [m.content for m in session.messages if m.role == "user"] == ["first"]


@pytest.mark.asyncio
async def test_web_trace_error_and_write_failure(tmp_path, monkeypatch):
    # Normal trace already asserted in test_same_websocket_three_messages...;
    # here check error completion and write-failure isolation over the WS path.
    llm = ScriptedLLM([RuntimeError("boom")])
    app = create_app(llm, workspace_root=tmp_path)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws:
            await _recv(ws)
            await ws.send(json.dumps({"type": "chat", "content": "fail"}))
            events = await _collect_until(ws, lambda evs: any(e["type"] == "done" for e in evs))
    assert any(e["type"] == "error" for e in events)
    payloads = _trace_payloads(tmp_path)
    assert len(payloads) == 1
    assert payloads[0]["steps"][-1]["type"] == "completion"
    assert payloads[0]["steps"][-1]["data"]["status"] == "error"

    # Trace write failure must not turn a successful run into an error.
    tmp2 = tmp_path / "write-failure"
    tmp2.mkdir()
    import web.session_trace as st

    def boom(target, text):
        raise OSError("disk full")

    monkeypatch.setattr(st, "_atomic_write_text", boom)
    llm2 = ScriptedLLM([LLMResponse(content="ok")])
    app2 = create_app(llm2, workspace_root=tmp2)
    with _run_server(app2) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws:
            await _recv(ws)
            await ws.send(json.dumps({"type": "chat", "content": "hi"}))
            events2 = await _collect_until(ws, lambda evs: any(e["type"] == "done" for e in evs))
    assert not [e for e in events2 if e["type"] == "error"]
    done = next(e for e in events2 if e["type"] == "done")
    assert done["data"]["content"] == "ok"
    assert not (tmp2 / ".asterwynd" / "traces").exists() or not list(
        (tmp2 / ".asterwynd" / "traces").iterdir()
    )


@pytest.mark.asyncio
async def test_resume_first_run_trace_has_header(tmp_path):
    store = SessionStore(str(tmp_path / ".asterwynd" / "sessions"))
    snapshot = SessionSnapshot(
        schema_version=CURRENT_SCHEMA_VERSION,
        session_id="deadbeef0000",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        messages=[Message(role="user", content="old")],
        mode=AgentMode.BUILD,
        todos=[],
        active_skills=[],
        run_id="run-old",
        iteration=0,
        user_system_prompt="",
        runtime_fingerprint={},
    )
    store.save(snapshot)
    llm = ScriptedLLM([LLMResponse(content="resumed")])
    app = create_app(llm, workspace_root=tmp_path)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/deadbeef0000") as ws:
            head = await _recv_types(ws, 2)
            assert [e["type"] for e in head] == ["session_resumed", "session_history"]
            await ws.send(json.dumps({"type": "chat", "content": "继续"}))
            events = await _collect_until(ws, lambda evs: any(e["type"] == "done" for e in evs))
    assert "run_started" not in [e["type"] for e in events]
    payloads = _trace_payloads(tmp_path)
    assert len(payloads) == 1
    types = [s["type"] for s in payloads[0]["steps"]]
    assert types[0] == "run_started"
    assert types[1] == "user_message"
    assert types.count("run_started") == 1
    assert types.count("user_message") == 1
    assert types[-1] == "completion"


@pytest.mark.asyncio
async def test_slash_frame_during_active_run_is_ignored_not_queued(tmp_path):
    llm = _FirstCallGatedLLM([LLMResponse(content="first")])
    app = create_app(llm, workspace_root=tmp_path)
    with _run_server(app) as server:
        async with connect(f"{server.ws_url}/ws/new") as ws:
            created = await _recv(ws)
            sid = created["session_id"]
            await ws.send(json.dumps({"type": "chat", "content": "first"}))
            assert await _wait_for(llm.started.is_set)
            await ws.send(json.dumps({"type": "chat", "content": "/clear"}))
            await ws.send(json.dumps({"type": "ping"}))
            events = await _collect_until(
                ws, lambda evs: any(e["type"] == "pong" for e in evs)
            )
            assert not [e for e in events if e["type"] == "command_result"]
            assert not [e for e in events if e["type"] == "message_queued"]
            assert not [e for e in events if e["type"] == "error"]
            llm.release.set()
            await _collect_until(ws, lambda evs: any(e["type"] == "done" for e in evs))
    assert llm.call_count == 1
    session = app.state.session_manager.get_session(sid)
    assert len(session.followup_queue) == 0
    assert [m.content for m in session.messages if m.role == "user"] == ["first"]
