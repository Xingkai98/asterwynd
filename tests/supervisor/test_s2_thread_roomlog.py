"""S2 Thread metadata + RoomLog reuse (seq, cursor, bounded injection, queued)."""
from __future__ import annotations

import json

import pytest

from agent.supervisor.threads import ThreadManager, bounded_worker_summary
from agent.team.roomlog import ROOM_DELTA_MAX, ROOM_FIRST_LOOK, ROOM_EARLIER_MAX


def test_thread_metadata_persists_across_reopen(tmp_path):
    manager = ThreadManager(tmp_path)
    thread = manager.create_thread(
        "b-1",
        goal="fix test_x",
        gate="open",
        dedupe_key="user:evt-1",
        subscriber_mode="digest",
    )
    manager.update_thread(
        thread.id,
        gate="blocked",
        subscriber_mode="live",
        goal="fix test_x and test_y",
    )
    reopened = ThreadManager(tmp_path).get_thread(thread.id)
    assert reopened is not None
    assert reopened.bot_id == "b-1"
    assert reopened.goal == "fix test_x and test_y"
    assert reopened.gate == "blocked"
    assert reopened.subscriber_mode == "live"
    assert reopened.dedupe_key == "user:evt-1"
    assert "user:evt-1" in reopened.dedupe_keys
    assert reopened.budget["used"] == {"tokens": 0, "runs": 0}
    assert reopened.budget["display_cache"] is True
    assert reopened.worker["subagent_id"] is None


def test_thread_log_reuses_roomlog_schema_and_monotonic_seq(tmp_path):
    manager = ThreadManager(tmp_path)
    thread = manager.create_thread("b-1", goal="g")
    manager.append_user(thread.id, "first")
    manager.append_user(thread.id, "second", source="trigger")
    manager.append_system(thread.id, "[system] note")

    entries = manager.entries(thread.id)
    assert [e.seq for e in entries] == [1, 2, 3]
    assert [e.kind for e in entries] == ["user", "post", "system"]
    assert entries[0].speaker == "user"
    assert entries[1].speaker == "trigger"
    assert entries[2].speaker is None
    assert all(e.ts for e in entries)

    log_path = tmp_path / ".asterwynd" / "supervisor" / "threads" / f"{thread.id}.jsonl"
    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [line["seq"] for line in lines] == [1, 2, 3]
    assert set(lines[0]) == {"seq", "speaker", "kind", "text", "ts"}

    # Same RoomLog instance re-opened -> continuation.
    manager2 = ThreadManager(tmp_path)
    manager2.append_user(thread.id, "fourth")
    assert [e.seq for e in manager2.entries(thread.id)] == [1, 2, 3, 4]


def test_thread_roomlog_cursor_and_bounded_injection(tmp_path):
    manager = ThreadManager(tmp_path)
    thread = manager.create_thread("b-1", goal="g")
    for i in range(30):
        manager.append_user(thread.id, f"m{i}")

    view = manager.build_injection(thread.id, "bot:b-1")
    assert view["first_look"] is True
    assert len(view["current"]) + len(view["earlier"]) <= ROOM_FIRST_LOOK
    assert "m29" in view["rendered"]["current"]
    assert view["current"][-1].text == "m29"
    assert view["earlier"][-1].text == "m28"

    manager.advance_seen(thread.id, "bot:b-1")
    stored = manager.get_thread(thread.id)
    assert stored.seen["bot:b-1"] == 30

    for i in range(40):
        manager.append_user(thread.id, f"n{i}")
    view2 = manager.build_injection(thread.id, "bot:b-1")
    total = len(view2["earlier"]) + len(view2["current"])
    assert total <= ROOM_DELTA_MAX
    assert view2["first_look"] is False
    assert "n39" in view2["rendered"]["current"]

    # round_start splits current vs earlier context
    round_start = manager.log(thread.id).seq + 1
    manager.append_user(thread.id, "now0")
    view3 = manager.build_injection(
        thread.id, "other-member", round_start=round_start
    )
    assert [e.text for e in view3["current"]] == ["now0"]
    assert len(view3["earlier"]) <= ROOM_EARLIER_MAX
    # Per-member cursors are independent.
    manager.advance_seen(thread.id, "other-member")
    assert manager.seen_cursor(thread.id, "other-member") == manager.log(thread.id).seq
    assert manager.seen_cursor(thread.id, "bot:b-1") == 30


def test_worker_result_bounded_summary_and_refs_only(tmp_path):
    manager = ThreadManager(tmp_path)
    thread = manager.create_thread("b-1", goal="g")
    long_result = "X" * 500
    entry = manager.append_worker_result(
        thread.id,
        subagent_id="sa-1",
        run_id="run-1",
        status="completed",
        summary=long_result,
        trace_ref=".asterwynd/traces/run-1.json",
        result_ref="artifact://agent/worker-run-1/result",
        tokens=123,
    )
    assert entry.kind == "post"
    assert entry.speaker == "worker:sa-1"
    assert ".asterwynd/traces/run-1.json" in entry.text
    summary_part = entry.text.split("] ", 1)[1].split(" | trace:", 1)[0]
    assert len(summary_part) <= 100
    assert long_result not in entry.text
    assert bounded_worker_summary(long_result, 100).endswith("…")

    reloaded = manager.get_thread(thread.id)
    assert reloaded.worker["subagent_id"] == "sa-1"
    assert reloaded.worker["run_id"] == "run-1"
    assert reloaded.worker["run_ids"] == ["run-1"]
    assert reloaded.worker["result_refs"] == ["artifact://agent/worker-run-1/result"]
    assert reloaded.worker["trace_refs"] == [".asterwynd/traces/run-1.json"]
    assert reloaded.budget["used"] == {"tokens": 123, "runs": 1}
    # Thread metadata carries refs only — no copied message bodies / ledger entries.
    meta = json.loads(
        (tmp_path / ".asterwynd" / "supervisor" / "threads" / f"{thread.id}.json").read_text(
            encoding="utf-8"
        )
    )
    assert "messages" not in meta
    assert "cost_usd" not in meta["budget"]["used"]


def test_dedupe_lookup_persists(tmp_path):
    manager = ThreadManager(tmp_path)
    key = ThreadManager.canonical_dedupe_key("trigger", "ci-42")
    thread = manager.create_thread("b-1", goal="g", dedupe_key=key)
    reopened = ThreadManager(tmp_path)
    assert reopened.find_by_dedupe("b-1", key).id == thread.id
    assert reopened.find_by_dedupe("b-2", key) is None
    assert reopened.find_by_dedupe("b-1", "trigger:ci-43") is None


def test_invalid_metadata_values_rejected(tmp_path):
    manager = ThreadManager(tmp_path)
    with pytest.raises(ValueError):
        manager.create_thread("b-1", subscriber_mode="bogus")
    thread = manager.create_thread("b-1")
    with pytest.raises(ValueError):
        manager.update_thread(thread.id, gate="bogus")
