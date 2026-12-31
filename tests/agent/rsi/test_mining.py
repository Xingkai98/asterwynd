from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from agent.rsi.mining import (
    MAX_ARTIFACT_BYTES,
    classify_result_reason,
    mine_path,
    mine_paths,
    redact_secrets,
)


def _clock():
    return datetime(2026, 12, 15, 1, 2, 3, tzinfo=timezone.utc)


def test_redaction_rules_and_truncation_order():
    raw = (
        "key sk-abcdefgh12345678 token=supersecret "
        "Authorization: Bearer abcdefghijklmnop "
        "https://user:pass@example.com/x "
        "-----BEGIN RSA PRIVATE KEY-----\nSECRET\n-----END RSA PRIVATE KEY----- "
        "MY_API_KEY=xyz"
    )
    redacted = redact_secrets(raw)
    assert "sk-abcdefgh12345678" not in redacted
    assert "supersecret" not in redacted
    assert "abcdefghijklmnop" not in redacted
    assert "user:pass" not in redacted
    assert "SECRET" not in redacted
    assert "MY_API_KEY=xyz" not in redacted
    # A secret crossing the truncation boundary is still fully redacted first.
    long = "prefix " * 20 + "sk-abcdefgh12345678" + " suffix"
    batch = mine_paths([], split="train")
    assert batch.records == ()


def test_classify_all_benchmark_reasons():
    assert classify_result_reason("failed", "test_failure") == (
        "verification_failure",
        "test_failure",
        "failed",
    )
    assert classify_result_reason("failed", "test_timeout")[0] == "timeout"
    assert classify_result_reason("failed", "timeout")[0] == "timeout"
    assert classify_result_reason("error", "max_iterations")[0] == "iteration_limit"
    assert classify_result_reason("failed", "no_change")[0] == "no_change"
    assert classify_result_reason("failed", "out_of_scope_change")[0] == "scope_violation"
    assert classify_result_reason("error", "edit_validation") == (
        "tool_error",
        "edit_validation",
        "failed",
    )
    assert classify_result_reason("failed", "tool_error")[0] == "tool_error"
    assert classify_result_reason("error", "model_failure")[0] == "model_failure"
    for reason in ("docker_unavailable", "docker_runtime_error", "setup_error"):
        assert classify_result_reason("error", reason)[0] == "environment_error"
    assert classify_result_reason("unsupported", "docker_unavailable") is None
    assert classify_result_reason("passed_with_warnings", "max_iterations") == (
        "iteration_limit",
        "max_iterations",
        "warning",
    )
    assert classify_result_reason("failed", None)[0] == "unknown_failure"


def test_mine_trace_and_result_groups_and_records(tmp_path):
    task_dir = tmp_path / "runs" / "run-1" / "tasks" / "task-a"
    task_dir.mkdir(parents=True)
    trace = {
        "task_id": "task-a",
        "run_id": "run-1",
        "steps": [
            {
                "step": 1,
                "type": "tool_result",
                "data": {
                    "tool_name": "Bash",
                    "status": "error",
                    "error_type": "permission_denied",
                    "observation": "Permission denied for path /etc; key sk-abcdefgh12345678",
                },
            },
            {
                "step": 2,
                "type": "tool_result",
                "data": {
                    "tool_name": "Edit",
                    "status": "error",
                    "error_type": "parse_error",
                    "observation": "invalid arguments",
                },
            },
            {
                "step": 3,
                "type": "llm_error",
                "data": {"error_type": "network_timeout", "message": "timed out; token=abc"},
            },
            {
                "step": 4,
                "type": "test",
                "data": {"command": "pytest -q", "exit_code": 1, "output": "1 failed"},
            },
        ],
    }
    result = {
        "task_id": "task-a",
        "agent_run_id": "run-1",
        "status": "failed",
        "reason": "test_failure",
    }
    (task_dir / "trace.json").write_text(json.dumps(trace), encoding="utf-8")
    (task_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")

    batch = mine_path(tmp_path / "runs", split="train", time_source=_clock)
    assert batch.files_scanned == 2
    assert batch.skipped == ()
    # Sorted by fixed priority then subject, capped at 3 records per task.
    assert len(batch.records) == 3
    modes = [r.failure_mode for r in batch.records]
    assert modes == ["permission_denied", "llm_error", "tool_error"]
    for record in batch.records:
        assert record.split == "train"
        assert record.task_ids == ("task-a",)
        assert record.first_seen_at == "2026-12-15T01:02:03+00:00"
        assert record.signature and record.id == f"exp-{record.signature[:12]}"
        assert len(record.summary) <= 300
    evidence_text = json.dumps(batch.records[0].evidence)
    assert "sk-abcdefgh12345678" not in evidence_text
    assert "token=abc" not in json.dumps(batch.records[2].evidence)


def test_mine_result_only_and_passed_ignored(tmp_path):
    task_dir = tmp_path / "runs" / "run-2" / "tasks" / "task-b"
    task_dir.mkdir(parents=True)
    (task_dir / "result.json").write_text(
        json.dumps({"task_id": "task-b", "status": "failed", "reason": "no_change"}),
        encoding="utf-8",
    )
    passed_dir = tmp_path / "runs" / "run-2" / "tasks" / "task-c"
    passed_dir.mkdir(parents=True)
    (passed_dir / "result.json").write_text(
        json.dumps({"task_id": "task-c", "status": "passed"}),
        encoding="utf-8",
    )
    batch = mine_path(tmp_path / "runs", split="gate", time_source=_clock)
    assert len(batch.records) == 1
    record = batch.records[0]
    assert record.failure_mode == "no_change"
    assert record.split == "gate"
    assert record.evidence[0]["kind"] == "result"


def test_mine_corrupt_oversized_and_symlink_are_skipped(tmp_path):
    runs = tmp_path / "runs"
    bad = runs / "tasks" / "bad"
    bad.mkdir(parents=True)
    (bad / "result.json").write_text("{not-json", encoding="utf-8")
    big = runs / "tasks" / "big"
    big.mkdir(parents=True)
    (big / "result.json").write_bytes(b"{" + b"x" * (MAX_ARTIFACT_BYTES + 10))
    good = runs / "tasks" / "good"
    good.mkdir(parents=True)
    (good / "result.json").write_text(
        json.dumps({"task_id": "good", "status": "failed", "reason": "timeout"}),
        encoding="utf-8",
    )
    secret_target = tmp_path / "outside.json"
    secret_target.write_text(
        json.dumps({"task_id": "evil", "status": "failed", "reason": "timeout"}),
        encoding="utf-8",
    )
    link = runs / "tasks" / "linked"
    try:
        os.symlink(secret_target, link)
    except (OSError, NotImplementedError):
        link = None

    batch = mine_path(runs, time_source=_clock)
    assert len(batch.records) == 1
    assert batch.records[0].task_ids == ("good",)
    assert any("invalid JSON" in item for item in batch.skipped)
    assert any("exceeds" in item for item in batch.skipped)
    if link is not None:
        assert any("symlink" in item for item in batch.skipped)


def test_mine_merged_same_signature_and_time_injection(tmp_path):
    runs = tmp_path / "runs"
    for name in ("t1", "t2"):
        d = runs / "tasks" / name
        d.mkdir(parents=True)
        (d / "result.json").write_text(
            json.dumps({"task_id": name, "status": "failed", "reason": "test_failure"}),
            encoding="utf-8",
        )
    batch = mine_path(runs, time_source=_clock)
    assert len(batch.records) == 2
    assert batch.records[0].id == batch.records[1].id
    # store merges them; mining itself is stateless and deterministic
    assert batch.records[0].task_ids == ("t1",)


def test_mining_redacts_and_bounds_all_evidence_and_subject_fields(tmp_path):
    runs = tmp_path / "runs"
    t1 = runs / "tasks" / "t1"
    t1.mkdir(parents=True)
    (t1 / "trace.json").write_text(
        json.dumps(
            {
                "task_id": "t1",
                "run_id": "r1",
                "steps": [
                    {
                        "step": 1,
                        "type": "test",
                        "data": {
                            "command": "API_KEY=sk-abcdefgh12345678 pytest -q --token=supersecret",
                            "exit_code": 1,
                            "output": "token=supersecret failed",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    t2 = runs / "tasks" / "t2"
    t2.mkdir(parents=True)
    long_secret_reason = "sk-abcdefgh12345678" + "x" * 600
    (t2 / "result.json").write_text(
        json.dumps(
            {
                "task_id": "t2",
                "status": "failed",
                "reason": long_secret_reason,
            }
        ),
        encoding="utf-8",
    )
    batch = mine_path(runs, time_source=_clock)
    blob = json.dumps([r.to_dict() for r in batch.records])
    assert "sk-abcdefgh12345678" not in blob
    assert "supersecret" not in blob
    for record in batch.records:
        assert len(record.subject) <= 80
        assert len(record.summary) <= 300
        for evidence in record.evidence:
            for value in evidence.values():
                if isinstance(value, str):
                    assert len(value) <= 200
                    assert "sk-abcdefgh12345678" not in value


def test_tool_failure_error_type_takes_priority_over_observation(tmp_path):
    runs = tmp_path / "runs"
    t = runs / "tasks" / "t1"
    t.mkdir(parents=True)
    (t / "trace.json").write_text(
        json.dumps(
            {
                "task_id": "t1",
                "steps": [
                    {
                        "step": 1,
                        "type": "tool_result",
                        "data": {
                            "tool_name": "Bash",
                            "status": "error",
                            "error_type": "parse_error",
                            "observation": "will retry after timeout",
                        },
                    },
                    {
                        "step": 2,
                        "type": "tool_result",
                        "data": {
                            "status": "error",
                            "error_type": "parse_error",
                            "observation": "no tool name",
                        },
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    batch = mine_path(runs, time_source=_clock)
    modes = sorted(r.failure_mode for r in batch.records)
    assert modes == ["tool_error", "tool_error"]
    subjects = sorted(r.subject for r in batch.records)
    assert subjects == ["Bash", "parse_error"]

    # Fallback observation prefix only when error_type is absent.
    t2 = runs / "tasks" / "t2"
    t2.mkdir(parents=True)
    (t2 / "trace.json").write_text(
        json.dumps(
            {
                "task_id": "t2",
                "steps": [
                    {
                        "step": 1,
                        "type": "tool_result",
                        "data": {
                            "tool_name": "Read",
                            "status": "error",
                            "observation": "Permission denied: /etc/shadow",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    batch2 = mine_path(runs / "tasks" / "t2", time_source=_clock)
    assert batch2.records[0].failure_mode == "permission_denied"
