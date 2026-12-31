"""S3 read-only trigger sources, cron parser, fs diff, self-write, bus guards."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from agent.config import (
    TriggerSourceConfig,
    TriggerRuleConfig,
    TriggersConfig,
)
from agent.triggers.bus import TriggerBus
from agent.triggers.cron_expr import cron_matches, minute_bucket, parse_cron
from agent.triggers.errors import (
    ReadOnlySourceError,
    TriggerSourceNotImplementedError,
)
from agent.triggers.models import TriggerEvent
from agent.triggers.self_write import SelfWriteRegistry
from agent.triggers.sources import (
    BenchmarkTriggerSource,
    CiTriggerSource,
    CronTriggerSource,
    FsTriggerSource,
    ImTriggerSource,
    build_sources,
    describe_triggers_config,
)
from agent.triggers.sources.base import TriggerSource
from agent.triggers.store import TriggerStateStore
from agent.tools.builtin.edit import EditTool
from agent.tools.builtin.write import WriteTool
from agent.workspace_policy import WorkspacePolicy


def test_cron_parser_matches_fields_and_lists():
    schedule = parse_cron("*/15 9-17 1,15 * 1-5")
    assert cron_matches(schedule, datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc))
    assert cron_matches(schedule, datetime(2026, 12, 16, 17, 45, tzinfo=timezone.utc))
    assert not cron_matches(schedule, datetime(2026, 12, 16, 9, 5, tzinfo=timezone.utc))
    assert not cron_matches(schedule, datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc))
    assert not cron_matches(schedule, datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc))
    assert minute_bucket(datetime(2026, 12, 16, 9, 0, 30, tzinfo=timezone.utc)) == "2026-12-16T09:00Z"


def test_cron_parser_sunday_zero_and_seven():
    for expr in ("0 0 * * 0", "0 0 * * 7"):
        schedule = parse_cron(expr)
        sunday = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)  # Sunday
        assert cron_matches(schedule, sunday)
        assert not cron_matches(
            schedule, datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
        )


@pytest.mark.parametrize(
    "expr",
    ["", "* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8", "*/0 * * * *", "a * * * *"],
)
def test_cron_parser_rejects_invalid(expr):
    with pytest.raises(ValueError):
        parse_cron(expr)


def _state(tmp_path):
    return TriggerStateStore(tmp_path)


def test_cron_source_buckets_idempotent_and_persisted(tmp_path):
    config = TriggerSourceConfig(
        id="daily",
        type="cron",
        bot_id="b1",
        schedule="*/5 * * * *",
        prompt="check {scheduled_for}",
    )
    source = CronTriggerSource(
        config,
        workspace_root=tmp_path,
        state_store=_state(tmp_path),
    )
    due = datetime(2026, 12, 16, 12, 5, tzinfo=timezone.utc).timestamp()
    events = source.poll(due)
    assert len(events) == 1
    event = events[0]
    assert event.source == "cron"
    assert event.source_id == "daily"
    assert event.event_type == "cron_due"
    assert event.dedupe_key == "2026-12-16T12:05Z"
    assert event.text == "check 2026-12-16T12:05Z"
    assert event.bot_id == "b1"
    assert event.evidence["schedule"] == "*/5 * * * *"

    assert event.evidence["caught_up"] is False
    # Same minute (even with later seconds) -> no duplicate within the same
    # source instance even before ack.
    assert source.poll(due + 20) == []
    # Ack commits the pending bucket; a new source instance sees no duplicate.
    source.ack(event)
    source2 = CronTriggerSource(
        config,
        workspace_root=tmp_path,
        state_store=_state(tmp_path),
    )
    assert source2.poll(due + 30) == []
    # Non-matching minute -> no event.
    not_due = datetime(2026, 12, 16, 12, 6, tzinfo=timezone.utc).timestamp()
    assert source2.poll(not_due) == []
    # Next matching minute -> next event.
    next_due = datetime(2026, 12, 16, 12, 10, tzinfo=timezone.utc).timestamp()
    events2 = source2.poll(next_due)
    assert [e.dedupe_key for e in events2] == ["2026-12-16T12:10Z"]


def test_cron_source_catches_up_missed_minutes(tmp_path):
    config = TriggerSourceConfig(
        id="daily", type="cron", bot_id="b1", schedule="*/5 * * * *"
    )
    source = CronTriggerSource(
        config, workspace_root=tmp_path, state_store=_state(tmp_path)
    )
    before = datetime(2026, 12, 16, 12, 4, tzinfo=timezone.utc).timestamp()
    assert source.poll(before) == []
    # Poll happens after the 12:05 due minute -> catch up instead of dropping.
    after = datetime(2026, 12, 16, 12, 6, 10, tzinfo=timezone.utc).timestamp()
    events = source.poll(after)
    assert [e.dedupe_key for e in events] == ["2026-12-16T12:05Z"]
    assert events[0].evidence["scheduled_for"] == "2026-12-16T12:05Z"
    assert events[0].evidence["caught_up"] is True
    source.ack(events[0])
    assert source.poll(after + 5) == []
    # Next poll catches only the new due minute.
    later = datetime(2026, 12, 16, 12, 11, tzinfo=timezone.utc).timestamp()
    events2 = source.poll(later)
    assert [e.dedupe_key for e in events2] == ["2026-12-16T12:10Z"]


def test_cron_source_pending_bucket_retried_until_ack(tmp_path):
    config = TriggerSourceConfig(
        id="daily", type="cron", bot_id="b1", schedule="*/5 * * * *"
    )
    due = datetime(2026, 12, 16, 12, 5, tzinfo=timezone.utc).timestamp()
    first = CronTriggerSource(
        config, workspace_root=tmp_path, state_store=_state(tmp_path)
    )
    events = first.poll(due)
    assert [e.dedupe_key for e in events] == ["2026-12-16T12:05Z"]

    # Process/source restarts before ack: pending bucket is re-emitted.
    second = CronTriggerSource(
        config, workspace_root=tmp_path, state_store=_state(tmp_path)
    )
    retried = second.poll(due + 10)
    assert [e.dedupe_key for e in retried] == ["2026-12-16T12:05Z"]
    second.ack(retried[0])
    third = CronTriggerSource(
        config, workspace_root=tmp_path, state_store=_state(tmp_path)
    )
    assert third.poll(due + 20) == []


def test_cron_source_every_seconds(tmp_path):
    config = TriggerSourceConfig(id="often", type="cron", every_seconds=60, bot_id="b1")
    source = CronTriggerSource(
        config, workspace_root=tmp_path, state_store=_state(tmp_path)
    )
    first = source.poll(3600)
    assert len(first) == 1 and first[0].dedupe_key == "60"
    assert source.poll(3620) == []
    second = source.poll(3660)
    assert len(second) == 1 and second[0].dedupe_key == "61"
    assert second[0].evidence["every_seconds"] == 60


def test_fs_source_baseline_diff_created_modified_deleted_and_ignores(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    file_a = docs / "a.md"
    file_a.write_text("v1", encoding="utf-8")
    (docs / "secret.tmp").write_text("temp", encoding="utf-8")
    (docs / ".git").mkdir()
    (docs / ".git" / "config").write_text("ignored", encoding="utf-8")
    (docs / "__pycache__").mkdir()
    (docs / "__pycache__" / "x.pyc").write_bytes(b"pyc")

    config = TriggerSourceConfig(
        id="docs-watch",
        type="fs",
        bot_id="b1",
        paths=("docs",),
        ignore_patterns=("*.tmp",),
    )
    source = FsTriggerSource(
        config, workspace_root=tmp_path, state_store=_state(tmp_path)
    )
    assert source.poll(1000) == []  # baseline only

    file_a.write_text("v2 longer", encoding="utf-8")
    events = source.poll(1001)
    assert len(events) == 1
    modified = events[0]
    assert modified.source == "fs"
    assert modified.event_type == "fs_change"
    assert modified.evidence["op"] == "modified"
    assert modified.evidence["path"] == "docs/a.md"
    assert modified.evidence["fingerprint"]["size"] == len("v2 longer")
    assert modified.dedupe_key.startswith("modified:docs/a.md:")

    new_file = docs / "b.md"
    new_file.write_text("new", encoding="utf-8")
    (docs / "ignored.tmp").write_text("tmp", encoding="utf-8")
    events2 = source.poll(1002)
    assert len(events2) == 1
    assert events2[0].evidence["op"] == "created"
    assert events2[0].evidence["path"] == "docs/b.md"

    file_a.unlink()
    events3 = source.poll(1003)
    assert len(events3) == 1
    assert events3[0].evidence["op"] == "deleted"
    assert events3[0].evidence["path"] == "docs/a.md"

    # No ignored path ever emitted; unchanged poll emits nothing.
    assert source.poll(1004) == []
    all_paths = [
        e.evidence.get("path")
        for e in [*events, *events2, *events3]
    ]
    assert all(
        path not in {".git/config", "__pycache__/x.pyc", "docs/.git/config", "docs/__pycache__/x.pyc"}
        and not str(path).endswith(".tmp")
        for path in all_paths
    )


def test_fs_source_rejects_escape_path(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = TriggerSourceConfig(id="x", type="fs", paths=("docs",))
    # Simulate a symlink root escaping the workspace.
    link = workspace / "docs"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink unsupported")
    with pytest.raises(ValueError, match="escapes workspace"):
        FsTriggerSource(
            config, workspace_root=workspace, state_store=_state(workspace)
        )


@pytest.mark.asyncio
async def test_workspace_policy_write_observers_and_tools(tmp_path):
    policy = WorkspacePolicy(tmp_path)
    seen: list[tuple[str, dict]] = []

    def observer(path, info):
        seen.append((str(path), info))

    def broken_observer(path, info):
        raise RuntimeError("boom")

    policy.add_write_observer(observer)
    policy.add_write_observer(broken_observer)

    write_tool = WriteTool(policy=policy)
    result = await write_tool.execute(path="docs/new.md", content="hello")
    assert "已写入" in result
    assert seen and seen[-1][1]["tool"] == "Write"
    assert seen[-1][1]["relative_path"] == "docs/new.md"
    assert seen[-1][1]["size"] == 5

    edit_tool = EditTool(policy=policy)
    result2 = await edit_tool.execute(
        path="docs/new.md", old_string="hello", new_string="hello world"
    )
    assert "Replaced 1" in result2
    assert seen[-1][1]["tool"] == "Edit"
    assert seen[-1][1]["size"] == 11
    # Removing observer stops notifications (broken observer isolated above).
    count = len(seen)
    policy.remove_write_observer(observer)
    result3 = await write_tool.execute(path="docs/new2.md", content="after remove")
    assert "已写入" in result3
    assert len(seen) == count
    policy.remove_write_observer(broken_observer)
    assert policy._write_observers == []


def test_self_write_registry_persists_and_consumes(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    target = docs / "a.md"
    target.write_text("v1", encoding="utf-8")
    registry = SelfWriteRegistry(tmp_path)
    entry = registry.record(target, tool="Write", actor_run_id="run-1")
    assert entry is not None
    assert entry["relative_path"] == "docs/a.md"
    assert entry["actor_run_id"] == "run-1"

    # New instance (simulates a fresh CLI process) loads persisted marker.
    fresh = SelfWriteRegistry(tmp_path)
    fp = fresh.entries()[0]
    matched = fresh.consume_if_match("docs/a.md", fp)
    assert matched is not None
    assert matched["actor_run_id"] == "run-1"
    # Consumed -> a second external write with the same content is not suppressed.
    assert fresh.consume_if_match("docs/a.md", fp) is None
    assert SelfWriteRegistry(tmp_path).entries() == []


def test_fs_source_suppresses_recorded_self_write_and_emits_evidence(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    target = docs / "a.md"
    target.write_text("v1", encoding="utf-8")
    state = _state(tmp_path)
    registry = SelfWriteRegistry(tmp_path)
    config = TriggerSourceConfig(id="docs-watch", type="fs", paths=("docs",), bot_id="b1")
    source = FsTriggerSource(
        config, workspace_root=tmp_path, state_store=state, self_writes=registry
    )
    assert source.poll(1000) == []

    target.write_text("worker-write", encoding="utf-8")
    registry.record(target, tool="Write", actor_run_id="run-42")
    events = source.poll(1001)
    assert len(events) == 1
    suppressed = events[0]
    assert suppressed.suppressed is True
    assert suppressed.suppression_reason == "self_write"
    assert suppressed.evidence["op"] == "modified"
    assert suppressed.evidence["path"] == "docs/a.md"
    assert suppressed.evidence["actor_run_id"] == "run-42"
    assert suppressed.evidence["tool"] == "Write"

    # Marker consumed; an external write with different content triggers normally.
    target.write_text("external-edit", encoding="utf-8")
    events2 = source.poll(1002)
    assert len(events2) == 1
    assert events2[0].suppressed is False
    assert events2[0].evidence["op"] == "modified"
    assert events2[0].evidence["path"] == "docs/a.md"


class _ListSource(TriggerSource):
    kind = "cron"
    read_only = True
    implemented = True

    def __init__(self, source_id: str, events: list[TriggerEvent]):
        self.config = TriggerSourceConfig(id=source_id, type="cron", schedule="* * * * *")
        self.source_id = source_id
        self.bot_id = None
        self.thread_id = None
        self.workspace_root = None
        self.state_store = None
        self.self_writes = None
        self._events = events

    def poll(self, now: float) -> list[TriggerEvent]:
        return list(self._events)


def test_bus_rejects_non_readonly_and_reserved_sources(tmp_path):
    store = _state(tmp_path)
    config = TriggersConfig(enabled=True, max_pending_events=10)
    bus = TriggerBus(config, state_store=store)

    class _NonReadOnly(_ListSource):
        read_only = False

    with pytest.raises(ReadOnlySourceError):
        bus.register_source(_NonReadOnly("bad", []))

    reserved = BenchmarkTriggerSource(
        TriggerSourceConfig(id="bm", type="benchmark", enabled=False),
        workspace_root=tmp_path,
        state_store=store,
    )
    with pytest.raises(TriggerSourceNotImplementedError):
        bus.register_source(reserved)

    class _ReservedKind(_ListSource):
        kind = "ci"

    with pytest.raises(ReadOnlySourceError):
        bus.register_source(_ReservedKind("ci-source", []))

    for cls in (BenchmarkTriggerSource, CiTriggerSource, ImTriggerSource):
        inst = cls(
            TriggerSourceConfig(id="r", type=cls.kind, enabled=False),
            workspace_root=tmp_path,
            state_store=store,
        )
        with pytest.raises(TriggerSourceNotImplementedError):
            inst.poll(0.0)
        assert inst.read_only is True and inst.implemented is False


def test_bus_queue_limit_preserves_existing_and_records_evidence(tmp_path):
    store = _state(tmp_path)
    config = TriggersConfig(
        enabled=True,
        default_bot_id="b1",
        max_pending_events=1,
    )
    bus = TriggerBus(config, state_store=store)
    events = [
        TriggerEvent(
            source="cron",
            source_id="src",
            event_type="cron_due",
            dedupe_key=str(i),
            text=f"task {i}",
            bot_id="b1",
        )
        for i in range(2)
    ]
    bus.register_source(_ListSource("src", events))
    collected = bus.collect(now=1000)
    assert collected.collected == 2
    assert collected.queued == 1
    assert len(collected.queue_full) == 1
    assert collected.queue_full[0]["summary"] == "queue_full"
    assert bus.pending_count() == 1
    pending = bus.drain_pending()
    assert [p.event.text for p in pending] == ["task 0"]
    evidence = store.read_evidence()
    assert any(e["summary"] == "queue_full" for e in evidence)


def test_bus_source_poll_error_is_isolated(tmp_path):
    store = _state(tmp_path)
    config = TriggersConfig(enabled=True, default_bot_id="b1", max_pending_events=5)
    bus = TriggerBus(config, state_store=store)

    class _Broken(_ListSource):
        def poll(self, now: float):
            raise RuntimeError("poll exploded")

    bus.register_source(_Broken("broken", []))
    bus.register_source(
        _ListSource(
            "good",
            [
                TriggerEvent(
                    source="cron",
                    source_id="good",
                    event_type="cron_due",
                    dedupe_key="1",
                    text="ok",
                    bot_id="b1",
                )
            ],
        )
    )
    collected = bus.collect(now=1000)
    assert collected.queued == 1
    assert len(collected.errors) == 1
    assert "poll exploded" in str(collected.errors[0]["reason"])
    assert any(
        e.get("source_id") == "broken" and e.get("summary") == "error"
        for e in store.read_evidence()
    )


def test_describe_triggers_config_lists_reserved_source_metadata():
    config = TriggersConfig(
        enabled=True,
        sources=(
            TriggerSourceConfig(id="c", type="cron", schedule="* * * * *"),
            TriggerSourceConfig(id="ci", type="ci", enabled=False),
        ),
    )
    described = describe_triggers_config(config)
    assert described["enabled"] is True
    assert described["sources"][0]["implemented"] is True
    assert described["sources"][1]["implemented"] is False
    assert described["sources"][1]["read_only"] is True
    assert described["sources"][1]["enabled"] is False


def test_build_sources_rejects_reserved_when_enabled(tmp_path):
    config = TriggersConfig(
        enabled=True,
        sources=(TriggerSourceConfig(id="ci", type="ci", enabled=True),),
    )
    with pytest.raises(TriggerSourceNotImplementedError):
        build_sources(
            config,
            workspace_root=tmp_path,
            state_store=_state(tmp_path),
        )


def test_fs_self_write_suppression_survives_process_restart(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    target = docs / "a.md"
    target.write_text("v1", encoding="utf-8")
    config = TriggerSourceConfig(id="docs-watch", type="fs", paths=("docs",), bot_id="b1")
    state = _state(tmp_path)
    first_run = FsTriggerSource(
        config,
        workspace_root=tmp_path,
        state_store=state,
        self_writes=SelfWriteRegistry(tmp_path),
    )
    assert first_run.poll(1000) == []

    # Agent writes and the process records the self-write fingerprint, then exits.
    target.write_text("agent output", encoding="utf-8")
    SelfWriteRegistry(tmp_path).record(target, tool="Write", actor_run_id="run-99")

    # A fresh process reconstructs the source + registry from disk; poll suppresses.
    fresh_registry = SelfWriteRegistry(tmp_path)
    second_run = FsTriggerSource(
        config,
        workspace_root=tmp_path,
        state_store=_state(tmp_path),
        self_writes=fresh_registry,
    )
    events = second_run.poll(1001)
    assert len(events) == 1
    assert events[0].suppressed is True
    assert events[0].suppression_reason == "self_write"
    assert events[0].evidence["actor_run_id"] == "run-99"
    assert fresh_registry.entries() == []


def test_fs_dedupe_keys_unique_across_delete_recreate_and_content_revert(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    target = docs / "a.md"
    target.write_text("v1", encoding="utf-8")
    config = TriggerSourceConfig(id="docs-watch", type="fs", paths=("docs",), bot_id="b1")
    source = FsTriggerSource(
        config, workspace_root=tmp_path, state_store=_state(tmp_path)
    )
    assert source.poll(1000) == []

    events = []
    target.unlink()
    events.extend(source.poll(1001))
    target.write_text("v1", encoding="utf-8")
    events.extend(source.poll(1002))
    target.unlink()
    events.extend(source.poll(1003))
    target.write_text("v1", encoding="utf-8")
    events.extend(source.poll(1004))
    target.write_text("v2", encoding="utf-8")
    events.extend(source.poll(1005))
    target.write_text("v1", encoding="utf-8")
    events.extend(source.poll(1006))

    assert [e.evidence["op"] for e in events] == [
        "deleted", "created", "deleted", "created", "modified", "modified"
    ]
    keys = [e.dedupe_key for e in events]
    assert len(set(keys)) == len(keys) == 6
    assert [e.evidence["change_seq"] for e in events] == [1, 2, 3, 4, 5, 6]
    assert all(":seq" in key for key in keys)


def test_fs_scan_oserror_does_not_emit_false_deleted_or_created(tmp_path, monkeypatch):
    import agent.triggers.sources.fs as fs_module

    docs = tmp_path / "docs"
    docs.mkdir()
    target = docs / "a.md"
    target.write_text("v1", encoding="utf-8")
    config = TriggerSourceConfig(id="docs-watch", type="fs", paths=("docs",), bot_id="b1")
    source = FsTriggerSource(
        config, workspace_root=tmp_path, state_store=_state(tmp_path)
    )
    assert source.poll(1000) == []
    original = fs_module.file_fingerprint

    def flaky(path):
        if path.resolve() == target.resolve():
            raise OSError("transient read error")
        return original(path)

    monkeypatch.setattr(fs_module, "file_fingerprint", flaky)
    # Existing file transiently unreadable -> no false deleted event.
    assert source.poll(1001) == []
    monkeypatch.setattr(fs_module, "file_fingerprint", original)
    # Still no false created event on recovery; baseline was preserved.
    assert source.poll(1002) == []

    # Content changed while fingerprint was failing -> one modified event
    # later, not deleted+created.
    target.write_text("v2", encoding="utf-8")
    monkeypatch.setattr(fs_module, "file_fingerprint", flaky)
    assert source.poll(1003) == []
    monkeypatch.setattr(fs_module, "file_fingerprint", original)
    events = source.poll(1004)
    assert len(events) == 1
    assert events[0].evidence["op"] == "modified"
    assert events[0].evidence["path"] == "docs/a.md"
    assert source.poll(1005) == []

    # Directory walk OSError preserves previous snapshot instead of deleting.
    original_walk = fs_module.os.walk

    def broken_walk(path, onerror=None, followlinks=False):
        if onerror:
            onerror(OSError("walk permission denied"))
        return iter(())

    target.write_text("v3", encoding="utf-8")
    monkeypatch.setattr(fs_module.os, "walk", broken_walk)
    assert source.poll(1006) == []
    monkeypatch.setattr(fs_module.os, "walk", original_walk)
    walk_events = source.poll(1007)
    assert len(walk_events) == 1
    assert walk_events[0].evidence["op"] == "modified"
    assert walk_events[0].evidence["path"] == "docs/a.md"
