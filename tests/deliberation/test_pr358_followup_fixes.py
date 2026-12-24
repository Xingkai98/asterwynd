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
from agent.redaction import redact_text, redact_text_or_json, redact_value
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
    assert parsed["nested"]["detail"] == 'password:"[REDACTED_SECRET]"'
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


def test_redaction_handles_quotes_keys_duplicates_and_surrogates():
    # Quoted credential forms preserve balanced quotes.
    quoted, changed = redact_text(
        "password: 'hunter2secret' and api_key=\"abcdef123456\""
    )
    assert changed is True
    assert quoted == (
        "password:'[REDACTED_SECRET]' and api_key=\"[REDACTED_SECRET]\""
    )

    # Credential-like object keys are redacted without leaking into metadata.
    secret_key = "token=abcdef123456"
    redacted, mode, redactions = redact_text_or_json(
        json.dumps({secret_key: "note"})
    )
    assert mode == "json"
    parsed = strict_json_loads(redacted)
    assert parsed == {"token=[REDACTED_SECRET]": "note"}
    assert secret_key not in redacted
    assert {
        "path": "$.<redacted-key>",
        "reason": "credential_pattern",
    } in redactions
    assert secret_key not in json.dumps(redactions)

    # Sensitive key-name values (including non-strings and prefixed names) are redacted.
    redacted2, mode2, redactions2 = redact_text_or_json(
        json.dumps(
            {
                "password": "hunter2secret",
                "token": 123456,
                "openai_api_key": "openai-api-value-123456",
                "AWS_SECRET_ACCESS_KEY": "aws-secret-value",
                "db_password": "db-password-value",
                "jwt_secret": "jwt-secret-value",
            }
        )
    )
    assert mode2 == "json"
    parsed2 = strict_json_loads(redacted2)
    assert parsed2["password"] == "[REDACTED_SECRET]"
    assert parsed2["token"] == "[REDACTED_SECRET]"
    for key in (
        "openai_api_key",
        "AWS_SECRET_ACCESS_KEY",
        "db_password",
        "jwt_secret",
    ):
        assert parsed2[key] == "[REDACTED_SECRET]"
        assert {"path": f"$.{key}", "reason": "credential_key"} in redactions2
    assert "hunter2secret" not in redacted2
    assert "aws-secret-value" not in redacted2
    # Non-credential schema tokens are not over-redacted.
    preserved, preserved_redactions = redact_value(
        {
            "mechanism_token": "same_call",
            "effect_token": "crash",
            "secretary": "alice",
            "passwordless": True,
        }
    )
    assert preserved == {
        "mechanism_token": "same_call",
        "effect_token": "crash",
        "secretary": "alice",
        "passwordless": True,
    }
    assert preserved_redactions == []

    # Duplicate keys fall back to text mode instead of collapsing claims, and
    # quoted-key credentials are still masked in that fallback.
    duplicate = (
        '{"claims": [{"id": "c1", "password": "hunter2secret"}], '
        '"claims": [{"id": "c2", "note": "token=abcdef123456"}]}'
    )
    redacted3, mode3, redactions3 = redact_text_or_json(duplicate)
    assert mode3 == "text"
    assert redacted3.count('"claims"') == 2
    assert "hunter2secret" not in redacted3
    assert "abcdef123456" not in redacted3
    assert "password" in redacted3
    assert redactions3 == [{"path": "$", "reason": "credential_pattern"}]

    # Lone surrogates survive serialization/UTF-8 encoding without crashing.
    redacted4, mode4, redactions4 = redact_text_or_json(
        '{"note": "\\ud800 token=abcdef123456"}'
    )
    assert mode4 == "json"
    assert redactions4
    redacted4.encode("utf-8")
    assert "abcdef123456" not in redacted4
    assert strict_json_loads(redacted4)["note"].endswith(
        "token=[REDACTED_SECRET]"
    )

    # Non-finite overflow numbers do not produce Infinity in json mode.
    overflow, mode5, redactions5 = redact_text_or_json(
        '{"n": 1e309, "note": "token=abcdef123456"}'
    )
    assert mode5 == "text"
    assert "abcdef123456" not in overflow
    assert redactions5 == [{"path": "$", "reason": "credential_pattern"}]


def test_text_fallback_preserves_syntax_and_sensitive_key_boundaries():
    # JSON/JS punctuation is preserved; redacted values remain quoted strings.
    json_like, changed = redact_text('{"token": 12345678, "ok": true}')
    assert changed is True
    assert json_like == '{"token": "[REDACTED_SECRET]", "ok": true}'
    assert strict_json_loads(json_like) == {
        "token": "[REDACTED_SECRET]",
        "ok": True,
    }
    js_like, changed = redact_text('const x = {"token": 12345678};')
    assert changed is True
    assert js_like == 'const x = {"token": "[REDACTED_SECRET]"};'

    # Non-credential schema tokens are not redacted in the text fallback either.
    preserved, changed = redact_text(
        '{"mechanism_token": "parse-stack", "effect_token": "crash"}'
    )
    assert changed is False
    assert preserved == (
        '{"mechanism_token": "parse-stack", "effect_token": "crash"}'
    )

    # Object/list values under sensitive keys and single-quoted JS-like forms
    # are fully masked, including in duplicate-key fallback text.
    duplicate_objects = (
        '{"claims": [{"id": "c1"}], "claims": [{"id": "c2"}], '
        '"password": {"value": "hunter2secret"}}'
    )
    redacted, mode, redactions = redact_text_or_json(duplicate_objects)
    assert mode == "text"
    assert "hunter2secret" not in redacted
    assert redacted.count('"claims"') == 2
    assert redactions == [{"path": "$", "reason": "credential_pattern"}]

    credentials_list, changed = redact_text('{"credentials": ["user:hunter2secret"]}')
    assert changed is True
    assert "hunter2secret" not in credentials_list
    assert credentials_list == '{"credentials": "[REDACTED_SECRET]"}'

    single_quoted, changed = redact_text("{'password': 'hunter2secret'}")
    assert changed is True
    assert single_quoted == "{'password': '[REDACTED_SECRET]'}"

    # Common camelCase/prefixed/suffixed sensitive key shapes are classified.
    for key in (
        "OpenAIAPIKey",
        "passphrase",
        "access_token_value",
        "AWS_SECRET_ACCESS_KEY",
        "db_password",
    ):
        payload = json.dumps({key: "sensitive-value"})
        out, mode, redactions = redact_text_or_json(payload)
        assert mode == "json"
        assert strict_json_loads(out)[key] == "[REDACTED_SECRET]"
        assert any(
            item["path"] == f"$.{key}" and item["reason"] == "credential_key"
            for item in redactions
        )

    # Code-like text (annotations, calls, f-strings, prose) is not corrupted by
    # the text fallback scanner.
    for source in (
        "def verify(password: str, token: str) -> bool:",
        'cfg = {"password": get_secret(), "token": os.environ["TOKEN"]}',
        'header = {"Authorization": f"Bearer {token}", "X-Api-Key": api_key}',
        "secretary: alice",
        "passwordless: true",
    ):
        assert redact_text(source) == (source, False)
    header, changed = redact_text(
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz"
    )
    assert changed is True
    assert header == "Authorization: Bearer [REDACTED_TOKEN]"

    # Contractions/unmatched quotes before a quoted sensitive key do not
    # disable scanning for the remainder of the text.
    for source, prefix in (
        (
            '# Don\'t commit secrets\nDEFAULTS = {"password": "hunter2secret"}',
            "Don't",
        ),
        (
            'Note: it\'s configured with {"password": "hunter2secret"}',
            "it's",
        ),
    ):
        out, changed = redact_text(source)
        assert changed is True
        assert prefix in out
        assert "hunter2secret" not in out
        assert '"password": "[REDACTED_SECRET]"' in out

    # Unquoted nested literals (JS/YAML-style config) are masked too.
    for source in (
        'password: {"value": "hunter2secret"}',
        '{ password: { value: "hunter2secret" } }',
        'password: ["hunter2secret"]',
    ):
        out, changed = redact_text(source)
        assert changed is True
        assert "hunter2secret" not in out
        assert "[REDACTED_SECRET]" in out

    # Unquoted sensitive keys with quoted multi-word values (YAML/JS style)
    # and bare multi-word YAML values are masked without leaking tail words.
    for source, secret_fragment in (
        ('password: "correct horse battery staple"', "correct horse"),
        ("password: 'correct horse battery staple'", "correct horse"),
        ('{ password: "hello world secret" }', "hello world"),
        ('admin_password: "correct horse battery staple"', "correct horse"),
        ('TOKEN: "abc def ghi"', "abc def"),
        ("password: correct horse battery staple", "correct horse"),
    ):
        out, changed = redact_text(source)
        assert changed is True
        assert secret_fragment not in out
        assert "[REDACTED_SECRET]" in out
    # TypeScript/type-annotation object literals remain untouched.
    ts_type = "interface X { password: { value: string } }"
    assert redact_text(ts_type) == (ts_type, False)

    # Prefixed unquoted keys with bare single-word values, indented YAML, YAML
    # list items, and inline comments are masked.
    for source, secret_fragment in (
        ("admin_password: hunter2secret", "hunter2secret"),
        ("db_password: abcdef1234567890", "abcdef1234567890"),
        ("jwt_secret: hunter2secret", "hunter2secret"),
        ("my_access_token: abcdef1234567890", "abcdef1234567890"),
        ("openai_api_key: abcdef1234567890", "abcdef1234567890"),
        ("config:\n  db_password: hunter2secret", "hunter2secret"),
        ("admin_password: hunter2secret # db config", "hunter2secret"),
        ("password: correct horse battery staple # comment", "battery staple"),
        ('- password: "my secret pass"', "my secret pass"),
        ("- db_password: hunter2secret", "hunter2secret"),
    ):
        out, changed = redact_text(source)
        assert changed is True
        assert secret_fragment not in out
        assert "[REDACTED_SECRET]" in out
    commented = redact_text("admin_password: hunter2secret # db config")[0]
    assert "# db config" in commented

    # Short alphabetic/hyphenated single-token passwords under prefixed keys
    # are masked too, while type-like annotations remain untouched.
    for source, secret_fragment in (
        ("admin_password: mysecretvalue", "mysecretvalue"),
        ("db_password: correcthorse", "correcthorse"),
        ("jwt_secret: supersecret", "supersecret"),
        ("POSTGRES_PASSWORD: postgres", "postgres"),
        ("admin_password: my-secret-pass", "my-secret-pass"),
        ("admin_password: p@ssword", "p@ssword"),
        ("admin_password: mysecretvalue # db config", "mysecretvalue"),
    ):
        out, changed = redact_text(source)
        assert changed is True
        assert secret_fragment not in out
        assert "[REDACTED_SECRET]" in out
    for annotation in (
        "password: str",
        "db_password: string",
        "db_password: Optional",
        "db_password: LongAnnotationTypeNameHere",
    ):
        assert redact_text(annotation) == (annotation, False)

    # Escaped JSON embedded in a double-quoted source string is also masked.
    escaped_json = r'CONFIG = "{\"password\": \"hunter2secret\"}"'
    out, changed = redact_text(escaped_json)
    assert changed is True
    assert "hunter2secret" not in out
    assert r'\"password\": \"[REDACTED_SECRET]\"' in out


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

    # The written Markdown output also carries the unverified provenance notice.
    from agent.deliberation.runtime.cli_helpers import write_replay_output

    out_path = tmp_path / "offline-report.md"
    written = write_replay_output(offline_report, out_path, format="markdown")
    assert written == str(out_path)
    written_text = out_path.read_text(encoding="utf-8")
    written_header = written_text.split("## Matters", 1)[0]
    assert "offline_replay" in written_header
    assert "provenance notice" in written_header
    assert "trusted_observations_downgraded=2" in written_header


def test_offline_replay_downgrade_is_deterministic(tmp_path, builders):
    _, bundle = _grant_bundle(builders, tmp_path)
    parsed = parse_replay_bundle(bundle)
    profile = builders.profile("code_review")
    first = replay(parsed, profile_spec=profile.spec)
    second = replay(parse_replay_bundle(bundle), profile_spec=profile.spec)
    assert first.to_dict() == second.to_dict()


def test_profile_spec_policy_field_tampering_is_rejected(tmp_path, builders):
    import copy

    _, bundle = _grant_bundle(builders, tmp_path)
    profile = builders.profile("code_review")

    tampered = copy.deepcopy(bundle)
    tampered["policy"]["max_links"] = 999
    with pytest.raises(ValueError, match="max_links"):
        replay(parse_replay_bundle(tampered), profile_spec=profile.spec)

    tampered = copy.deepcopy(bundle)
    tampered["policy"]["exact_key_experiment"] = True
    with pytest.raises(ValueError, match="exact_key_experiment"):
        replay(parse_replay_bundle(tampered), profile_spec=profile.spec)

    tampered = copy.deepcopy(bundle)
    checker = copy.deepcopy(tampered["policy"]["checkers"][0])
    checker["check_id"] = "evil_checker"
    tampered["policy"]["checkers"].append(checker)
    with pytest.raises(ValueError, match="checkers"):
        replay(parse_replay_bundle(tampered), profile_spec=profile.spec)

    tampered = copy.deepcopy(bundle)
    tampered["policy"]["profile_digest"] = ""
    tampered["policy"].pop("profile", None)
    with pytest.raises(ValueError, match="profile_digest"):
        replay(parse_replay_bundle(tampered), profile_spec=profile.spec)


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
