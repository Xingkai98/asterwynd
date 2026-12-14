"""Atomic, project-scoped persistence for RSI playbook evolution."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from agent.memory.persistent import _compute_project_hash, _find_scope_root
from agent.rsi.errors import PlaybookValidationError, StoreError, StoreVersionError
from agent.rsi.model import (
    CANDIDATE_SCHEMA_VERSION,
    EXPERIENCE_SCHEMA_VERSION,
    PLAYBOOK_SCHEMA_VERSION,
    REPORT_SCHEMA_VERSION,
    STATE_SCHEMA_VERSION,
    CandidateRecord,
    ExperienceRecord,
    Playbook,
    candidate_id_for_playbook,
    default_root_playbook,
)

logger = logging.getLogger("asterwynd.rsi.store")

RSI_DIR_BASE = Path.home() / ".asterwynd" / "projects"
RSI_DIR_NAME = "rsi"

EVENTS_SCHEMA = "asterwynd/rsi-event@v1"
EVENTS_SCHEMA_VERSION = 1

MAX_TASK_IDS_PER_EXPERIENCE = 10
MAX_RUN_IDS_PER_EXPERIENCE = 10
MAX_EVIDENCE_PER_EXPERIENCE = 3

_SAFE_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")


def resolve_store_dir(
    workspace_root: str | Path,
    store_dir: str | Path | None = None,
) -> Path:
    """Resolve an RSI store directory.

    Explicit ``store_dir`` wins. Otherwise derive the project-scoped path from
    the repository common root (all git worktrees share one store) using the
    same helpers as persistent memory.
    """
    if store_dir is not None:
        return Path(store_dir).expanduser().resolve()
    root = Path(workspace_root).expanduser()
    scope_root = _find_scope_root(root)
    resolved_root = scope_root or root.resolve()
    project_hash = _compute_project_hash(resolved_root)
    return RSI_DIR_BASE / project_hash / RSI_DIR_NAME


def _now_iso(time_source: Callable[[], datetime] | None = None) -> str:
    source = time_source or (lambda: datetime.now(timezone.utc))
    value = source()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    _atomic_write_text(path, text)


def _validate_segment(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_SEGMENT_RE.match(value):
        raise StoreError("invalid_id", f"unsafe {label}: {value!r}")
    return value


def _require_schema_version(payload: object, expected: int, label: str) -> None:
    if not isinstance(payload, dict):
        raise StoreError("store_corrupt", f"{label} must be a JSON object")
    if "schema_version" not in payload:
        raise StoreVersionError(f"{label} is missing schema_version")
    version = payload.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int) or version != expected:
        raise StoreVersionError(
            f"{label} has unsupported schema_version {version!r}; expected {expected}"
        )


class EvolutionStore:
    """Single-writer persistent store for RSI experiences, candidates, and events."""

    def __init__(
        self,
        root: str | Path,
        *,
        time_source: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self._time_source = time_source
        self._lock = threading.RLock()

    @classmethod
    def for_workspace(
        cls,
        workspace_root: str | Path,
        *,
        store_dir: str | Path | None = None,
        time_source: Callable[[], datetime] | None = None,
    ) -> "EvolutionStore":
        return cls(
            resolve_store_dir(workspace_root, store_dir),
            time_source=time_source,
        )

    # ------------------------------------------------------------------
    # Paths and basic state
    # ------------------------------------------------------------------
    @property
    def state_path(self) -> Path:
        return self.root / "state.json"

    @property
    def candidates_dir(self) -> Path:
        return self.root / "candidates"

    @property
    def experiences_path(self) -> Path:
        return self.root / "experiences.jsonl"

    @property
    def events_path(self) -> Path:
        return self.root / "events.jsonl"

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"

    def exists(self) -> bool:
        return self.state_path.is_file() or (
            self.candidates_dir.is_dir() and any(self.candidates_dir.glob("*.json"))
        ) or self.experiences_path.is_file() or self.events_path.is_file()

    def now_iso(self) -> str:
        return _now_iso(self._time_source)

    def _candidate_path(self, candidate_id: str) -> Path:
        safe = _validate_segment(candidate_id, "candidate_id")
        return self.candidates_dir / f"{safe}.json"

    def _read_json(self, path: Path, label: str) -> dict:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise StoreError("not_found", f"{label} not found: {path}") from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise StoreError("store_corrupt", f"{label} unreadable: {exc}") from exc
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise StoreError("store_corrupt", f"{label} invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise StoreError("store_corrupt", f"{label} must be a JSON object")
        return payload

    # ------------------------------------------------------------------
    # Candidates
    # ------------------------------------------------------------------
    def load_candidate(self, candidate_id: str) -> CandidateRecord:
        path = self._candidate_path(candidate_id)
        payload = self._read_json(path, f"candidate {candidate_id}")
        _require_schema_version(payload, CANDIDATE_SCHEMA_VERSION, f"candidate {candidate_id}")
        raw_playbook = payload.get("playbook")
        if isinstance(raw_playbook, dict):
            version = raw_playbook.get("schema_version")
            if isinstance(version, bool) or version != PLAYBOOK_SCHEMA_VERSION:
                raise StoreVersionError(
                    f"candidate {candidate_id} playbook has unsupported schema_version {version!r}"
                )
        try:
            record = CandidateRecord.from_dict(payload)
        except PlaybookValidationError as exc:
            raise StoreError("store_corrupt", f"candidate {candidate_id}: {exc}") from exc
        if record.id != candidate_id:
            raise StoreError(
                "store_corrupt",
                f"candidate file {candidate_id} contains different id {record.id!r}",
            )
        try:
            record.playbook.validate_structure()
        except PlaybookValidationError as exc:
            raise StoreError("store_corrupt", f"candidate {candidate_id}: {exc}") from exc
        expected_id = candidate_id_for_playbook(record.playbook)
        if record.id != expected_id:
            raise StoreError(
                "store_corrupt",
                f"candidate id {record.id} does not match playbook content hash {expected_id}",
            )
        return record

    def save_candidate(self, record: CandidateRecord) -> Path:
        try:
            record.playbook.validate_structure()
        except PlaybookValidationError as exc:
            raise StoreError("store_corrupt", f"candidate {record.id}: {exc}") from exc
        expected_id = candidate_id_for_playbook(record.playbook)
        if record.id != expected_id:
            raise StoreError(
                "store_corrupt",
                f"candidate id {record.id} does not match playbook content hash {expected_id}",
            )
        path = self._candidate_path(record.id)
        with self._lock:
            _atomic_write_json(path, record.to_dict())
        return path

    def candidate_exists(self, candidate_id: str) -> bool:
        return self._candidate_path(candidate_id).is_file()

    def list_candidates(self) -> tuple[list[CandidateRecord], list[str]]:
        if not self.candidates_dir.is_dir():
            return [], []
        candidates: list[CandidateRecord] = []
        diagnostics: list[str] = []
        for path in sorted(self.candidates_dir.glob("*.json")):
            try:
                candidates.append(self.load_candidate(path.stem))
            except StoreError as exc:
                diagnostics.append(f"{path.name}: {exc.code}: {exc.message}")
        return candidates, diagnostics

    # ------------------------------------------------------------------
    # State + root
    # ------------------------------------------------------------------
    def _read_state_payload(self) -> dict:
        if not self.state_path.is_file():
            raise StoreError("not_found", f"store state not found: {self.state_path}")
        payload = self._read_json(self.state_path, "state")
        _require_schema_version(payload, STATE_SCHEMA_VERSION, "state")
        active = payload.get("active_candidate_id")
        previous = payload.get("previous_active_candidate_id")
        if not isinstance(active, str) or not active:
            raise StoreError("store_corrupt", "state.active_candidate_id must be a non-empty string")
        if previous is not None and (not isinstance(previous, str) or not previous):
            raise StoreError(
                "store_corrupt",
                "state.previous_active_candidate_id must be null or a non-empty string",
            )
        return {"active_candidate_id": active, "previous_active_candidate_id": previous}

    def load_state(self) -> dict:
        with self._lock:
            state = self._read_state_payload()
            try:
                active = self.load_candidate(state["active_candidate_id"])
            except StoreError as exc:
                if exc.code == "not_found":
                    raise StoreError(
                        "dangling_active",
                        f"state.active_candidate_id points to missing candidate: "
                        f"{state['active_candidate_id']}",
                    ) from exc
                raise
            if active.status != "promoted":
                raise StoreError(
                    "state_candidate_inconsistent",
                    f"active candidate {active.id} has status {active.status!r}, expected 'promoted'",
                )
            previous_id = state["previous_active_candidate_id"]
            if previous_id is not None:
                try:
                    previous = self.load_candidate(previous_id)
                except StoreError as exc:
                    if exc.code == "not_found":
                        raise StoreError(
                            "state_candidate_inconsistent",
                            f"state.previous_active_candidate_id points to missing candidate: {previous_id}",
                        ) from exc
                    raise
                if previous.status not in {"superseded", "rolled_back"}:
                    raise StoreError(
                        "state_candidate_inconsistent",
                        f"previous candidate {previous.id} has status {previous.status!r}",
                    )
            return state

    def _write_state(self, active_candidate_id: str, previous_active_candidate_id: str | None) -> None:
        payload = {
            "schema_version": STATE_SCHEMA_VERSION,
            "active_candidate_id": active_candidate_id,
            "previous_active_candidate_id": previous_active_candidate_id,
            "updated_at": self.now_iso(),
        }
        _atomic_write_json(self.state_path, payload)

    def ensure_root(self) -> CandidateRecord:
        """Ensure baseline root candidate exists and is active (idempotent)."""
        with self._lock:
            if self.state_path.is_file():
                state = self.load_state()
                root_id = candidate_id_for_playbook(default_root_playbook())
                if not self.candidate_exists(root_id):
                    raise StoreError(
                        "store_corrupt",
                        f"root candidate {root_id} is missing from an initialized store",
                    )
                return self.load_candidate(root_id)
            now = self.now_iso()
            root_playbook = default_root_playbook()
            root_id = candidate_id_for_playbook(root_playbook)
            root_record = CandidateRecord(
                id=root_id,
                parent_id=None,
                generation=0,
                playbook=root_playbook,
                status="promoted",
                mutations=(),
                rationale="baseline root",
                proposer="root",
                evidence_ids=("root",),
                created_at=now,
                updated_at=now,
                evaluations={},
            )
            self.save_candidate(root_record)
            self._write_state(root_id, None)
            self.append_event(
                "root_initialized",
                candidate_id=root_id,
                data={"playbook_hash": root_playbook.content_hash()},
            )
            return root_record

    def active_candidate(self) -> CandidateRecord:
        state = self.load_state()
        return self.load_candidate(state["active_candidate_id"])

    def active_playbook(self) -> Playbook:
        return self.active_candidate().playbook

    def promote(self, candidate_id: str, *, auto: bool = False) -> CandidateRecord:
        with self._lock:
            state = self.load_state()
            active = self.load_candidate(state["active_candidate_id"])
            if candidate_id == active.id:
                raise StoreError("already_active", f"candidate {candidate_id} is already active")
            target = self.load_candidate(candidate_id)
            if target.status != "eligible":
                raise StoreError(
                    "not_eligible",
                    f"candidate {candidate_id} has status {target.status!r}; only 'eligible' can be promoted",
                )
            now = self.now_iso()
            old_updated = active.with_updates(status="superseded", updated_at=now)
            new_updated = target.with_updates(status="promoted", updated_at=now)
            # Commit order: candidate files first, state.json last.
            self.save_candidate(old_updated)
            self.save_candidate(new_updated)
            self._write_state(new_updated.id, old_updated.id)
            self.append_event(
                "candidate_promoted",
                candidate_id=new_updated.id,
                data={
                    "previous_active_candidate_id": old_updated.id,
                    "parent_id": new_updated.parent_id,
                    "generation": new_updated.generation,
                    "auto": bool(auto),
                    "gate_verdict": new_updated.gate_verdict,
                    "sealed_verdict": new_updated.sealed_verdict,
                },
            )
            return new_updated

    def rollback(self, to_candidate_id: str | None = None) -> CandidateRecord:
        with self._lock:
            state = self.load_state()
            active = self.load_candidate(state["active_candidate_id"])
            target_id = to_candidate_id or state["previous_active_candidate_id"]
            if target_id is None:
                raise StoreError("no_previous", "no previous active candidate to roll back to")
            if target_id == active.id:
                raise StoreError("invalid_target", f"target {target_id} is already active")
            target = self.load_candidate(target_id)
            if target.status in {"rejected", "eligible", "proposed"}:
                raise StoreError(
                    "invalid_target",
                    f"cannot roll back to candidate {target_id} with status {target.status!r}",
                )
            now = self.now_iso()
            old_updated = active.with_updates(status="rolled_back", updated_at=now)
            new_updated = target.with_updates(status="promoted", updated_at=now)
            self.save_candidate(old_updated)
            self.save_candidate(new_updated)
            self._write_state(new_updated.id, old_updated.id)
            self.append_event(
                "rollback",
                candidate_id=new_updated.id,
                data={
                    "from_candidate_id": old_updated.id,
                    "to_candidate_id": new_updated.id,
                },
            )
            return new_updated

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def _validate_event(self, doc: object, expected_seq: int, line_label: str) -> dict:
        if not isinstance(doc, dict):
            raise StoreError("store_corrupt", f"{line_label}: event must be a JSON object")
        if doc.get("schema") != EVENTS_SCHEMA:
            raise StoreError("store_corrupt", f"{line_label}: unexpected event schema")
        if doc.get("schema_version") != EVENTS_SCHEMA_VERSION:
            raise StoreVersionError(f"{line_label}: unsupported event schema_version")
        seq = doc.get("seq")
        if isinstance(seq, bool) or seq != expected_seq:
            raise StoreError(
                "store_corrupt",
                f"{line_label}: event seq {seq!r} is not contiguous (expected {expected_seq})",
            )
        if not isinstance(doc.get("event_type"), str) or not doc["event_type"]:
            raise StoreError("store_corrupt", f"{line_label}: event_type must be non-empty")
        data = doc.get("data", {})
        if not isinstance(data, dict):
            raise StoreError("store_corrupt", f"{line_label}: event data must be an object")
        return doc

    def _load_events(self, *, repair: bool = True) -> list[dict]:
        path = self.events_path
        if not path.is_file():
            return []
        data = path.read_bytes()
        if not data:
            return []
        segments = data.split(b"\n")
        trailing_empty = data.endswith(b"\n")
        if trailing_empty:
            segments = segments[:-1]
        events: list[dict] = []
        drop_index: int | None = None
        for index, raw in enumerate(segments):
            is_last = index == len(segments) - 1
            label = f"events.jsonl:{index + 1}"
            try:
                text = raw.decode("utf-8")
                doc = json.loads(text)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if is_last and not trailing_empty:
                    drop_index = index
                    break
                raise StoreError("store_corrupt", f"{label}: invalid JSON: {exc}") from exc
            events.append(self._validate_event(doc, len(events) + 1, label))
        if drop_index is not None:
            logger.warning(
                "Dropping trailing corrupt event line in %s (index %d)",
                path,
                drop_index,
            )
            if repair:
                prefix = (
                    b"\n".join(segments[:drop_index]) + b"\n"
                    if drop_index > 0
                    else b""
                )
                _atomic_write_bytes(path, prefix)
        elif repair and not trailing_empty:
            _atomic_write_bytes(path, data + b"\n")
        return events

    def read_events(self) -> list[dict]:
        with self._lock:
            return self._load_events(repair=True)

    def append_event(
        self,
        event_type: str,
        *,
        candidate_id: str | None = None,
        data: dict | None = None,
    ) -> dict:
        if not isinstance(event_type, str) or not event_type.strip():
            raise StoreError("invalid_event", "event_type must be a non-empty string")
        with self._lock:
            events = self._load_events(repair=True)
            seq = len(events) + 1
            payload = {
                "schema": EVENTS_SCHEMA,
                "schema_version": EVENTS_SCHEMA_VERSION,
                "seq": seq,
                "timestamp": self.now_iso(),
                "event_type": event_type.strip(),
                "candidate_id": candidate_id,
                "data": dict(data or {}),
            }
            self.root.mkdir(parents=True, exist_ok=True)
            line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
            with open(self.events_path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
            return payload

    # ------------------------------------------------------------------
    # Experiences
    # ------------------------------------------------------------------
    def list_experiences(self, split: str | None = None) -> list[ExperienceRecord]:
        path = self.experiences_path
        if not path.is_file():
            return []
        records: list[ExperienceRecord] = []
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise StoreError("store_corrupt", f"experiences.jsonl unreadable: {exc}") from exc
        for lineno, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise StoreError(
                    "store_corrupt", f"experiences.jsonl:{lineno}: invalid JSON: {exc}"
                ) from exc
            if isinstance(payload, dict) and "schema_version" in payload:
                version = payload["schema_version"]
                if isinstance(version, bool) or version != EXPERIENCE_SCHEMA_VERSION:
                    raise StoreVersionError(
                        f"experiences.jsonl:{lineno}: unsupported schema_version {version!r}"
                    )
            elif isinstance(payload, dict):
                raise StoreVersionError(
                    f"experiences.jsonl:{lineno}: missing schema_version"
                )
            try:
                record = ExperienceRecord.from_dict(payload)
            except PlaybookValidationError as exc:
                raise StoreError(
                    "store_corrupt", f"experiences.jsonl:{lineno}: {exc}"
                ) from exc
            records.append(record)
        if split is not None:
            records = [record for record in records if record.split == split]
        return records

    def upsert_experiences(
        self, records: Iterable[ExperienceRecord]
    ) -> tuple[int, int]:
        """Merge experiences by id/signature; returns (added, merged)."""
        with self._lock:
            existing = self.list_experiences()
            by_id: dict[str, ExperienceRecord] = {record.id: record for record in existing}
            added = 0
            merged = 0
            for incoming in records:
                if incoming.schema_version != EXPERIENCE_SCHEMA_VERSION:
                    raise StoreVersionError(
                        f"experience {incoming.id}: unsupported schema_version"
                    )
                if not incoming.id or not incoming.signature:
                    raise StoreError("invalid_experience", "experience requires id and signature")
                current = by_id.get(incoming.id)
                if current is None:
                    by_id[incoming.id] = incoming
                    added += 1
                    continue
                task_ids = tuple(
                    dict.fromkeys((*current.task_ids, *incoming.task_ids))
                )[:MAX_TASK_IDS_PER_EXPERIENCE]
                run_ids = tuple(
                    dict.fromkeys((*current.run_ids, *incoming.run_ids))
                )[:MAX_RUN_IDS_PER_EXPERIENCE]
                evidence: list[dict] = [dict(item) for item in current.evidence]
                seen_evidence = {
                    json.dumps(item, sort_keys=True, ensure_ascii=False)
                    for item in evidence
                }
                for item in incoming.evidence:
                    key = json.dumps(item, sort_keys=True, ensure_ascii=False)
                    if key in seen_evidence:
                        continue
                    evidence.append(dict(item))
                    seen_evidence.add(key)
                    if len(evidence) >= MAX_EVIDENCE_PER_EXPERIENCE:
                        break
                merged_record = current.__class__(
                    **{
                        **current.to_dict(),
                        "evidence": tuple(evidence[:MAX_EVIDENCE_PER_EXPERIENCE]),
                        "task_ids": task_ids,
                        "run_ids": run_ids,
                        "occurrences": current.occurrences + incoming.occurrences,
                        "last_seen_at": max(
                            current.last_seen_at, incoming.last_seen_at
                        ),
                        "first_seen_at": min(
                            x for x in (current.first_seen_at, incoming.first_seen_at) if x
                        )
                        if (current.first_seen_at or incoming.first_seen_at)
                        else "",
                        "summary": current.summary or incoming.summary,
                        "source": current.source or incoming.source,
                    }
                )
                by_id[incoming.id] = merged_record
                merged += 1
            lines = [
                json.dumps(by_id[key].to_dict(), ensure_ascii=False, sort_keys=True)
                for key in sorted(by_id)
            ]
            text = "".join(line + "\n" for line in lines)
            self.root.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(self.experiences_path, text)
            return added, merged

    # ------------------------------------------------------------------
    # Reports
    # ------------------------------------------------------------------
    def write_run_report(
        self,
        run_id: str,
        report: dict,
        markdown: str,
    ) -> tuple[Path, Path]:
        safe = _validate_segment(run_id, "run_id")
        payload = {"schema_version": REPORT_SCHEMA_VERSION, **dict(report)}
        run_dir = self.runs_dir / safe
        run_dir.mkdir(parents=True, exist_ok=True)
        json_path = run_dir / "report.json"
        md_path = run_dir / "report.md"
        _atomic_write_json(json_path, payload)
        _atomic_write_text(md_path, markdown)
        return json_path, md_path
