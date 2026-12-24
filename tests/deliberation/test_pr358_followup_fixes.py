"""Regression tests for PR #358 follow-up: I1 redaction and I2 provenance."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from agent.deliberation.canonical import strict_json_loads
from agent.deliberation.parse import parse_replay_bundle
from agent.deliberation.render import render
from agent.deliberation.replay import replay
from agent.deliberation.runtime.cli_helpers import replay_to_report
from agent.deliberation.runtime.report_md import render_report_markdown
from agent.deliberation.runtime.service import DeliberationService
from agent.redaction import redact_text, redact_text_or_json
from tests.deliberation.conftest import Resolver
from tests.deliberation.test_runtime import (
    ANALYSIS_PAYLOAD,
    PASS_PAYLOAD,
    _code_request,
    _resolver,
    _write_code_input,
)


# ---------------------------------------------------------------------------
# I1: structured redaction must not corrupt JSON protected records
# ---------------------------------------------------------------------------


def test_redact_text_or_json_preserves_json_structure_and_records_paths():
    raw = '{"note": "debug token=abcdef123456", "nested": {"detail": "password: hunter2"}}'
    redacted, mode, redactions = redact_text_or_json(raw)

    assert mode == "json"
    parsed = strict_json_loads(redacted)
    assert parsed["note"] == "debug token=[REDACTED_SECRET]"
    assert parsed["nested"]["detail"] == "password:[REDACTED_SECRET]"
    assert "abcdef123456" not in redacted
    assert "hunter2" not in redacted
    assert {"path": "$.note", "reason": "credential_pattern"} in redactions
    assert {"path": "$.nested.detail", "reason": "credential_pattern"} in redactions
    assert all(isinstance(item, dict) and item.get("path") and item.get("reason") for item in redactions)

    # Valid JSON without secrets keeps its exact original text/formatting.
    unchanged = '{"a": 1}'
    assert redact_text_or_json(unchanged) == (unchanged, "json", [])

    # The text pattern itself must not swallow a structural closing quote.
    text_redacted, changed = redact_text('{"note": "token=abcdef123456"}')
    assert changed is True
    assert json.loads(text_redacted) == {"note": "token=[REDACTED_SECRET]"}


def test_redact_text_or_json_non_json_fallback_records_text_mode():
    raw = "model failed during auth password: hunter2secret"
    redacted, mode, redactions = redact_text_or_json(raw)

    assert mode == "text"
    assert "hunter2secret" not in redacted
    assert "password:[REDACTED_SECRET]" in redacted
    assert redactions == [{"path": "$", "reason": "credential_pattern"}]


@pytest.mark.asyncio
async def test_restricted_completion_json_redaction_keeps_strict_json_and_claim(
    tmp_path, builders
):
    secret = "token=abcdef123456"
    claim = builders.claim_payload(
        statement=f"parse calls missing_call {secret}",
        evidence_requests=[
            {
                "target_claim_id": "c1",
                "target_assertion_id": "a1",
                "check_id": "symbol_definition",
            }
        ],
    )
    participant_payload = builders.pass_payload([claim])
    bundle_name = _write_code_input(tmp_path, builders)
    resolver, _ = _resolver(participant_payload=participant_payload)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)
    service.start(
        _code_request(bundle_name),
        resolve_model=resolver,
        workflow_id="wf_i1_json",
    )
    rh = await service.wait("wf_i1_json")
    assert rh.completeness == "complete"

    manifest = service.store.read_artifact_json("wf_i1_json", "delib.manifest")
    run_id = manifest["runs"]["p1"]["run_id"]
    protected = service.store.protected_store("wf_i1_json")
    record = protected.read_json(f"runs/{run_id}.json")
    assert record is not None

    raw_output = record["raw_output"]
    assert isinstance(raw_output, str)
    parsed = strict_json_loads(raw_output)
    assert parsed["schema_version"] == "deliberation.pass.v1"
    assert len(parsed["claims"]) == 1
    assert parsed["claims"][0]["statement"].endswith("token=[REDACTED_SECRET]")
    assert secret not in raw_output
    assert record["redaction_mode"] == "json"
    assert isinstance(record["redactions"], list) and record["redactions"]
    assert {
        "path": "$.claims[0].statement",
        "reason": "credential_pattern",
    } in record["redactions"]
    expected_hash = "sha256:" + hashlib.sha256(raw_output.encode("utf-8")).hexdigest()
    assert record["output_hash"] == expected_hash

    # Claim survives finalize in the public report; secret never reaches public state.
    report = service.store.read_artifact_json("wf_i1_json", "delib.report")
    assert report["coverage"]["claims"] >= 1
    assert report["conclusions"]
    assert secret not in json.dumps(report, ensure_ascii=False)
    state_root = tmp_path / "state"
    for path in state_root.rglob("*"):
        if not path.is_file() or "protected" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert secret not in text, f"secret leaked to public artifact {path}"
    await service.shutdown()


@pytest.mark.asyncio
async def test_restricted_completion_non_json_fallback_redacts_text(tmp_path, builders):
    secret = "hunter2secret"
    raw_text = f"participant output is not JSON password: {secret}"
    bundle_name = _write_code_input(tmp_path, builders)
    service = DeliberationService.from_config(builders.config(tmp_path), workspace=tmp_path)

    def factory(model_key: str):
        from agent.llm import Usage
        from tests.deliberation.conftest import FakeLLM

        model = {
            "M_A": "gpt-4o-mini",
            "M_B": "claude-haiku-test",
            "M_C": "gpt-4o-mini",
        }[model_key]
        payload = ANALYSIS_PAYLOAD if model_key == "M_C" else raw_text
        return FakeLLM(model=model, payload=payload, usage=Usage(10, 5))

    service.start(
        _code_request(bundle_name),
        resolve_model=Resolver(factory),
        workflow_id="wf_i1_text",
    )
    await service.wait("wf_i1_text")

    manifest = service.store.read_artifact_json("wf_i1_text", "delib.manifest")
    run_id = manifest["runs"]["p1"]["run_id"]
    record = service.store.protected_store("wf_i1_text").read_json(
        f"runs/{run_id}.json"
    )
    assert record is not None
    assert record["redaction_mode"] == "text"
    assert "[REDACTED_SECRET]" in record["raw_output"]
    assert secret not in record["raw_output"]
    assert record["redactions"] == [
        {"path": "$", "reason": "credential_pattern"}
    ]
    expected_hash = "sha256:" + hashlib.sha256(
        record["raw_output"].encode("utf-8")
    ).hexdigest()
    assert record["output_hash"] == expected_hash
    await service.shutdown()


# ---------------------------------------------------------------------------
# I2: offline self-reported trusted observations are fail-closed downgraded
# ---------------------------------------------------------------------------


def _grant_bundle(builders, tmp_path):
    snapshot = builders.snapshot_for(
        "code_review", builders.code_bundle(), workspace=tmp_path
    )
    claim = builders.claim_payload(
        cid="c1",
        statement="contract case fails on an introduced call",
        predicate="contract_case_failed",
        params={"report_id": "tr-1", "case_id": "case-1"},
        expected="holds",
        role="finding",
        impact="high",
        evidence_requests=[
            {
                "target_claim_id": "c1",
                "target_assertion_id": "a1",
                "check_id": "test_report_import",
            }
        ],
        extra_assertions=[
            {
                "assertion_id": "a2",
                "assertion_key": {
                    "predicate": "change_introduced",
                    "object_refs": [
                        {
                            "object_id": "file:app.py:new",
                            "kind": "file",
                            "revision": "head222",
                            "locator": "app.py",
                        }
                    ],
                    "params": {"path": "app.py", "side": "new"},
                    "scope": "app.py",
                },
                "expected": "holds",
                "role": "finding",
            }
        ],
    )
    out = builders.pass_payload([claim])
    cid = builders.stable_claim(snapshot, "p1", "c1")
    obs_contract = builders.observation(
        obs_id="E_contract",
        claim_id=cid,
        assertion_id="a1",
        check_id="test_report_import",
        predicate="contract_case_failed",
        relation="supports",
        strength="direct",
        source_tier="verified_material",
        issuer="test_report_import",
        params={"report_id": "tr-1", "case_id": "case-1"},
        scope="app.py",
        result={"contract_case_failed": True},
    )
    obs_change = builders.observation(
        obs_id="E_change",
        claim_id=cid,
        assertion_id="a2",
        check_id="diff_attribution",
        predicate="change_introduced",
        relation="supports",
        strength="direct",
        source_tier="trusted_checker",
        params={"path": "app.py", "side": "new"},
        scope="app.py",
        result={"introduced": "yes"},
    )
    bundle = builders.bundle(
        "code_review",
        snapshot,
        expected=builders.participants(1, analyst=False),
        passes=[builders.raw_opinion("p1", out)],
        observations=[obs_contract, obs_change],
        analyst={"planned": False, "status": "not_run", "skip_allowed": True},
        required_checks=[
            {
                "check_id": "test_report_import",
                "required": True,
                "target_claim_id": cid,
                "target_assertion_id": "a1",
            }
        ],
    )
    return snapshot, bundle


def test_offline_replay_downgrades_self_reported_trusted_observations(tmp_path, builders):
    _, bundle = _grant_bundle(builders, tmp_path)
    parsed = parse_replay_bundle(bundle)
    profile = builders.profile("code_review")

    # Sanity check: the same fixture with host-internal provenance would hit the
    # must_fix grant and satisfy the required check.  This proves the downgrade
    # below is what blocks it.
    host_decisions = replay(
        parsed,
        profile_spec=profile.spec,
        observation_provenance="host_internal",
    )
    host_report = render(host_decisions, parsed.policy)
    host_by_id = {
        conclusion.assertion_ids[0]: conclusion
        for conclusion in host_report.conclusions
        if conclusion.kind == "assertion"
    }
    assert host_by_id["a1"].verification == "verified_true"
    assert host_by_id["a1"].display_status == "confirmed"
    assert host_by_id["a1"].disposition == "must_fix"
    assert host_report.completeness == "complete"

    # Safe default (offline/external bundle): self-reported trusted tiers are
    # downgraded to user_supplied clues.
    decisions = replay(parsed, profile_spec=profile.spec)
    report = render(decisions, parsed.policy)
    provenance = decisions.diagnostics["observation_provenance"]
    assert provenance["mode"] == "unverified"
    assert provenance["downgraded_count"] == 2
    assert {item["observation_id"] for item in provenance["downgrades"]} == {
        "E_contract",
        "E_change",
    }
    assert decisions.observations
    for obs in decisions.observations:
        assert obs.source_tier == "user_supplied"
        assert obs.issuer is None

    by_id = {
        conclusion.assertion_ids[0]: conclusion
        for conclusion in report.conclusions
        if conclusion.kind == "assertion"
    }
    for conclusion in report.conclusions:
        assert conclusion.verification != "verified_true"
        assert conclusion.display_status != "confirmed"
        assert conclusion.disposition not in ("must_fix", "suggest_fix")
    assert by_id["a1"].verification == "unsubstantiated"
    # Downgraded observations cannot satisfy required checks.
    assert report.completeness == "partial"
    assert report.coverage["required_checks"]["satisfied"] == 0
    assert any("required_check" in json.dumps(item) for item in report.missing)

    # Invalid provenance values fail closed.
    with pytest.raises(ValueError):
        replay(parsed, profile_spec=profile.spec, observation_provenance="self_reported")

    # Offline helper marks the report header/metadata with the unverified provenance.
    offline_report = replay_to_report(parsed)
    marker = offline_report["offline_replay"]
    assert marker["mode"] == "offline_replay"
    assert marker["observation_provenance"] == "unverified"
    assert marker["trusted_observations_downgraded"] == 2
    assert {item["observation_id"] for item in marker["downgraded_observations"]} == {
        "E_contract",
        "E_change",
    }
    assert all(
        item["effective_source_tier"] == "user_supplied"
        for item in marker["downgraded_observations"]
    )
    assert marker["limitations"]
    for conclusion in offline_report["conclusions"]:
        assert conclusion["verification"] != "verified_true"
        assert conclusion["display_status"] != "confirmed"
        assert conclusion["disposition"] not in ("must_fix", "suggest_fix")

    markdown = render_report_markdown(offline_report)
    header = markdown.split("## Matters", 1)[0]
    assert "offline_replay" in header
    assert "observation_provenance" in header
    assert "provenance notice" in header
    assert "trusted_observations_downgraded=2" in header


def test_offline_replay_downgrade_is_deterministic(tmp_path, builders):
    _, bundle = _grant_bundle(builders, tmp_path)
    parsed = parse_replay_bundle(bundle)
    profile = builders.profile("code_review")
    first = replay(parsed, profile_spec=profile.spec)
    second = replay(parse_replay_bundle(bundle), profile_spec=profile.spec)
    assert first.to_dict() == second.to_dict()


def test_redaction_preserves_real_deepseek_output_parsing(tmp_path, builders):
    """Real DeepSeek v4 output + I1 JSON redaction still parses strictly."""
    from agent.deliberation.models import RawOpinion, Source
    from agent.deliberation.normalize import normalize_pass

    fixture = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "deepseek_real_outputs_20261224.json"
        ).read_text(encoding="utf-8")
    )
    snapshot = builders.snapshot_for(
        "code_review", fixture["inputs"]["code_review"], workspace=tmp_path
    )
    profile = builders.profile("code_review")
    raw = fixture["profiles"]["code_review"]["p1"]["raw_output"]
    parsed = json.loads(raw)
    assert parsed["claims"]
    secret = "token=abcdef123456"
    parsed["claims"][0]["statement"] = (
        str(parsed["claims"][0].get("statement") or "") + " " + secret
    )
    redacted_text, mode, redactions = redact_text_or_json(
        json.dumps(parsed, ensure_ascii=False)
    )
    assert mode == "json"
    assert redactions
    assert secret not in redacted_text
    expected = strict_json_loads(redacted_text)
    assert len(expected["claims"]) == len(parsed["claims"])
    assert expected["claims"][0]["statement"].endswith("token=[REDACTED_SECRET]")

    opinion = RawOpinion(
        source=Source(participant_id="p1", node_id="p1", run_id="real_redact"),
        status="completed",
        output=redacted_text,
    )
    result = normalize_pass(
        opinion,
        snapshot,
        profile.policy,
        claim_extension_schema=profile.spec.claim_extension_schema,
        option_extension_schema=profile.spec.option_extension_schema,
    )
    assert result.valid_original is True, result.errors
    assert result.errors == ()
    assert len(result.claims) == len(parsed["claims"])
