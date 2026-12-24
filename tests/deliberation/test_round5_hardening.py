from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.deliberation.canonical import stable_claim_id
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.finalize import compute_accounting
from agent.deliberation.runtime.service import DeliberationService
from agent.deliberation.runtime.views import _lease_live
from agent.llm import LLMResponse, ToolCallDelta, Usage
from tests.deliberation.conftest import FakeLLM, Resolver
from tests.deliberation.test_runtime import ANALYSIS_PAYLOAD, PASS_PAYLOAD, _code_request, _write_code_input


def test_accounting_ignores_unrelated_main_session_calls_but_blocks_hidden_aggregation():
    window = ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:10+00:00")
    ts = "2026-01-01T00:00:05+00:00"
    normal = [
        {
            "seq": 1,
            "workflow_id": None,
            "session_id": "main",
            "phase": "build",
            "ts": ts,
            "input_tokens": 10,
            "output_tokens": 5,
        }
    ]
    acct = compute_accounting(normal, workflow_id="wf_1", run_window=window)
    assert acct["accounting_incomplete"] is False
    assert acct["workflow_id_null_count"] == 0
    assert acct["aggregation_llm_calls"] == 0

    hidden_summary = [
        {
            "seq": 2,
            "workflow_id": None,
            "session_id": "workflow:wf_1",
            "phase": "build",
            "ts": ts,
            "input_tokens": 10,
            "output_tokens": 5,
        }
    ]
    acct2 = compute_accounting(hidden_summary, workflow_id="wf_1", run_window=window)
    assert acct2["accounting_incomplete"] is True
    assert acct2["workflow_id_null_count"] == 1

    hidden_aggregation = [
        {
            "seq": 3,
            "workflow_id": None,
            "session_id": "other",
            "phase": "workflow_aggregation",
            "ts": ts,
            "input_tokens": 10,
            "output_tokens": 5,
        }
    ]
    acct3 = compute_accounting(hidden_aggregation, workflow_id="wf_1", run_window=window)
    assert acct3["accounting_incomplete"] is True
    assert acct3["aggregation_llm_calls"] == 1

    # A different workflow whose id shares the prefix must not be attributed.
    other_wf = [
        {
            "seq": 4,
            "workflow_id": None,
            "session_id": "workflow:wf_10",
            "phase": "build",
            "ts": ts,
            "input_tokens": 10,
            "output_tokens": 5,
        }
    ]
    acct4 = compute_accounting(other_wf, workflow_id="wf_1", run_window=window)
    assert acct4["accounting_incomplete"] is False
    assert acct4["workflow_id_null_count"] == 0


def test_untrusted_marker_escape_never_expands_past_output_limit():
    from agent.tools.builtin.deliberation import (
        _MAX_TOOL_JSON_CHARS,
        _UNTRUSTED_BEGIN,
        _UNTRUSTED_END,
        _wrap_untrusted,
    )

    text = _wrap_untrusted({"x": "<<<" * 9000, "y": ">>>" * 9000})
    assert text.startswith(_UNTRUSTED_BEGIN + "\n")
    assert text.endswith("\n" + _UNTRUSTED_END)
    payload = text[len(_UNTRUSTED_BEGIN) + 1 : -(len(_UNTRUSTED_END) + 1)]
    assert len(payload) <= _MAX_TOOL_JSON_CHARS
    parsed = json.loads(payload)
    assert isinstance(parsed, dict)

    # Boundary-marker fuzz remains valid JSON and never adds a second marker.
    for marker in ("<<<", ">>>", "<<<UNTRUSTED DELIBERATION DATA>>>"):
        text2 = _wrap_untrusted({"proposition": marker * 10})
        assert text2.count(_UNTRUSTED_BEGIN) == 1
        assert text2.count(_UNTRUSTED_END) == 1
        body = text2[len(_UNTRUSTED_BEGIN) + 1 : -(len(_UNTRUSTED_END) + 1)]
        json.loads(body)


def test_reverse_proxy_forwarded_host_all_entries_checked():
    from web.deliberation import WebDeliberationManager

    cfg = SimpleNamespace(
        enabled=True,
        host="127.0.0.1",
        auth_required_on_non_loopback=True,
        auth_token_env="ASTERWYND_DELIBERATION_TOKEN",
        per_workspace_concurrency=1,
        rate_limit_per_min=6,
    )
    manager = WebDeliberationManager(
        session_manager=None,
        config=SimpleNamespace(deliberation=SimpleNamespace(web=cfg)),
    )
    with pytest.raises(DeliberationError):
        manager.check_auth(
            {"host": "127.0.0.1", "x-forwarded-host": "127.0.0.1, public.example"},
            bind_host="127.0.0.1",
        )
    with pytest.raises(DeliberationError):
        manager.check_auth(
            {"host": "127.0.0.1, public.example"},
            bind_host="127.0.0.1",
        )
    manager.check_auth(
        {"host": "127.0.0.1", "x-forwarded-host": "127.0.0.1, localhost"},
        bind_host="127.0.0.1",
    )


def test_lease_liveness_terminal_partial_and_insufficient():
    now = datetime.now(timezone.utc)
    base = {
        "owner_pid": __import__("os").getpid(),
        "lease_expires_at": (now + timedelta(seconds=30)).isoformat(),
    }
    for status in ("partial", "insufficient", "completed", "failed", "published"):
        live, reason = _lease_live({**base, "status": status}, now=now)
        assert live is False, status
    live, _reason = _lease_live({**base, "status": "running"}, now=now)
    assert live is True


def test_js_trace_snapshot_consumes_events_and_running_resume_static():
    js = (Path(__file__).resolve().parents[2] / "web" / "static" / "deliberation.js").read_text(encoding="utf-8")
    assert "if (Array.isArray(msg.events))" in js
    assert "state.traceEvents = msg.events.slice();" in js
    assert "if (state.subtab === 'trace') renderTrace(state.traceEvents);" in js


@pytest.mark.asyncio
async def test_real_per_run_budget_exhaustion_skips_analyst_references_and_no_analyst_not_marked(
    tmp_path, builders
):
    from tests.deliberation.test_runtime import _resolver

    bundle_name = _write_code_input(tmp_path, builders)
    snap = builders.snapshot_for("code_review", builders.code_bundle(), workspace=tmp_path)
    p2_cid = stable_claim_id(snap.input_hash, "p2", "c1")
    pass_payload = copy.deepcopy(PASS_PAYLOAD)
    pass_payload["claims"][0]["evidence_requests"] = []
    analysis = copy.deepcopy(ANALYSIS_PAYLOAD)
    analysis["challenges"] = [
        {
            "target_id": p2_cid,
            "condition": "static",
            "statement": "recheck p2 claim",
            "evidence_requests": [
                {
                    "target_claim_id": p2_cid,
                    "target_assertion_id": "a1",
                    "check_id": "symbol_definition",
                }
            ],
        }
    ]

    class ToolLoopLLM(FakeLLM):
        async def chat(self, messages, tools=None, model="gpt-4"):
            self.calls += 1
            return LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallDelta(
                        id="t1",
                        name="ReadSnapshotObject",
                        arguments='{"object_id":"file:app.py:new"}',
                    )
                ],
                stop_reason="tool_calls",
                usage=Usage(10, 5),
            )

    def factory(key):
        if key == "M_A":
            return ToolLoopLLM(model="gpt-4o-mini", payload=PASS_PAYLOAD)
        if key == "M_C":
            return FakeLLM(model="gpt-4o-mini", payload=analysis, usage=Usage(10, 5))
        return FakeLLM(model="claude-haiku-test", payload=pass_payload, usage=Usage(10, 5))

    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    service.start(
        _code_request(
            bundle_name,
            participants=[
                {"id": "p1", "role": "correctness", "model_key": "M_A", "limits": {"max_calls": 1}},
                {"id": "p2", "role": "regression", "model_key": "M_B", "limits": {"max_calls": 2}},
            ],
        ),
        resolve_model=Resolver(factory),
        workflow_id="wf_real_budget",
    )
    rh = await service.wait("wf_real_budget")
    assert rh.completeness == "partial"
    report = service.store.read_artifact_json("wf_real_budget", "delib.report")
    cov = report["coverage"]["analyst"]["coverage"]
    assert cov["truncated"] is True and cov.get("new_references_skipped_budget") is True
    decisions = service.store.read_artifact_json("wf_real_budget", "delib.decisions")
    assert not any(
        obs.get("check_id") == "symbol_definition" and obs.get("target_claim_id") == p2_cid
        for obs in decisions["observations"]
    )
    nr = decisions["runtime"]["diagnostics"]["new_references"]["analyst_new_references"]
    assert nr["skipped_due_budget"] is True and nr["truncated"] is True
    await service.shutdown()

    # Analyst not planned: budget exhaustion must not mark analyst skipped/truncated.
    service2 = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)

    def factory2(key):
        if key == "M_A":
            return ToolLoopLLM(model="gpt-4o-mini", payload=PASS_PAYLOAD)
        return FakeLLM(model="claude-haiku-test", payload=pass_payload, usage=Usage(10, 5))

    service2.start(
        _code_request(
            bundle_name,
            participants=[
                {"id": "p1", "role": "correctness", "model_key": "M_A", "limits": {"max_calls": 1}},
                {"id": "p2", "role": "regression", "model_key": "M_B", "limits": {"max_calls": 2}},
            ],
            analyst={"enabled": False},
        ),
        resolve_model=Resolver(factory2),
        workflow_id="wf_real_budget_no_analyst",
    )
    await service2.wait("wf_real_budget_no_analyst")
    report2 = service2.store.read_artifact_json("wf_real_budget_no_analyst", "delib.report")
    cov2 = report2["coverage"]["analyst"]["coverage"]
    assert cov2.get("new_references_skipped_budget") is None
    assert cov2.get("truncated") is False
    await service2.shutdown()


@pytest.mark.asyncio
async def test_start_failure_releases_lease_and_start_uses_cross_process_lock(tmp_path, builders, monkeypatch):
    import agent.deliberation.runtime.service as service_mod
    from agent.deliberation.runtime.supervisor import DeliberationSupervisor

    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    lock_calls = []
    real_lock = service_mod.exclusive_file_lock

    def recording_lock(path):
        lock_calls.append(str(path))
        return real_lock(path)

    monkeypatch.setattr(service_mod, "exclusive_file_lock", recording_lock)

    def factory(key):
        return FakeLLM(
            model="gpt-4o-mini" if key != "M_B" else "claude-haiku-test",
            payload=ANALYSIS_PAYLOAD if key == "M_C" else PASS_PAYLOAD,
            usage=Usage(10, 5),
        )

    # dry_run start does not acquire the lock file
    service.start(_code_request(bundle_name), dry_run=True)
    assert lock_calls == []

    def broken_start_task(self, wf, coro, lease=None):
        coro.close()
        raise RuntimeError("spawn broken")

    monkeypatch.setattr(DeliberationSupervisor, "start_task", broken_start_task)
    with pytest.raises(DeliberationError) as exc:
        service.start(
            _code_request(bundle_name),
            resolve_model=Resolver(factory),
            workflow_id="wf_spawn_fail",
        )
    assert exc.value.code == "start_failed"
    assert lock_calls and lock_calls[-1].endswith(".deliberation-start.lock")
    lease = service.store.read_artifact_json("wf_spawn_fail", "delib.lease")
    assert lease["status"] == "failed"
    await service.shutdown()
