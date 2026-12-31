from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from agent.rsi.errors import StoreError, StoreVersionError
from agent.rsi.model import (
    CandidateRecord,
    ExperienceRecord,
    Mutation,
    Playbook,
    PlaybookEntry,
    default_root_playbook,
    candidate_id_for_playbook,
)
from agent.rsi.store import EvolutionStore, EVENTS_SCHEMA, resolve_store_dir


def _clock():
    return datetime(2026, 12, 15, 0, 0, 0, tzinfo=timezone.utc)


def make_store(tmp_path):
    return EvolutionStore(tmp_path / "rsi", time_source=_clock)


def eligible_candidate(parent: CandidateRecord, text="Run validation after edits."):
    updated = Playbook(
        entries=(
            *parent.playbook.entries,
            PlaybookEntry(
                id="b-test",
                section="verification",
                text=text,
                evidence_ids=("exp-1",),
                created_generation=1,
            ),
        )
    )
    now = "2026-12-15T00:00:00+00:00"
    return CandidateRecord(
        id=candidate_id_for_playbook(updated),
        parent_id=parent.id,
        generation=1,
        playbook=updated,
        status="eligible",
        mutations=(
            Mutation(
                op="add",
                section="verification",
                text=text,
                evidence_ids=("exp-1",),
            ),
        ),
        rationale="test",
        proposer="heuristic",
        evidence_ids=("exp-1",),
        created_at=now,
        updated_at=now,
        evaluations={},
    )


def test_ensure_root_is_idempotent_and_persists_round_trip(tmp_path):
    store = make_store(tmp_path)
    assert not store.exists()
    root = store.ensure_root()
    assert root.id == candidate_id_for_playbook(default_root_playbook())
    assert root.id.startswith("pb-") and len(root.id) == 19
    assert root.status == "promoted"
    assert store.exists()
    again = store.ensure_root()
    assert again.id == root.id
    assert store.active_candidate().id == root.id
    events = store.read_events()
    assert [e["event_type"] for e in events] == ["root_initialized"]
    assert events[0]["seq"] == 1


def test_resolve_store_dir_explicit_and_project_scope(tmp_path, monkeypatch):
    explicit = tmp_path / "explicit"
    assert resolve_store_dir(tmp_path, explicit) == explicit.resolve()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    child = repo / "sub"
    child.mkdir()
    monkeypatch.setattr("agent.rsi.store.RSI_DIR_BASE", tmp_path / "base")
    a = resolve_store_dir(repo)
    b = resolve_store_dir(child)
    assert a == b
    assert a.parent.parent == tmp_path / "base"


def test_schema_version_rejections(tmp_path):
    store = make_store(tmp_path)
    store.ensure_root()
    payload = json.loads(store.state_path.read_text(encoding="utf-8"))
    payload.pop("schema_version")
    store.state_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(StoreVersionError):
        store.load_state()
    payload["schema_version"] = 99
    store.state_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(StoreVersionError):
        store.load_state()


def test_promote_requires_eligible_and_rollback_semantics(tmp_path):
    store = make_store(tmp_path)
    root = store.ensure_root()
    cand = eligible_candidate(root)
    store.save_candidate(cand)

    with pytest.raises(StoreError) as exc:
        store.promote(root.id)
    assert exc.value.code == "already_active"

    promoted = store.promote(cand.id)
    assert promoted.status == "promoted"
    assert store.active_candidate().id == cand.id
    state = store.load_state()
    assert state["previous_active_candidate_id"] == root.id
    assert store.load_candidate(root.id).status == "superseded"
    events = store.read_events()
    assert events[-1]["event_type"] == "candidate_promoted"
    assert events[-1]["data"]["auto"] is False

    with pytest.raises(StoreError) as exc:
        store.promote(cand.id)
    assert exc.value.code == "already_active"

    rolled = store.rollback()
    assert rolled.id == root.id
    assert store.load_candidate(cand.id).status == "rolled_back"
    state = store.load_state()
    assert state["active_candidate_id"] == root.id
    assert state["previous_active_candidate_id"] == cand.id

    # second default rollback toggles back (documented toggle semantics)
    again = store.rollback()
    assert again.id == cand.id

    with pytest.raises(StoreError) as exc:
        store.rollback(to_candidate_id=cand.id)
    assert exc.value.code == "invalid_target"


def test_rollback_rejects_no_previous_and_rejected_target(tmp_path):
    store = make_store(tmp_path)
    root = store.ensure_root()
    with pytest.raises(StoreError) as exc:
        store.rollback()
    assert exc.value.code == "no_previous"

    cand = eligible_candidate(root)
    rejected = cand.with_updates(status="rejected")
    store.save_candidate(rejected)
    with pytest.raises(StoreError) as exc:
        store.rollback(to_candidate_id=rejected.id)
    assert exc.value.code == "invalid_target"

    with pytest.raises(StoreError) as exc:
        store.promote(rejected.id)
    assert exc.value.code == "not_eligible"


def test_dangling_active_and_corrupt_candidate_handling(tmp_path):
    store = make_store(tmp_path)
    root = store.ensure_root()
    cand = eligible_candidate(root)
    store.save_candidate(cand)
    # corrupt one candidate while keeping root intact
    bad_path = store.candidates_dir / "pb-bad.json"
    bad_path.write_text("{not json", encoding="utf-8")
    candidates, diagnostics = store.list_candidates()
    assert any(c.id == root.id for c in candidates)
    assert any("pb-bad.json" in d for d in diagnostics)
    with pytest.raises(StoreError):
        store.load_candidate("pb-bad")

    # tamper candidate content hash -> StoreError
    cand_path = store.candidates_dir / f"{cand.id}.json"
    payload = json.loads(cand_path.read_text(encoding="utf-8"))
    payload["playbook"]["entries"][-1]["text"] = "Tampered guidance text."
    cand_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(StoreError) as exc:
        store.load_candidate(cand.id)
    assert exc.value.code == "store_corrupt"

    # dangling active
    state = json.loads(store.state_path.read_text(encoding="utf-8"))
    state["active_candidate_id"] = "pb-deadbeefdeadbeef"
    store.state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(StoreError) as exc:
        store.load_state()
    assert exc.value.code == "dangling_active"


def test_root_pinned_text_tampering_is_rejected_on_load(tmp_path):
    store = make_store(tmp_path)
    root = store.ensure_root()
    path = store.candidates_dir / f"{root.id}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["playbook"]["entries"][0]["text"] = "tampered"
    # keep id hash matching? Even if id mismatch, both cause store_corrupt.
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(StoreError) as exc:
        store.load_candidate(root.id)
    assert exc.value.code == "store_corrupt"


def test_events_trailing_partial_line_is_truncated_and_next_append_has_clean_seq(tmp_path):
    store = make_store(tmp_path)
    store.ensure_root()
    store.append_event("first", data={"a": 1})
    with open(store.events_path, "a", encoding="utf-8") as handle:
        handle.write('{"schema":"asterwynd/rsi-event@v1","seq":3')  # half line, no newline
    events = store.read_events()
    assert [e["event_type"] for e in events] == ["root_initialized", "first"]
    assert store.events_path.read_text(encoding="utf-8").endswith("\n")
    appended = store.append_event("second", data={"b": 2})
    assert appended["seq"] == 3
    events = store.read_events()
    assert [e["seq"] for e in events] == [1, 2, 3]
    assert events[-1]["event_type"] == "second"
    # valid last line without newline gets normalized
    raw = store.events_path.read_text(encoding="utf-8").rstrip("\n")
    store.events_path.write_text(raw, encoding="utf-8")
    assert len(store.read_events()) == 3
    assert store.events_path.read_text(encoding="utf-8").endswith("\n")


def test_events_middle_corruption_and_seq_gap_raise(tmp_path):
    store = make_store(tmp_path)
    store.ensure_root()
    store.append_event("first")
    lines = store.events_path.read_text(encoding="utf-8").splitlines()
    # middle corrupt line
    corrupted = "\n".join([lines[0], "{bad", lines[1]]) + "\n"
    store.events_path.write_text(corrupted, encoding="utf-8")
    with pytest.raises(StoreError) as exc:
        store.read_events()
    assert exc.value.code == "store_corrupt"

    # seq gap
    ev = json.loads(lines[0])
    ev["seq"] = 2
    store.events_path.write_text(json.dumps(ev) + "\n", encoding="utf-8")
    with pytest.raises(StoreError) as exc:
        store.read_events()
    assert exc.value.code == "store_corrupt"


def test_experiences_merge_is_atomic_and_bounded(tmp_path):
    store = make_store(tmp_path)
    store.ensure_root()
    first = ExperienceRecord(
        id="exp-1",
        signature="sig1",
        failure_mode="test_failure",
        subject="test",
        outcome="failed",
        summary="failure one",
        evidence=({"kind": "result", "excerpt": "one"},),
        task_ids=("t1",),
        run_ids=("r1",),
        source="a",
        split="train",
        occurrences=1,
        first_seen_at="2026-01-01T00:00:00+00:00",
        last_seen_at="2026-01-01T00:00:00+00:00",
    )
    second = ExperienceRecord(
        id="exp-1",
        signature="sig1",
        failure_mode="test_failure",
        subject="test",
        outcome="failed",
        summary="failure two",
        evidence=(
            {"kind": "result", "excerpt": "one"},
            {"kind": "result", "excerpt": "two"},
        ),
        task_ids=("t2",),
        run_ids=("r2",),
        source="b",
        split="train",
        occurrences=2,
        first_seen_at="2026-01-02T00:00:00+00:00",
        last_seen_at="2026-01-02T00:00:00+00:00",
    )
    assert store.upsert_experiences([first]) == (1, 0)
    assert store.upsert_experiences([second]) == (0, 1)
    records = store.list_experiences()
    assert len(records) == 1
    rec = records[0]
    assert rec.occurrences == 3
    assert set(rec.task_ids) == {"t1", "t2"}
    assert len(rec.evidence) == 2
    assert rec.first_seen_at == "2026-01-01T00:00:00+00:00"
    assert rec.last_seen_at == "2026-01-02T00:00:00+00:00"
    assert store.list_experiences(split="gate") == []


def test_experience_schema_version_errors(tmp_path):
    store = make_store(tmp_path)
    store.root.mkdir(parents=True, exist_ok=True)
    store.experiences_path.write_text('{"id":"x"}\n', encoding="utf-8")
    with pytest.raises(StoreVersionError):
        store.list_experiences()
    store.experiences_path.write_text('{"id":"x","schema_version":9}\n', encoding="utf-8")
    with pytest.raises(StoreVersionError):
        store.list_experiences()


def test_write_run_report(tmp_path):
    store = make_store(tmp_path)
    json_path, md_path = store.write_run_report(
        "run-1", {"run_id": "run-1", "stopped_reason": None}, "# Report\n"
    )
    assert json_path.exists() and md_path.exists()
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["run_id"] == "run-1"


def test_candidate_and_experience_schema_versions_rejected(tmp_path):
    store = make_store(tmp_path)
    root = store.ensure_root()
    path = store.candidates_dir / f"{root.id}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["playbook"]["schema_version"] = 9
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(StoreVersionError):
        store.load_candidate(root.id)

    path = store.candidates_dir / f"{root.id}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["schema_version"] = 9
    # reset playbook version valid first
    payload["playbook"]["schema_version"] = 1
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(StoreVersionError):
        store.load_candidate(root.id)
