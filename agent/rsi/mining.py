"""Mine bounded, redacted experience records from benchmark traces/results."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from agent.rsi.model import (
    EXPERIENCE_SCHEMA_VERSION,
    ExperienceRecord,
    sha256_text,
)

logger = logging.getLogger("asterwynd.rsi.mining")

MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_DEPTH = 4
MAX_SUMMARY_CHARS = 300
MAX_EXCERPT_CHARS = 200
MAX_RECORDS_PER_TASK = 3

_FAILURE_PRIORITY_ORDER: tuple[str, ...] = (
    "permission_denied",
    "timeout",
    "llm_error",
    "tool_error",
    "test_failure",
    "verification_failure",
    "model_failure",
    "iteration_limit",
    "scope_violation",
    "no_change",
    "environment_error",
    "unknown_failure",
)
_PRIORITY_INDEX = {mode: index for index, mode in enumerate(_FAILURE_PRIORITY_ORDER)}

_REDACTION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (
        re.compile(r"(?i)authorization\s*:\s*bearer\s+\S+"),
        "Authorization: Bearer [REDACTED]",
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
    (
        re.compile(r"(?i)\b[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)\b\s*[:=]\s*\S+"),
        "[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+"),
        "[REDACTED]",
    ),
)


@dataclass(frozen=True)
class MiningBatch:
    records: tuple[ExperienceRecord, ...]
    files_scanned: int
    skipped: tuple[str, ...]


def _now_iso(time_source: Callable[[], datetime] | None = None) -> str:
    source = time_source or (lambda: datetime.now(timezone.utc))
    value = source()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def redact_secrets(text: str) -> str:
    """Redact common secret shapes; callers truncate *after* redaction."""
    result = str(text)
    for pattern, replacement in _REDACTION_RULES:
        result = pattern.sub(replacement, result)
    return result


def _bounded(text: str, limit: int) -> str:
    redacted = redact_secrets(text)
    return redacted[:limit]


def classify_result_reason(status: str | None, reason: str | None) -> tuple[str, str, str] | None:
    """Map a benchmark result status/reason to (failure_mode, subject, outcome)."""
    status_norm = str(status or "").strip().lower()
    reason_norm = str(reason or "").strip()
    if status_norm in {"passed", "unsupported", "replayed"}:
        return None
    if status_norm == "passed_with_warnings":
        if not reason_norm:
            return None
        outcome = "warning"
    elif status_norm in {"failed", "error"}:
        outcome = "failed"
    else:
        if not reason_norm:
            return None
        outcome = "failed"
    reason_lower = reason_norm.lower()
    mapping: dict[str, tuple[str, str]] = {
        "test_failure": ("verification_failure", "test_failure"),
        "test_timeout": ("timeout", "test_timeout"),
        "timeout": ("timeout", "timeout"),
        "max_iterations": ("iteration_limit", "max_iterations"),
        "no_change": ("no_change", "no_change"),
        "out_of_scope_change": ("scope_violation", "out_of_scope_change"),
        "edit_validation": ("tool_error", "edit_validation"),
        "tool_error": ("tool_error", "tool_error"),
        "model_failure": ("model_failure", "model_failure"),
        "docker_unavailable": ("environment_error", "docker_unavailable"),
        "docker_runtime_error": ("environment_error", "docker_runtime_error"),
        "setup_error": ("environment_error", "setup_error"),
        "approval_unavailable": ("permission_denied", "approval_unavailable"),
    }
    if reason_lower in mapping:
        mode, subject = mapping[reason_lower]
    elif not reason_lower:
        mode, subject = "unknown_failure", "-"
    else:
        mode, subject = (
            "unknown_failure",
            _bounded(redact_secrets(reason_norm).lower(), 80),
        )
    return mode, _bounded(subject, 80), outcome


def _classify_tool_failure(data: dict, *, task_id: str) -> tuple[str, str, str, dict, str]:
    tool_name = _bounded(str(data.get("tool_name") or "").strip(), 80)
    status = _bounded(str(data.get("status") or "error").strip(), 40)
    error_type = _bounded(str(data.get("error_type") or "").strip(), 80)
    error_lower = error_type.lower()
    status_lower = status.lower()
    observation = str(data.get("observation") or "")
    obs_prefix = observation.lstrip().lower()[:120]
    permission_errors = {
        "permission_denied",
        "approval_denied",
        "approval_unavailable",
    }
    # error_type is authoritative; observation text is only a prefix fallback
    # when error_type is absent.
    if error_lower:
        if error_lower in permission_errors:
            mode = "permission_denied"
        elif error_lower == "timeout":
            mode = "timeout"
        else:
            mode = "tool_error"
    else:
        if (
            status_lower in {"denied", "permission_denied"}
            or obs_prefix.startswith("permission denied")
            or obs_prefix.startswith("error: permission denied")
        ):
            mode = "permission_denied"
        elif (
            status_lower == "timeout"
            or obs_prefix.startswith("timeout")
            or obs_prefix.startswith("error: timeout")
        ):
            mode = "timeout"
        else:
            mode = "tool_error"
    subject = _bounded(tool_name or error_type or "tool", 80)
    excerpt = _bounded(observation, MAX_EXCERPT_CHARS)
    detail = error_type or status
    summary = _bounded(
        f"Tool '{tool_name or 'tool'}' failed ({detail}) during task '{task_id}'.",
        MAX_SUMMARY_CHARS,
    )
    evidence: dict = {
        "kind": "tool_result",
        "tool": tool_name or "tool",
        "status": status,
    }
    if error_type:
        evidence["error_type"] = error_type
    if excerpt:
        evidence["excerpt"] = excerpt
    return mode, subject, summary, evidence, excerpt


def _trace_candidates(
    trace: dict,
    *,
    task_id: str,
    run_id: str,
) -> list[tuple[str, str, str, dict]]:
    candidates: list[tuple[str, str, str, dict]] = []
    steps = trace.get("steps")
    if not isinstance(steps, list):
        return candidates
    for step in steps:
        if not isinstance(step, dict):
            continue
        step_type = step.get("type")
        data = step.get("data")
        if not isinstance(data, dict):
            continue
        if step_type == "tool_result" and str(data.get("status") or "") != "ok":
            mode, subject, summary, evidence, _ = _classify_tool_failure(
                data, task_id=task_id
            )
            candidates.append((mode, subject, summary, evidence))
        elif step_type == "llm_error":
            error_type = _bounded(str(data.get("error_type") or "llm"), 80)
            message = str(data.get("message") or data.get("detail") or "")
            excerpt = _bounded(message, MAX_EXCERPT_CHARS)
            summary = _bounded(
                f"LLM call failed ({error_type}) during task '{task_id}'.",
                MAX_SUMMARY_CHARS,
            )
            evidence = {"kind": "llm_error", "error_type": error_type}
            if excerpt:
                evidence["excerpt"] = excerpt
            candidates.append(("llm_error", error_type, summary, evidence))
        elif step_type == "test":
            exit_code = data.get("exit_code")
            if exit_code is None or exit_code == 0:
                continue
            command = _bounded(str(data.get("command") or "test_command"), 200)
            excerpt = _bounded(str(data.get("output") or ""), MAX_EXCERPT_CHARS)
            summary = _bounded(
                f"Validation command exited with {exit_code} during task '{task_id}'.",
                MAX_SUMMARY_CHARS,
            )
            evidence = {
                "kind": "test",
                "command": command,
                "exit_code": exit_code,
            }
            if excerpt:
                evidence["excerpt"] = excerpt
            candidates.append(("test_failure", "test_command", summary, evidence))
    return candidates


def _select_candidates(
    candidates: list[tuple[str, str, str, dict]]
) -> list[tuple[str, str, str, dict]]:
    deduped: list[tuple[str, str, str, dict]] = []
    seen: set[tuple[str, str]] = set()
    for item in candidates:
        key = (item[0], item[1])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    deduped.sort(
        key=lambda item: (
            _PRIORITY_INDEX.get(item[0], len(_FAILURE_PRIORITY_ORDER)),
            item[1],
        )
    )
    return deduped[:MAX_RECORDS_PER_TASK]


def _iter_artifact_groups(
    paths: Iterable[str | Path],
) -> tuple[dict[Path, dict[str, Path]], list[str]]:
    groups: dict[Path, dict[str, Path]] = {}
    skipped: list[str] = []

    def register(file_path: Path, filename: str) -> None:
        parent = file_path.parent
        slot = groups.setdefault(parent, {})
        key = "result" if filename == "result.json" else "trace"
        slot.setdefault(key, file_path)

    def walk(directory: Path, depth: int) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError as exc:
            skipped.append(f"{directory}: cannot scan: {exc}")
            return
        for entry in entries:
            path = Path(entry.path)
            try:
                if entry.is_symlink():
                    skipped.append(f"{path}: symlink skipped")
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if depth >= MAX_DEPTH:
                        skipped.append(f"{path}: depth limit {MAX_DEPTH} skipped")
                        continue
                    walk(path, depth + 1)
                elif entry.is_file(follow_symlinks=False) and entry.name in {
                    "trace.json",
                    "result.json",
                }:
                    register(path, entry.name)
            except OSError as exc:
                skipped.append(f"{path}: {exc}")

    for raw in paths:
        root = Path(raw).expanduser()
        try:
            is_symlink = root.is_symlink()
        except OSError:
            is_symlink = False
        if is_symlink:
            skipped.append(f"{root}: symlink skipped")
            continue
        if not root.exists():
            skipped.append(f"{root}: path not found")
            continue
        if root.is_file():
            name = root.name if root.name in {"trace.json", "result.json"} else "trace.json"
            register(root, name)
        elif root.is_dir():
            walk(root, 0)
        else:
            skipped.append(f"{root}: unsupported path")
    return groups, skipped


def _load_json_artifact(
    path: Path, *, files_scanned: list[int], skipped: list[str]
) -> dict | None:
    files_scanned[0] += 1
    try:
        size = path.stat().st_size
    except OSError as exc:
        skipped.append(f"{path}: stat failed: {exc}")
        return None
    if size > MAX_ARTIFACT_BYTES:
        skipped.append(
            f"{path}: size {size} exceeds {MAX_ARTIFACT_BYTES} bytes; skipped"
        )
        return None
    try:
        text = path.read_text(encoding="utf-8")
        payload = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        skipped.append(f"{path}: invalid JSON: {exc}")
        return None
    if not isinstance(payload, dict):
        skipped.append(f"{path}: JSON root must be an object")
        return None
    return payload


def _sanitize_evidence(value, *, limit: int = MAX_EXCERPT_CHARS):
    if isinstance(value, str):
        return _bounded(value, limit)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {
            str(key): _sanitize_evidence(item, limit=limit)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_evidence(item, limit=limit) for item in value]
    return _bounded(str(value), limit)


def _make_record(
    *,
    split: str,
    mode: str,
    subject: str,
    outcome: str,
    summary: str,
    evidence: dict,
    task_id: str,
    run_id: str,
    source: str,
    timestamp: str,
) -> ExperienceRecord:
    safe_subject = _bounded(subject, 80)
    safe_evidence = _sanitize_evidence(evidence)
    signature = sha256_text(f"{split}\0{mode}\0{safe_subject}")
    record_id = f"exp-{signature[:12]}"
    return ExperienceRecord(
        schema_version=EXPERIENCE_SCHEMA_VERSION,
        id=record_id,
        signature=signature,
        failure_mode=mode,
        subject=safe_subject,
        outcome=outcome,
        summary=_bounded(summary, MAX_SUMMARY_CHARS),
        evidence=(safe_evidence,),
        task_ids=(task_id,) if task_id else (),
        run_ids=(run_id,) if run_id else (),
        source=source,
        split=split,
        occurrences=1,
        first_seen_at=timestamp,
        last_seen_at=timestamp,
    )


def mine_paths(
    paths: Iterable[str | Path],
    *,
    split: str = "train",
    time_source: Callable[[], datetime] | None = None,
) -> MiningBatch:
    groups, skipped = _iter_artifact_groups(paths)
    files_scanned = [0]
    records: list[ExperienceRecord] = []
    timestamp = _now_iso(time_source)
    for parent in sorted(groups, key=lambda p: p.as_posix()):
        group = groups[parent]
        trace = None
        result = None
        trace_path = group.get("trace")
        result_path = group.get("result")
        if trace_path is not None:
            trace = _load_json_artifact(
                trace_path, files_scanned=files_scanned, skipped=skipped
            )
        if result_path is not None:
            result = _load_json_artifact(
                result_path, files_scanned=files_scanned, skipped=skipped
            )
        if trace is None and result is None:
            continue
        task_id = ""
        if isinstance(result, dict):
            task_id = str(result.get("task_id") or "")
        if not task_id and isinstance(trace, dict):
            task_id = str(trace.get("task_id") or "")
        if not task_id:
            task_id = parent.name or "unknown-task"
        run_id = ""
        if isinstance(trace, dict):
            run_id = str(trace.get("run_id") or "")
        if not run_id and isinstance(result, dict):
            run_id = str(result.get("agent_run_id") or "")
        source_path = trace_path or result_path or parent
        source = f"{source_path.parent.name}/{source_path.name}"

        candidates: list[tuple[str, str, str, dict]] = []
        outcome = "failed"
        if isinstance(trace, dict):
            candidates.extend(
                _trace_candidates(trace, task_id=task_id, run_id=run_id)
            )
        if isinstance(result, dict):
            status = str(result.get("status") or "")
            reason = result.get("reason")
            status_for_classify = status or ("failed" if reason else "")
            classified = classify_result_reason(status_for_classify, reason)
            if classified is not None:
                mode, subject, result_outcome = classified
                outcome = result_outcome
                summary = _bounded(
                    f"Task '{task_id}' finished with status '{status or 'error'}'"
                    f" (reason={reason or 'unknown'}).",
                    MAX_SUMMARY_CHARS,
                )
                evidence = {
                    "kind": "result",
                    "status": _bounded(status, 40),
                    "reason": _bounded(str(reason or ""), 200),
                }
                candidates.append((mode, subject, summary, evidence))

        for mode, subject, summary, evidence in _select_candidates(candidates):
            records.append(
                _make_record(
                    split=split,
                    mode=mode,
                    subject=subject,
                    outcome=outcome,
                    summary=summary,
                    evidence=evidence,
                    task_id=task_id,
                    run_id=run_id,
                    source=source,
                    timestamp=timestamp,
                )
            )
    return MiningBatch(
        records=tuple(records),
        files_scanned=files_scanned[0],
        skipped=tuple(skipped),
    )


def mine_path(
    path: str | Path,
    *,
    split: str = "train",
    time_source: Callable[[], datetime] | None = None,
) -> MiningBatch:
    return mine_paths([path], split=split, time_source=time_source)
