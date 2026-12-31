"""Pure-function tests for the Bots Tab frontend model (web/static/bots_model.js)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

MODEL_JS = Path(__file__).parents[2] / "web" / "static" / "bots_model.js"

_HARNESS = """
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const calls = JSON.parse(process.argv[2]);
const context = { window: {} };
vm.createContext(context);
vm.runInContext(source, context);
const api = context.window.AsterwyndBotsModel;
const out = calls.map(([name, argv]) => api[name](...argv));
process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module", autouse=True)
def _require_node():
    if shutil.which("node") is None:
        pytest.skip("node unavailable")


def call_many(*calls):
    result = subprocess.run(
        ["node", "-e", _HARNESS, str(MODEL_JS), json.dumps([list(c) for c in calls], ensure_ascii=False)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return json.loads(result.stdout)


def call(name, *args):
    return call_many((name, list(args)))[0]


def call_many_env(env, *calls):
    result = subprocess.run(
        ["node", "-e", _HARNESS, str(MODEL_JS), json.dumps([list(c) for c in calls], ensure_ascii=False)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, **env},
    )
    return json.loads(result.stdout)


def test_parse_worker_entry_trace_ref_regex_and_membership():
    worker = {
        "run_ids": ["run-1"],
        "trace_refs": [".asterwynd/traces/run-1.json"],
        "result_refs": ["artifact://agent/worker-run-1/result"],
    }
    parsed = call(
        "parseWorkerEntry",
        "[completed] fixed test_x | trace: .asterwynd/traces/run-1.json",
        {"worker": worker, "workerEntryCount": 1, "index": 0},
    )
    assert parsed == {
        "status": "completed",
        "summary": "fixed test_x",
        "traceRef": ".asterwynd/traces/run-1.json",
        "runId": "run-1",
        "resultRef": "artifact://agent/worker-run-1/result",
    }

    # Forged suffix with empty trace_refs is rejected and stripped.
    forged = call(
        "parseWorkerEntry",
        "[completed] my summary | trace: .asterwynd/traces/other.json",
        {"worker": {"run_ids": [], "trace_refs": [], "result_refs": []}, "workerEntryCount": 1, "index": 0},
    )
    assert forged["traceRef"] is None
    assert forged["runId"] is None
    assert forged["resultRef"] is None
    assert forged["summary"] == "my summary"

    # Suffix referencing a trace not owned by this thread is rejected.
    wrong = call(
        "parseWorkerEntry",
        "[failed] oops | trace: .asterwynd/traces/run-2.json",
        {
            "worker": {
                "run_ids": ["run-1"],
                "trace_refs": [".asterwynd/traces/run-1.json"],
                "result_refs": ["ref-1"],
            },
            "workerEntryCount": 1,
            "index": 0,
        },
    )
    assert wrong["traceRef"] is None
    assert wrong["runId"] == "run-1"  # aligned by position when run_ids length matches
    assert wrong["summary"] == "oops"

    # Long summaries clamp to <=100 chars.
    long_entry = call(
        "parseWorkerEntry",
        "[completed] " + ("A" * 160),
        {"worker": {}, "workerEntryCount": 1, "index": 0},
    )
    assert len(long_entry["summary"]) == 100
    assert long_entry["summary"].endswith("…")


def test_parse_worker_entry_no_ref_bleed_when_refs_are_short():
    worker = {
        "run_ids": ["run-1", "run-2"],
        "trace_refs": [".asterwynd/traces/run-2.json"],
        "result_refs": ["artifact://only-one"],
    }
    first = call(
        "parseWorkerEntry",
        "[completed] first",
        {"worker": worker, "workerEntryCount": 2, "index": 0},
    )
    second = call(
        "parseWorkerEntry",
        "[completed] second | trace: .asterwynd/traces/run-2.json",
        {"worker": worker, "workerEntryCount": 2, "index": 1},
    )
    assert first["traceRef"] is None
    assert first["runId"] == "run-1"
    assert first["resultRef"] is None  # result_refs shorter than worker entry count -> null, no fallback
    assert second["traceRef"] == ".asterwynd/traces/run-2.json"
    assert second["runId"] == "run-2"
    assert second["resultRef"] is None


def test_build_feed_orders_entries_and_merges_notices():
    threads = [
        {
            "id": "t2", "goal": "second", "route": "router", "status": "idle",
            "updated_at": "2026-12-17T10:02:00+00:00", "running": False,
            "inbox_size": 0, "active_run_id": None,
            "worker": {"subagent_id": "sa2", "run_id": "r2", "run_ids": ["r2"],
                       "trace_refs": [".asterwynd/traces/r2.json"],
                       "result_refs": ["artifact://r2"]},
        },
        {
            "id": "t1", "goal": "first", "route": "fast", "status": "idle",
            "updated_at": "2026-12-17T10:01:00+00:00", "running": False,
            "inbox_size": 0, "active_run_id": None,
            "worker": {"subagent_id": "sa1", "run_id": "r1", "run_ids": ["r1"],
                       "trace_refs": [".asterwynd/traces/r1.json"],
                       "result_refs": ["artifact://r1"]},
        },
    ]
    details = {
        "t1": {
            "thread": threads[1],
            "seq": 3,
            "activity": {"active_run_id": None, "running": False, "inbox_size": 0, "queued": False},
            "entries": [
                {"seq": 1, "speaker": "user", "kind": "user", "text": "修一下 test_x", "ts": "2026-12-17T10:00:00+00:00"},
                {"seq": 2, "speaker": "worker:sa1", "kind": "post", "text": "[completed] fixed test_x | trace: .asterwynd/traces/r1.json", "ts": "2026-12-17T10:00:30+00:00"},
                {"seq": 3, "speaker": None, "kind": "system", "text": "[queue_full] inbox full", "ts": "2026-12-17T10:00:40+00:00"},
            ],
            "truncated": False,
        },
        "t2": {
            "thread": threads[0],
            "seq": 2,
            "activity": {"active_run_id": None, "running": False, "inbox_size": 0, "queued": False},
            "entries": [
                {"seq": 1, "speaker": "trigger", "kind": "post", "text": "[trigger:fs] changed input.md", "ts": "2026-12-17T10:01:00+00:00"},
                {"seq": 2, "speaker": "user", "kind": "user", "text": "second task", "ts": "2026-12-17T10:01:30+00:00"},
            ],
            "truncated": True,
        },
    }
    notices = [
        {"id": "n-pending", "kind": "pending-user", "text": "queued text", "ts": "2026-12-17T10:03:00+00:00"},
        {"id": "n-err", "kind": "queue_full", "level": "error", "text": "queue_full · 队列已满", "ts": "2026-12-17T10:02:30+00:00", "thread_id": "t1"},
        {"id": "n-err-other", "kind": "queue_full", "level": "error", "text": "queue_full · 另一个 thread", "ts": "2026-12-17T10:02:40+00:00", "thread_id": "t2"},
    ]
    rows = call("buildFeed", {"threads": threads, "detailsByThread": details, "notices": notices})
    texts = [row.get("text") or row.get("summary") for row in rows]
    assert rows[0]["type"] == "user"
    assert rows[0]["text"] == "修一下 test_x"
    assert rows[0]["time"].count(":") == 1
    trigger = next(row for row in rows if row.get("threadId") == "t2" and row.get("type") == "event")
    assert trigger["text"] == "trigger · [trigger:fs] changed input.md"

    reply = next(row for row in rows if row.get("threadId") == "t1" and row.get("type") == "reply")
    assert reply["route"] == "fast"
    assert reply["routeLabel"] == "Fast Path"
    assert reply["status"] == "completed"
    assert reply["summary"] == "fixed test_x"
    assert reply["traceRef"] == ".asterwynd/traces/r1.json"
    assert reply["runId"] == "r1"
    assert reply["resultRef"] == "artifact://r1"
    assert reply["goal"] == "first"

    error_event = next(row for row in rows if row.get("text") == "[queue_full] inbox full")
    assert error_event["level"] == "error"

    trunc = next(row for row in rows if row.get("id") == "t2:truncated")
    assert "超过 100 条" in trunc["text"]

    # queue_full notices for a thread that already logged [queue_full] in its
    # RoomLog are deduplicated; notices for other threads remain visible.
    assert not any(row.get("id") == "n-err" for row in rows)
    notice_err = next(row for row in rows if row.get("id") == "n-err-other")
    assert notice_err["level"] == "error"
    pending = next(row for row in rows if row.get("id") == "n-pending")
    assert pending["type"] == "user" and pending["pending"] is True
    assert len(rows) == 8
    assert texts  # keep explicit


def test_build_feed_synthetic_running_row_uses_active_run_id_not_run_ids_length():
    threads = [{
        "id": "t1", "goal": "g", "route": "fast", "status": "idle",
        "updated_at": "2026-12-17T10:05:00+00:00",
        "running": True, "active_run_id": "r-followup", "inbox_size": 0,
        "worker": {
            "subagent_id": "sa1", "run_id": "r-first", "run_ids": ["r-first"],
            "trace_refs": [".asterwynd/traces/r-first.json"],
            "result_refs": ["artifact://first"],
        },
    }]
    details = {
        "t1": {
            "thread": threads[0],
            "entries": [
                {"seq": 1, "speaker": "user", "kind": "user", "text": "first", "ts": "2026-12-17T10:00:00+00:00"},
                {"seq": 2, "speaker": "worker:sa1", "kind": "post",
                 "text": "[completed] first done | trace: .asterwynd/traces/r-first.json",
                 "ts": "2026-12-17T10:01:00+00:00"},
            ],
            "activity": {"active_run_id": "r-followup", "running": True, "inbox_size": 0, "queued": False},
        }
    }
    rows = call("buildFeed", {"threads": threads, "detailsByThread": details})
    synthetic = [r for r in rows if r.get("synthetic")]
    assert len(synthetic) == 1
    assert synthetic[0]["status"] == "running"
    assert synthetic[0]["runId"] == "r-followup"
    assert "Worker 运行中" in synthetic[0]["summary"]

    # When active_run_id was already completed, no extra synthetic row is added.
    threads[0]["active_run_id"] = "r-first"
    details["t1"]["activity"]["active_run_id"] = "r-first"
    details["t1"]["thread"] = threads[0]
    rows2 = call("buildFeed", {"threads": threads, "detailsByThread": details})
    assert not [r for r in rows2 if r.get("synthetic")]

    # inbox queued while not running -> queued synthetic row.
    threads[0]["running"] = False
    threads[0]["active_run_id"] = None
    threads[0]["inbox_size"] = 2
    details["t1"]["activity"] = {"active_run_id": None, "running": False, "inbox_size": 2, "queued": True}
    rows3 = call("buildFeed", {"threads": threads, "detailsByThread": details})
    queued = [r for r in rows3 if r.get("synthetic")]
    assert len(queued) == 1
    assert queued[0]["status"] == "queued"
    assert "已排队 2 条" in queued[0]["summary"]


def test_build_feed_threads_truncated_notice():
    rows = call("buildFeed", {"threads": [], "detailsByThread": {}, "notices": [], "threadsTruncated": True})
    assert len(rows) == 1
    assert rows[0]["id"] == "threads:truncated"
    assert "最近 100 个 Thread" in rows[0]["text"]


def test_classify_send_result_accepted_and_queue_feedback():
    fast = call("classifySendResult", {"status": "running", "thread_id": "t1", "route": "fast", "run_id": "r1"}, 200)
    assert fast["kind"] == "accepted"
    assert fast["accepted"] is True and fast["clearInput"] is True and fast["keepInput"] is False
    assert fast["threadId"] == "t1" and fast["route"] == "fast"
    assert fast["refresh"] is True

    slow = call(
        "classifySendResult",
        {"status": "routed", "route": "router", "thread_id": "t2",
         "dispatched": {"status": "running", "thread_id": "t2", "run_id": "r2"}},
        200,
    )
    assert slow["kind"] == "accepted"
    assert slow["threadId"] == "t2" and slow["route"] == "router"

    queued = call(
        "classifySendResult",
        {"status": "inbox_queued", "thread_id": "t3", "queued": True, "inbox_position": 2, "route": "fast"},
        200,
    )
    assert queued["kind"] == "message_queued"
    assert queued["accepted"] is True and queued["clearInput"] is True
    assert "已排队 · 位置 2" in queued["message"]
    assert queued["inboxPosition"] == 2

    slow_queued = call(
        "classifySendResult",
        {"status": "routed", "route": "router", "thread_id": "t4", "queued": True,
         "dispatched": {"status": "inbox_queued", "thread_id": "t4", "queued": True, "inbox_position": 1}},
        200,
    )
    assert slow_queued["kind"] == "message_queued"
    assert slow_queued["accepted"] is True
    assert "已排队 · 位置 1" in slow_queued["message"]

    queued_plain = call(
        "classifySendResult",
        {"status": "queued", "thread_id": "t5", "route": "fast", "queued": True},
        200,
    )
    assert queued_plain["kind"] == "message_queued"
    assert "已排队" in queued_plain["message"]


def test_classify_send_result_errors_keep_input_and_prioritize_error_over_routed():
    dispatched_error = call(
        "classifySendResult",
        {"status": "routed", "route": "router", "thread_id": "tmissing",
         "dispatched": {"status": "error", "error": "unknown_thread", "thread_id": "tmissing"}},
        200,
    )
    assert dispatched_error["kind"] == "error"
    assert dispatched_error["accepted"] is False
    assert dispatched_error["keepInput"] is True and dispatched_error["clearInput"] is False
    assert dispatched_error["clearTargetThread"] is True
    assert "未知 Thread" in dispatched_error["message"]

    not_owned = call(
        "classifySendResult",
        {"status": "routed", "route": "router", "dispatched": {"status": "error", "error": "thread_not_owned"}},
        200,
    )
    assert not_owned["kind"] == "error"
    assert not_owned["clearTargetThread"] is True
    assert "不属于当前 Bot" in not_owned["message"]

    queue_full = call(
        "classifySendResult",
        {"status": "queue_full", "route": "router", "thread_id": "t1",
         "dispatched": {"status": "queue_full", "reason": "worker inbox is full"}},
        200,
    )
    assert queue_full["kind"] == "queue_full"
    assert queue_full["keepInput"] is True and queue_full["clearInput"] is False
    assert "队列已满" in queue_full["message"]
    assert "worker inbox is full" in queue_full["message"]

    http_qf = call("classifySendResult", {"error": "queue_full"}, 400)
    assert http_qf["kind"] == "queue_full"
    assert http_qf["keepInput"] is True

    disabled = call("classifySendResult", {"error": "supervisor_disabled"}, 403)
    assert disabled["kind"] == "error"
    assert disabled["keepInput"] is True
    assert "Supervisor 未启用" in disabled["message"]

    budget = call(
        "classifySendResult",
        {"status": "budget_exceeded", "route": "router",
         "reason": {"reason": "daily_usd_budget_exceeded", "message": "daily USD budget exceeded for 2026-12-17"}},
        200,
    )
    assert budget["kind"] == "budget_exceeded"
    assert budget["keepInput"] is True
    assert "daily USD budget exceeded" in budget["message"]

    http_budget = call("classifySendResult", {"error": "daily_usd_budget_exceeded", "message": "over"}, 400)
    assert http_budget["kind"] == "budget_exceeded"
    assert http_budget["keepInput"] is True

    fast_unknown = call("classifySendResult", {"status": "unknown_thread", "route": "fast", "thread_id": "tx"}, 200)
    assert fast_unknown["kind"] == "error"
    assert fast_unknown["clearTargetThread"] is True
    assert fast_unknown["keepInput"] is True

    router_error = call("classifySendResult", {"status": "router_error", "reason": "RuntimeError: boom", "actions": []}, 200)
    assert router_error["kind"] == "error"
    assert router_error["keepInput"] is True
    assert "RuntimeError: boom" in router_error["message"]


def test_classify_send_result_router_completed_and_defensive_kinds():
    plain = call(
        "classifySendResult",
        {"status": "router_completed", "route": "router", "router_response": "just chatting", "actions": []},
        200,
    )
    assert plain["kind"] == "router_completed"
    assert plain["accepted"] is False
    assert plain["keepInput"] is True
    assert "just chatting" in plain["message"]

    read_only = call(
        "classifySendResult",
        {"status": "router_completed", "router_response": "looked",
         "actions": [{"action": "ListThreads"}, {"action": "ReadThread"}]},
        200,
    )
    assert read_only["accepted"] is False
    assert read_only["keepInput"] is True
    assert read_only["sideEffects"] == []

    side_effect = call(
        "classifySendResult",
        {"status": "router_completed", "router_response": "updated",
         "actions": [{"action": "UpdateThread", "thread_id": "t1"}, {"action": "ListThreads"}]},
        200,
    )
    assert side_effect["kind"] == "router_completed"
    assert side_effect["accepted"] is True
    assert side_effect["clearInput"] is True and side_effect["keepInput"] is False
    assert side_effect["sideEffects"] == ["UpdateThread"]
    assert "actions=UpdateThread" in side_effect["message"]

    dup = call("classifySendResult", {"status": "duplicate", "thread_id": "t1"}, 200)
    assert dup["kind"] == "duplicate" and dup["keepInput"] is True and "已去重" in dup["message"]
    suppressed = call("classifySendResult", {"status": "suppressed"}, 200)
    assert suppressed["kind"] == "suppressed" and suppressed["keepInput"] is True

    unknown = call("classifySendResult", {"status": "weird"}, 200)
    assert unknown["kind"] == "error"
    assert unknown["keepInput"] is True


def test_bot_status_and_running_helpers():
    working = call("botStatus", {"persona": "assistant", "status": "working", "active_threads": 2, "queued_threads": 0, "thread_count": 5, "memory_count": 3})
    assert working["status"] == "working"
    assert working["dotClass"] == "amber"
    assert "2 active" in working["summary"]
    assert "5 threads" in working["summary"]

    queued = call("botStatus", {"persona": "", "status": "queued", "active_threads": 0, "queued_threads": 1, "thread_count": 1, "memory_count": 0})
    assert queued["status"] == "queued"
    assert queued["dotClass"] == "blue"
    assert queued["summary"].startswith("assistant · 1 queued")

    idle = call("botStatus", {"persona": "researcher", "status": "idle", "active_threads": 0, "queued_threads": 0, "thread_count": 0, "memory_count": 0})
    assert idle["status"] == "idle"
    assert idle["dotClass"] == "green"
    assert idle["summary"] == "researcher · idle"

    assert call("isRunningAny", [{"running": False, "inbox_size": 0}, {"running": True, "inbox_size": 0}]) is True
    assert call("isRunningAny", [{"running": False, "inbox_size": 2}]) is True
    assert call("isRunningAny", [{"running": False, "inbox_size": 0}]) is False


def test_format_helpers_and_trace_step_summary():
    assert call("formatCost", 0.0000352) == "$0.000035"
    assert call("formatCost", 1.23456) == "$1.2346"
    assert call("formatCost", None) == "—"
    assert call("formatDuration", 3.24) == "3.2s"
    assert call("formatDuration", 72) == "1m12s"
    assert call("routeLabel", "fast") == "Fast Path"
    assert call("routeLabel", "router") == "Slow Path Router"
    assert call("routeLabel", "rule") == "Fast Path"
    assert call("routeLabel", "") == ""
    assert call("statusTone", "completed") == "ok"
    assert call("statusTone", "running") == "fast"
    assert call("statusTone", "budget_exceeded") == "warn"
    assert call("statusTone", "failed") == "pink"

    step_calls = [
        ("summarizeTraceStep", [{"type": "run_started", "data": {"mode": "build", "session_id": "s1", "run_id": "r1"}}]),
        ("summarizeTraceStep", [{"type": "user_message", "data": {"content": "修 test_x", "image_count": 0}}]),
        ("summarizeTraceStep", [{"type": "llm_iteration", "data": {"iteration": 2, "input_tokens": 17, "output_tokens": 5, "model": "m1", "finish_reason": "tool_calls"}}]),
        ("summarizeTraceStep", [{"type": "tool_call", "data": {"tool_name": "Read", "arguments": {"path": "test_x.py"}}}]),
        ("summarizeTraceStep", [{"type": "tool_result", "data": {"tool_name": "Read", "status": "ok", "duration_ms": 12.5, "observation": "contents"}}]),
        ("summarizeTraceStep", [{"type": "inbox_injection", "data": {"items": [{"source": "inbox", "content": "also check lint"}]}}]),
        ("summarizeTraceStep", [{"type": "completion", "data": {"status": "completed", "duration_seconds": 3.2, "content": "done"}}]),
        ("summarizeTraceStep", [{"type": "mystery_step", "data": {"hello": "world"}}]),
        ("summarizeTraceStep", [{"type": "empty_step", "data": {}}]),
        ("summarizeTraceStep", [{"type": "memory_compaction", "data": {"before_messages": 10, "after_messages": 4, "before_tokens": 900, "after_tokens": 300}}]),
        ("summarizeTraceStep", [{"type": "tool_result_spill", "data": {"spilled_messages": 2, "bounded_ledger": 3, "released_bytes": 4096}}]),
        ("summarizeTraceStep", [{"type": "llm_error", "data": {"error_type": "http_500", "message": "provider exploded"}}]),
    ]
    out = call_many(*step_calls)
    assert "mode=build" in out[0] and "session=s1" in out[0] and "run=r1" in out[0]
    assert out[1] == "修 test_x"
    assert "iteration 2" in out[2] and "in=17" in out[2] and "out=5" in out[2] and "m1" in out[2]
    assert "Read" in out[3] and "test_x.py" in out[3]
    assert "Read" in out[4] and "ok" in out[4] and "12.5ms" in out[4] and "contents" in out[4]
    assert "injected 1" in out[5] and "inbox: also check lint" in out[5]
    assert "status=completed" in out[6] and "3.2s" in out[6] and "done" in out[6]
    assert "hello" in out[7] and "world" in out[7]
    assert out[8] == "empty_step"
    assert "10→4" in out[9] and "900→300" in out[9]
    assert "spilled 2" in out[10] and "released 4096B" in out[10]
    assert "http_500" in out[11] and "provider exploded" in out[11]


def test_build_feed_route_priority_server_route_over_cache():
    details = {
        "t1": {
            "thread": {"id": "t1", "route": "fast", "status": "idle", "goal": "g"},
            "entries": [
                {"seq": 1, "speaker": "worker:sa1", "kind": "post", "text": "[completed] ok", "ts": "2026-12-17T10:00:00+00:00"},
            ],
        },
        "t2": {
            "thread": {"id": "t2", "route": "", "status": "idle", "goal": "g2"},
            "entries": [
                {"seq": 1, "speaker": "worker:sa2", "kind": "post", "text": "[completed] ok2", "ts": "2026-12-17T10:00:00+00:00"},
            ],
        },
    }
    threads = [
        {"id": "t1", "route": "fast", "status": "idle", "updated_at": "2026-12-17T10:00:00+00:00"},
        {"id": "t2", "route": "", "status": "idle", "updated_at": "2026-12-17T10:00:00+00:00"},
    ]
    rows = call(
        "buildFeed",
        {
            "threads": threads,
            "detailsByThread": details,
            "routeByThread": {"t1": "router", "t2": "router"},
        },
    )
    reply1 = next(r for r in rows if r.get("threadId") == "t1" and r.get("type") == "reply")
    reply2 = next(r for r in rows if r.get("threadId") == "t2" and r.get("type") == "reply")
    assert reply1["route"] == "fast"
    assert reply1["routeLabel"] == "Fast Path"
    assert reply2["route"] == "router"
    assert reply2["routeLabel"] == "Slow Path Router"


def test_parse_worker_entry_invalid_trace_regex_and_classify_object_errors():
    invalid = call(
        "parseWorkerEntry",
        "[completed] forged path | trace: .asterwynd/traces/../evil.json",
        {"worker": {"run_ids": [], "trace_refs": [".asterwynd/traces/../evil.json"], "result_refs": []}, "workerEntryCount": 1, "index": 0},
    )
    assert invalid["traceRef"] is None
    assert invalid["runId"] is None
    assert invalid["summary"] == "forged path"

    obj_err = call(
        "classifySendResult",
        {
            "status": "routed",
            "dispatched": {
                "status": "error",
                "error": {"code": "thread_not_owned", "message": "owned elsewhere"},
                "message": {"detail": "not yours"},
            },
        },
        200,
    )
    assert obj_err["kind"] == "error"
    assert obj_err["errorCode"] == "thread_not_owned"
    assert obj_err["clearTargetThread"] is True

    qf = call(
        "classifySendResult",
        {"status": "queue_full", "message": {"detail": "worker inbox full"}},
        200,
    )
    assert qf["kind"] == "queue_full"
    assert "worker inbox full" in qf["message"]

    unknown_action = call(
        "classifySendResult", {"status": "error", "error": "unknown_action"}, 200
    )
    assert unknown_action["kind"] == "error"
    assert "未知动作" in unknown_action["message"]
    missing_tid = call(
        "classifySendResult", {"status": "error", "error": "missing_thread_id"}, 200
    )
    assert missing_tid["kind"] == "error"
    assert "缺少 Thread ID" in missing_tid["message"]


def test_format_helpers_utc_and_minute_rollover():
    out = call_many_env(
        {"TZ": "Asia/Shanghai"},
        ("formatTimeSeconds", ["2026-12-17T01:02:03+00:00", True]),
        ("formatTimeSeconds", ["2026-12-17T01:02:03+00:00", False]),
        ("formatDuration", [119.7]),
        ("formatDuration", [59.9]),
    )
    assert out[0] == "01:02:03"
    assert out[1] == "09:02:03"
    assert out[2] == "2m0s"
    assert out[3] == "59.9s"
