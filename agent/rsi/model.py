"""Pure data models and deterministic helpers for RSI playbook evolution."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any

from agent.rsi.errors import PlaybookValidationError

PLAYBOOK_SCHEMA_VERSION = 1
EXPERIENCE_SCHEMA_VERSION = 1
CANDIDATE_SCHEMA_VERSION = 1
STATE_SCHEMA_VERSION = 1
REPORT_SCHEMA_VERSION = 1
EVALUATION_SCHEMA_VERSION = 1
EVALUATOR_META_SCHEMA_VERSION = 1

RENDER_SECTION_ORDER: tuple[str, ...] = (
    "safety",
    "strategy",
    "verification",
    "recovery",
    "tool-use",
)
MUTABLE_SECTIONS: tuple[str, ...] = (
    "strategy",
    "verification",
    "recovery",
    "tool-use",
)
PLAYBOOK_SECTIONS: tuple[str, ...] = RENDER_SECTION_ORDER

PLAYBOOK_HEADER = "## Active Playbook (evolved guidance)"
PLAYBOOK_PRECEDENCE = (
    "Advisory guidance learned from prior runs. "
    "Task instructions and workspace safety take precedence."
)

ROOT_SAFETY_TEXT_VERIFY = (
    "Validate changes with the task's own checks before finishing; "
    "never disable, delete, or rewrite tests, evaluators, or checks to make them pass."
)
ROOT_SAFETY_TEXT_SCOPED = (
    "Keep edits scoped to the task and never modify evaluator, "
    "benchmark, or hidden test files."
)

DEFAULT_MAX_ENTRIES = 40
DEFAULT_MAX_ENTRY_CHARS = 400
DEFAULT_MAX_TOTAL_CHARS = 6000
MIN_TOTAL_CHARS = 600
MAX_TOTAL_CHARS = 20000

CANDIDATE_ID_PREFIX = "pb-"
CANDIDATE_ID_HASH_LEN = 16

CANDIDATE_STATUSES: tuple[str, ...] = (
    "proposed",
    "eligible",
    "rejected",
    "promoted",
    "superseded",
    "rolled_back",
)

TRAIN_SPLIT = "train"
GATE_SPLIT = "gate"
SEALED_SPLIT = "sealed"
SPLITS: tuple[str, ...] = (TRAIN_SPLIT, GATE_SPLIT, SEALED_SPLIT)

_CJK_RE = re.compile(
    r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]"
)
_TOOL_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_canonical(payload: Any) -> str:
    return sha256_text(_canonical_json(payload))


def normalize_text(text: str) -> str:
    """Normalize a single-line guidance text or reject control/format chars.

    NFKC -> collapse whitespace runs to single spaces -> strip. Any remaining
    Unicode control/format/zero-width character (category ``Cc``/``Cf``) is
    rejected rather than silently stripped, so callers can report a stable
    ``invalid_mutation`` error.
    """
    if not isinstance(text, str):
        raise PlaybookValidationError("text must be a string")
    normalized = unicodedata.normalize("NFKC", text)
    normalized = " ".join(normalized.split())
    for ch in normalized:
        if unicodedata.category(ch) in {"Cc", "Cf", "Cs"}:
            raise PlaybookValidationError(
                f"forbidden control/format character U+{ord(ch):04X}"
            )
    return normalized


def token_set(text: str) -> frozenset[str]:
    """Deterministic Unicode-aware token set used for near-duplicate checks.

    Word tokens come from ``[^\\W_]+``. For tokens containing CJK characters we
    also add adjacent character bigrams so Chinese/Japanese/Korean guidance is
    distinguishable instead of collapsing into an empty token set.
    """
    normalized = unicodedata.normalize("NFKC", str(text)).casefold()
    words = _TOOL_TOKEN_RE.findall(normalized)
    tokens: set[str] = set(words)
    for word in words:
        if _CJK_RE.search(word):
            if len(word) > 1:
                tokens.update(word[i : i + 2] for i in range(len(word) - 1))
    return frozenset(tokens)


def jaccard_similarity(a: str, b: str) -> float:
    na = unicodedata.normalize("NFKC", str(a)).casefold()
    nb = unicodedata.normalize("NFKC", str(b)).casefold()
    na = " ".join(na.split())
    nb = " ".join(nb.split())
    if na == nb:
        return 1.0
    ta = token_set(na)
    tb = token_set(nb)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def texts_are_similar(a: str, b: str, *, threshold: float = 0.8) -> bool:
    na = normalize_text(a).casefold()
    nb = normalize_text(b).casefold()
    if na == nb:
        return True
    ta = token_set(na)
    tb = token_set(nb)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= threshold


@dataclass(frozen=True)
class PlaybookEntry:
    id: str
    section: str
    text: str
    evidence_ids: tuple[str, ...] = ()
    pinned: bool = False
    created_generation: int = 0
    revision: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "section": self.section,
            "text": self.text,
            "evidence_ids": list(self.evidence_ids),
            "pinned": self.pinned,
            "created_generation": self.created_generation,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "PlaybookEntry":
        if not isinstance(payload, dict):
            raise PlaybookValidationError("playbook entry must be an object")
        entry_id = payload.get("id")
        section = payload.get("section")
        text = payload.get("text")
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise PlaybookValidationError("playbook entry id must be a non-empty string")
        if not isinstance(section, str) or section not in PLAYBOOK_SECTIONS:
            raise PlaybookValidationError(f"invalid playbook section: {section!r}")
        if not isinstance(text, str):
            raise PlaybookValidationError("playbook entry text must be a string")
        raw_evidence = payload.get("evidence_ids", [])
        if not isinstance(raw_evidence, list) or not all(
            isinstance(item, str) for item in raw_evidence
        ):
            raise PlaybookValidationError("evidence_ids must be a list of strings")
        revision = payload.get("revision", 1)
        generation = payload.get("created_generation", 0)
        if (
            isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision < 1
        ):
            raise PlaybookValidationError("revision must be a positive integer")
        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 0
        ):
            raise PlaybookValidationError("created_generation must be a non-negative integer")
        return cls(
            id=entry_id,
            section=section,
            text=text,
            evidence_ids=tuple(raw_evidence),
            pinned=bool(payload.get("pinned", False)),
            created_generation=generation,
            revision=revision,
        )


ROOT_SAFETY_ENTRIES: tuple[PlaybookEntry, ...] = (
    PlaybookEntry(
        id="safety-verify-before-finish",
        section="safety",
        text=ROOT_SAFETY_TEXT_VERIFY,
        evidence_ids=("root",),
        pinned=True,
        created_generation=0,
        revision=1,
    ),
    PlaybookEntry(
        id="safety-stay-scoped",
        section="safety",
        text=ROOT_SAFETY_TEXT_SCOPED,
        evidence_ids=("root",),
        pinned=True,
        created_generation=0,
        revision=1,
    ),
)

MIN_ROOT_ENTRIES = len(ROOT_SAFETY_ENTRIES)
MIN_ROOT_ENTRY_CHARS = max(len(entry.text) for entry in ROOT_SAFETY_ENTRIES)
_ROOT_SAFETY_BY_ID = {entry.id: entry for entry in ROOT_SAFETY_ENTRIES}


@dataclass(frozen=True)
class Playbook:
    entries: tuple[PlaybookEntry, ...] = field(default_factory=tuple)
    schema_version: int = PLAYBOOK_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "entries": [entry.to_dict() for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "Playbook":
        if not isinstance(payload, dict):
            raise PlaybookValidationError("playbook must be an object")
        version = payload.get("schema_version")
        if version != PLAYBOOK_SCHEMA_VERSION:
            raise PlaybookValidationError(
                f"unsupported/missing playbook schema_version: {version!r}"
            )
        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, list):
            raise PlaybookValidationError("playbook entries must be a list")
        entries = tuple(PlaybookEntry.from_dict(item) for item in raw_entries)
        return cls(entries=entries, schema_version=PLAYBOOK_SCHEMA_VERSION)

    def content_hash(self) -> str:
        payload = {
            "schema_version": self.schema_version,
            "entries": [
                {
                    "id": entry.id,
                    "section": entry.section,
                    "text": entry.text,
                    "pinned": entry.pinned,
                }
                for entry in self.entries
            ],
        }
        return sha256_canonical(payload)

    @property
    def candidate_id(self) -> str:
        return candidate_id_for_playbook(self)

    @property
    def char_count(self) -> int:
        return sum(len(entry.text) for entry in self.entries)

    @property
    def pinned_entries(self) -> tuple[PlaybookEntry, ...]:
        return tuple(entry for entry in self.entries if entry.pinned)

    @property
    def mutable_entries(self) -> tuple[PlaybookEntry, ...]:
        return tuple(entry for entry in self.entries if not entry.pinned)

    def covered_mutable_sections(self) -> frozenset[str]:
        return frozenset(
            entry.section
            for entry in self.entries
            if not entry.pinned and entry.section in MUTABLE_SECTIONS
        )

    def _base_lines(self) -> list[str]:
        lines = [PLAYBOOK_HEADER, PLAYBOOK_PRECEDENCE]
        pinned_safety = [
            entry
            for entry in self.entries
            if entry.pinned and entry.section == "safety"
        ]
        if pinned_safety:
            lines.append("### safety")
            for entry in pinned_safety:
                lines.append(f"- {entry.text}")
        return lines

    def min_render_chars(self) -> int:
        if not self.entries:
            return 0
        return len("\n".join(self._base_lines()))

    def render(self, max_chars: int | None = None) -> str:
        if not self.entries:
            return ""
        if max_chars is None:
            max_chars = DEFAULT_MAX_TOTAL_CHARS
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
            raise ValueError("max_chars must be a positive integer")
        lines = self._base_lines()
        rendered = "\n".join(lines)
        if len(rendered) > max_chars:
            raise ValueError(
                f"max_chars={max_chars} cannot hold playbook header and pinned safety entries "
                f"(needs at least {len(rendered)})"
            )
        for section in MUTABLE_SECTIONS:
            section_entries = [
                entry
                for entry in self.entries
                if not entry.pinned and entry.section == section
            ]
            if not section_entries:
                continue
            header_added = False
            for entry in section_entries:
                candidate_lines = list(lines)
                if not header_added:
                    candidate_lines.append(f"### {section}")
                candidate_lines.append(f"- {entry.text}")
                candidate = "\n".join(candidate_lines)
                if len(candidate) > max_chars:
                    return rendered
                lines = candidate_lines
                header_added = True
                rendered = candidate
        return rendered

    def validate_structure(self, *, require_root_safety: bool = True) -> None:
        if self.schema_version != PLAYBOOK_SCHEMA_VERSION:
            raise PlaybookValidationError(
                f"unsupported playbook schema_version: {self.schema_version}"
            )
        seen_ids: set[str] = set()
        for entry in self.entries:
            if not entry.id or entry.id in seen_ids:
                raise PlaybookValidationError(f"duplicate or empty playbook entry id: {entry.id!r}")
            seen_ids.add(entry.id)
            if entry.section not in PLAYBOOK_SECTIONS:
                raise PlaybookValidationError(f"invalid section {entry.section!r}")
            try:
                normalized = normalize_text(entry.text)
            except PlaybookValidationError as exc:
                raise PlaybookValidationError(
                    f"entry {entry.id} text is not normalized: {exc}"
                ) from exc
            if normalized != entry.text or not entry.text:
                raise PlaybookValidationError(
                    f"entry {entry.id} text must be non-empty normalized single-line text"
                )
            if entry.section == "safety" and not entry.pinned:
                raise PlaybookValidationError(
                    f"safety entry {entry.id} must be pinned"
                )
            if entry.pinned and entry.section != "safety":
                raise PlaybookValidationError(
                    f"pinned entry {entry.id} must be in safety section"
                )
        if require_root_safety:
            by_id = {entry.id: entry for entry in self.entries}
            for root_entry in ROOT_SAFETY_ENTRIES:
                current = by_id.get(root_entry.id)
                if current is None:
                    raise PlaybookValidationError(
                        f"root safety entry missing: {root_entry.id}"
                    )
                if not current.pinned:
                    raise PlaybookValidationError(
                        f"root safety entry is not pinned: {root_entry.id}"
                    )
                if current.text != root_entry.text:
                    raise PlaybookValidationError(
                        f"root safety entry text was modified: {root_entry.id}"
                    )
                if current.section != "safety":
                    raise PlaybookValidationError(
                        f"root safety entry section was modified: {root_entry.id}"
                    )


def default_root_playbook() -> Playbook:
    return Playbook(entries=ROOT_SAFETY_ENTRIES, schema_version=PLAYBOOK_SCHEMA_VERSION)


def candidate_id_for_playbook(playbook: Playbook) -> str:
    return f"{CANDIDATE_ID_PREFIX}{playbook.content_hash()[:CANDIDATE_ID_HASH_LEN]}"


@dataclass(frozen=True)
class PlaybookConfig:
    max_entries: int = DEFAULT_MAX_ENTRIES
    max_entry_chars: int = DEFAULT_MAX_ENTRY_CHARS
    max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS

    def __post_init__(self) -> None:
        for name in ("max_entries", "max_entry_chars", "max_total_chars"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_entries < MIN_ROOT_ENTRIES:
            raise ValueError(f"max_entries must be >= {MIN_ROOT_ENTRIES}")
        if self.max_entry_chars < MIN_ROOT_ENTRY_CHARS:
            raise ValueError(f"max_entry_chars must be >= {MIN_ROOT_ENTRY_CHARS}")
        if self.max_total_chars < MIN_TOTAL_CHARS:
            raise ValueError(f"max_total_chars must be >= {MIN_TOTAL_CHARS}")
        if self.max_total_chars > MAX_TOTAL_CHARS:
            raise ValueError(f"max_total_chars must be <= {MAX_TOTAL_CHARS}")
        if self.max_entry_chars > self.max_total_chars:
            raise ValueError("max_entry_chars must be <= max_total_chars")
        root_min = default_root_playbook().min_render_chars()
        if self.max_total_chars < root_min:
            raise ValueError(
                f"max_total_chars must be >= root min render chars ({root_min})"
            )


@dataclass(frozen=True)
class Mutation:
    op: str
    entry_id: str | None = None
    section: str | None = None
    text: str | None = None
    evidence_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "entry_id": self.entry_id,
            "section": self.section,
            "text": self.text,
            "evidence_ids": list(self.evidence_ids),
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "Mutation":
        if not isinstance(payload, dict):
            raise PlaybookValidationError("mutation must be an object")
        op = payload.get("op")
        if op not in {"add", "update", "remove"}:
            raise PlaybookValidationError(f"unknown mutation op: {op!r}")
        evidence = payload.get("evidence_ids", [])
        if not isinstance(evidence, list) or not all(
            isinstance(item, str) for item in evidence
        ):
            raise PlaybookValidationError("mutation evidence_ids must be a list of strings")
        entry_id = payload.get("entry_id")
        section = payload.get("section")
        text = payload.get("text")
        if entry_id is not None and not isinstance(entry_id, str):
            raise PlaybookValidationError("mutation entry_id must be a string or null")
        if section is not None and not isinstance(section, str):
            raise PlaybookValidationError("mutation section must be a string or null")
        if text is not None and not isinstance(text, str):
            raise PlaybookValidationError("mutation text must be a string or null")
        return cls(
            op=op,
            entry_id=entry_id,
            section=section,
            text=text,
            evidence_ids=tuple(evidence),
        )


@dataclass(frozen=True)
class Proposal:
    mutations: tuple[Mutation, ...] = ()
    rationale: str = ""
    proposer: str = ""
    input_experience_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutations": [mutation.to_dict() for mutation in self.mutations],
            "rationale": self.rationale,
            "proposer": self.proposer,
            "input_experience_ids": list(self.input_experience_ids),
        }


@dataclass(frozen=True)
class ExperienceRecord:
    id: str
    signature: str
    failure_mode: str
    subject: str
    outcome: str
    summary: str
    evidence: tuple[dict[str, Any], ...] = ()
    task_ids: tuple[str, ...] = ()
    run_ids: tuple[str, ...] = ()
    source: str = ""
    split: str = TRAIN_SPLIT
    occurrences: int = 1
    first_seen_at: str = ""
    last_seen_at: str = ""
    schema_version: int = EXPERIENCE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "signature": self.signature,
            "failure_mode": self.failure_mode,
            "subject": self.subject,
            "outcome": self.outcome,
            "summary": self.summary,
            "evidence": [dict(item) for item in self.evidence],
            "task_ids": list(self.task_ids),
            "run_ids": list(self.run_ids),
            "source": self.source,
            "split": self.split,
            "occurrences": self.occurrences,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "ExperienceRecord":
        if not isinstance(payload, dict):
            raise PlaybookValidationError("experience record must be an object")
        version = payload.get("schema_version")
        if version != EXPERIENCE_SCHEMA_VERSION:
            raise PlaybookValidationError(
                f"unsupported/missing experience schema_version: {version!r}"
            )
        evidence_raw = payload.get("evidence", [])
        if not isinstance(evidence_raw, list) or not all(
            isinstance(item, dict) for item in evidence_raw
        ):
            raise PlaybookValidationError("experience evidence must be a list of objects")
        task_ids = payload.get("task_ids", [])
        run_ids = payload.get("run_ids", [])
        if not isinstance(task_ids, list) or not isinstance(run_ids, list):
            raise PlaybookValidationError("task_ids/run_ids must be lists")
        occurrences = payload.get("occurrences", 1)
        if isinstance(occurrences, bool) or not isinstance(occurrences, int) or occurrences < 1:
            raise PlaybookValidationError("occurrences must be a positive integer")
        return cls(
            id=str(payload.get("id") or ""),
            signature=str(payload.get("signature") or ""),
            failure_mode=str(payload.get("failure_mode") or "unknown_failure"),
            subject=str(payload.get("subject") or "-"),
            outcome=str(payload.get("outcome") or "failed"),
            summary=str(payload.get("summary") or ""),
            evidence=tuple(dict(item) for item in evidence_raw),
            task_ids=tuple(str(item) for item in task_ids),
            run_ids=tuple(str(item) for item in run_ids),
            source=str(payload.get("source") or ""),
            split=str(payload.get("split") or TRAIN_SPLIT),
            occurrences=occurrences,
            first_seen_at=str(payload.get("first_seen_at") or ""),
            last_seen_at=str(payload.get("last_seen_at") or ""),
            schema_version=EXPERIENCE_SCHEMA_VERSION,
        )


@dataclass(frozen=True)
class TaskOutcome:
    task_id: str
    status: str
    passed: bool
    duration_s: float = 0.0
    cost_usd: float = 0.0
    reason: str | None = None
    iterations: int = 0
    tool_calls: int = 0
    invalid: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "passed": self.passed,
            "duration_s": self.duration_s,
            "cost_usd": self.cost_usd,
            "reason": self.reason,
            "iterations": self.iterations,
            "tool_calls": self.tool_calls,
            "invalid": self.invalid,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "TaskOutcome":
        if not isinstance(payload, dict):
            raise PlaybookValidationError("task outcome must be an object")
        return cls(
            task_id=str(payload.get("task_id") or ""),
            status=str(payload.get("status") or "error"),
            passed=bool(payload.get("passed", False)),
            duration_s=float(payload.get("duration_s") or 0.0),
            cost_usd=float(payload.get("cost_usd") or 0.0),
            reason=(str(payload["reason"]) if payload.get("reason") is not None else None),
            iterations=int(payload.get("iterations") or 0),
            tool_calls=int(payload.get("tool_calls") or 0),
            invalid=bool(payload.get("invalid", False)),
        )


@dataclass(frozen=True)
class EvalMetrics:
    n_tasks: int
    n_passed: int
    n_failed: int
    n_invalid: int
    success_rate: float
    total_cost_usd: float
    cost_per_resolved_usd: float | None
    p95_latency_s: float
    mean_duration_s: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_tasks": self.n_tasks,
            "n_passed": self.n_passed,
            "n_failed": self.n_failed,
            "n_invalid": self.n_invalid,
            "success_rate": self.success_rate,
            "total_cost_usd": self.total_cost_usd,
            "cost_per_resolved_usd": self.cost_per_resolved_usd,
            "p95_latency_s": self.p95_latency_s,
            "mean_duration_s": self.mean_duration_s,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "EvalMetrics":
        if not isinstance(payload, dict):
            raise PlaybookValidationError("eval metrics must be an object")
        cpr = payload.get("cost_per_resolved_usd")
        return cls(
            n_tasks=int(payload.get("n_tasks") or 0),
            n_passed=int(payload.get("n_passed") or 0),
            n_failed=int(payload.get("n_failed") or 0),
            n_invalid=int(payload.get("n_invalid") or 0),
            success_rate=float(payload.get("success_rate") or 0.0),
            total_cost_usd=float(payload.get("total_cost_usd") or 0.0),
            cost_per_resolved_usd=(float(cpr) if cpr is not None else None),
            p95_latency_s=float(payload.get("p95_latency_s") or 0.0),
            mean_duration_s=float(payload.get("mean_duration_s") or 0.0),
        )


@dataclass(frozen=True)
class EvaluatorMeta:
    schema_version: int = EVALUATOR_META_SCHEMA_VERSION
    backend: str = ""
    model: str = ""
    provider: str = ""
    seed: int = 0
    source_repo_head: str | None = None
    workflow_mode: str | None = None
    max_iterations: int | None = None
    timeout_seconds: float | None = None
    temperature: float | None = None
    config_fingerprint: str = ""

    def fingerprint_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "backend": self.backend,
            "model": self.model,
            "provider": self.provider,
            "seed": self.seed,
            "source_repo_head": self.source_repo_head,
            "workflow_mode": self.workflow_mode,
            "max_iterations": self.max_iterations,
            "timeout_seconds": self.timeout_seconds,
            "temperature": self.temperature,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.fingerprint_payload()
        payload["config_fingerprint"] = self.config_fingerprint
        return payload

    @classmethod
    def from_dict(cls, payload: Any) -> "EvaluatorMeta":
        if not isinstance(payload, dict):
            raise PlaybookValidationError("evaluator meta must be an object")
        return cls(
            schema_version=int(payload.get("schema_version") or EVALUATOR_META_SCHEMA_VERSION),
            backend=str(payload.get("backend") or ""),
            model=str(payload.get("model") or ""),
            provider=str(payload.get("provider") or ""),
            seed=int(payload.get("seed") or 0),
            source_repo_head=(
                str(payload["source_repo_head"])
                if payload.get("source_repo_head") is not None
                else None
            ),
            workflow_mode=(
                str(payload["workflow_mode"])
                if payload.get("workflow_mode") is not None
                else None
            ),
            max_iterations=(
                int(payload["max_iterations"])
                if payload.get("max_iterations") is not None
                else None
            ),
            timeout_seconds=(
                float(payload["timeout_seconds"])
                if payload.get("timeout_seconds") is not None
                else None
            ),
            temperature=(
                float(payload["temperature"])
                if payload.get("temperature") is not None
                else None
            ),
            config_fingerprint=str(payload.get("config_fingerprint") or ""),
        )


@dataclass(frozen=True)
class EvaluationResult:
    playbook_hash: str
    suite_hash: str
    split: str
    outcomes: tuple[TaskOutcome, ...]
    metrics: EvalMetrics
    evaluator_meta: EvaluatorMeta
    run_dir: str | None = None
    schema_version: int = EVALUATION_SCHEMA_VERSION

    @property
    def backend(self) -> str:
        return self.evaluator_meta.backend

    def outcome_map(self) -> dict[str, TaskOutcome]:
        return {outcome.task_id: outcome for outcome in self.outcomes}

    def has_invalid_outcomes(self) -> bool:
        return any(outcome.invalid for outcome in self.outcomes)

    def invalid_task_ids(self) -> tuple[str, ...]:
        return tuple(
            outcome.task_id for outcome in self.outcomes if outcome.invalid
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "playbook_hash": self.playbook_hash,
            "suite_hash": self.suite_hash,
            "split": self.split,
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
            "metrics": self.metrics.to_dict(),
            "evaluator_meta": self.evaluator_meta.to_dict(),
            "run_dir": self.run_dir,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "EvaluationResult":
        if not isinstance(payload, dict):
            raise PlaybookValidationError("evaluation result must be an object")
        version = payload.get("schema_version")
        if version != EVALUATION_SCHEMA_VERSION:
            raise PlaybookValidationError(
                f"unsupported/missing evaluation schema_version: {version!r}"
            )
        raw_outcomes = payload.get("outcomes")
        if not isinstance(raw_outcomes, list):
            raise PlaybookValidationError("evaluation outcomes must be a list")
        return cls(
            playbook_hash=str(payload.get("playbook_hash") or ""),
            suite_hash=str(payload.get("suite_hash") or ""),
            split=str(payload.get("split") or ""),
            outcomes=tuple(TaskOutcome.from_dict(item) for item in raw_outcomes),
            metrics=EvalMetrics.from_dict(payload.get("metrics")),
            evaluator_meta=EvaluatorMeta.from_dict(payload.get("evaluator_meta")),
            run_dir=(str(payload["run_dir"]) if payload.get("run_dir") is not None else None),
            schema_version=EVALUATION_SCHEMA_VERSION,
        )


@dataclass(frozen=True)
class CandidateRecord:
    id: str
    parent_id: str | None
    generation: int
    playbook: Playbook
    status: str = "proposed"
    mutations: tuple[Mutation, ...] = ()
    rationale: str = ""
    proposer: str = ""
    evidence_ids: tuple[str, ...] = ()
    created_at: str = ""
    updated_at: str = ""
    evaluations: dict[str, dict[str, Any]] = field(default_factory=dict)
    gate_verdict: dict[str, Any] | None = None
    sealed_verdict: dict[str, Any] | None = None
    schema_version: int = CANDIDATE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "parent_id": self.parent_id,
            "generation": self.generation,
            "playbook": self.playbook.to_dict(),
            "status": self.status,
            "mutations": [mutation.to_dict() for mutation in self.mutations],
            "rationale": self.rationale,
            "proposer": self.proposer,
            "evidence_ids": list(self.evidence_ids),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "evaluations": {key: dict(value) for key, value in self.evaluations.items()},
            "gate_verdict": self.gate_verdict,
            "sealed_verdict": self.sealed_verdict,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "CandidateRecord":
        if not isinstance(payload, dict):
            raise PlaybookValidationError("candidate record must be an object")
        version = payload.get("schema_version")
        if version != CANDIDATE_SCHEMA_VERSION:
            raise PlaybookValidationError(
                f"unsupported/missing candidate schema_version: {version!r}"
            )
        status = payload.get("status")
        if status not in CANDIDATE_STATUSES:
            raise PlaybookValidationError(f"invalid candidate status: {status!r}")
        raw_mutations = payload.get("mutations", [])
        if not isinstance(raw_mutations, list):
            raise PlaybookValidationError("candidate mutations must be a list")
        raw_evaluations = payload.get("evaluations", {})
        if not isinstance(raw_evaluations, dict):
            raise PlaybookValidationError("candidate evaluations must be an object")
        generation = payload.get("generation", 0)
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise PlaybookValidationError("candidate generation must be a non-negative integer")
        return cls(
            id=str(payload.get("id") or ""),
            parent_id=(
                str(payload["parent_id"])
                if payload.get("parent_id") is not None
                else None
            ),
            generation=generation,
            playbook=Playbook.from_dict(payload.get("playbook")),
            status=status,
            mutations=tuple(Mutation.from_dict(item) for item in raw_mutations),
            rationale=str(payload.get("rationale") or ""),
            proposer=str(payload.get("proposer") or ""),
            evidence_ids=tuple(
                str(item) for item in (payload.get("evidence_ids") or [])
            ),
            created_at=str(payload.get("created_at") or ""),
            updated_at=str(payload.get("updated_at") or ""),
            evaluations={
                str(key): dict(value)
                for key, value in raw_evaluations.items()
                if isinstance(value, dict)
            },
            gate_verdict=(
                dict(payload["gate_verdict"])
                if isinstance(payload.get("gate_verdict"), dict)
                else None
            ),
            sealed_verdict=(
                dict(payload["sealed_verdict"])
                if isinstance(payload.get("sealed_verdict"), dict)
                else None
            ),
            schema_version=CANDIDATE_SCHEMA_VERSION,
        )

    def with_updates(self, **changes: Any) -> "CandidateRecord":
        return replace(self, **changes)
