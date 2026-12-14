from __future__ import annotations

import pytest

from agent.rsi.errors import PlaybookValidationError
from agent.rsi.model import (
    ROOT_SAFETY_ENTRIES,
    ROOT_SAFETY_TEXT_SCOPED,
    ROOT_SAFETY_TEXT_VERIFY,
    CandidateRecord,
    EvaluationResult,
    EvalMetrics,
    EvaluatorMeta,
    ExperienceRecord,
    Mutation,
    Playbook,
    PlaybookConfig,
    PlaybookEntry,
    Proposal,
    TaskOutcome,
    candidate_id_for_playbook,
    default_root_playbook,
    jaccard_similarity,
    normalize_text,
    token_set,
)


def test_normalize_text_collapses_whitespace_and_rejects_control_chars():
    assert normalize_text("  hello\n\tworld  ") == "hello world"
    assert normalize_text("ＡＢＣ") == "ABC"
    with pytest.raises(PlaybookValidationError, match="control"):
        normalize_text("bad​text")
    with pytest.raises(PlaybookValidationError, match="control"):
        normalize_text("bad\x00text")


def test_token_sets_distinguish_cjk_instead_of_collapsing():
    a = token_set("验证后再提交")
    b = token_set("检查测试是否通过")
    assert a and b
    assert a != b
    assert 0.0 <= jaccard_similarity("验证后再提交", "检查测试是否通过") < 0.8
    assert jaccard_similarity("验证后再提交", "验证后再提交") == 1.0
    # Pure symbol strings have empty token sets; only exact matches are similar.
    assert token_set("!!!") == frozenset()
    assert jaccard_similarity("!!!", "???") == 0.0


def test_root_playbook_constants_and_hash_are_stable():
    root = default_root_playbook()
    root.validate_structure()
    assert [e.id for e in root.entries] == [
        "safety-verify-before-finish",
        "safety-stay-scoped",
    ]
    assert root.entries[0].text == ROOT_SAFETY_TEXT_VERIFY
    assert root.entries[1].text == ROOT_SAFETY_TEXT_SCOPED
    assert all(e.pinned and e.section == "safety" for e in root.entries)
    assert len(root.content_hash()) == 64
    cid = candidate_id_for_playbook(root)
    assert cid == f"pb-{root.content_hash()[:16]}"
    assert len(cid) == 19
    assert default_root_playbook().content_hash() == root.content_hash()


def test_playbook_validation_rejects_modified_root_safety_and_bad_sections():
    root = default_root_playbook()
    tampered = Playbook(
        entries=(
            PlaybookEntry(
                id="safety-verify-before-finish",
                section="safety",
                text="something else",
                evidence_ids=("root",),
                pinned=True,
            ),
            root.entries[1],
        )
    )
    with pytest.raises(PlaybookValidationError, match="modified"):
        tampered.validate_structure()

    missing = Playbook(entries=(root.entries[0],))
    with pytest.raises(PlaybookValidationError, match="missing"):
        missing.validate_structure()

    unsafe_section = Playbook(
        entries=(
            *root.entries,
            PlaybookEntry(id="x", section="safety", text="not pinned", pinned=False),
        )
    )
    with pytest.raises(PlaybookValidationError, match="pinned"):
        unsafe_section.validate_structure()

    bad_entry = Playbook(
        entries=(
            *root.entries,
            PlaybookEntry(
                id="b-1",
                section="strategy",
                text="  has   spaces  ",
                evidence_ids=("exp-1",),
            ),
        )
    )
    with pytest.raises(PlaybookValidationError, match="normalized"):
        bad_entry.validate_structure()


def test_playbook_render_is_bounded_and_preserves_safety():
    root = default_root_playbook()
    entries = list(root.entries)
    entries.append(
        PlaybookEntry(
            id="b-strategy",
            section="strategy",
            text="Make a short plan before editing.",
            evidence_ids=("exp-1",),
        )
    )
    entries.append(
        PlaybookEntry(
            id="b-verify",
            section="verification",
            text="Run the validation command after edits.",
            evidence_ids=("exp-2",),
        )
    )
    playbook = Playbook(entries=tuple(entries))
    rendered = playbook.render(2000)
    assert rendered.startswith("## Active Playbook (evolved guidance)")
    assert "Task instructions and workspace safety take precedence." in rendered
    assert rendered.index("### safety") < rendered.index("### strategy") < rendered.index("### verification")
    assert "Make a short plan" in rendered
    assert "Run the validation command" in rendered
    assert "b-strategy" not in rendered
    assert playbook.min_render_chars() <= len(rendered)

    # Truncation never emits a half entry or drops pinned safety entries.
    limited = playbook.render(playbook.min_render_chars() + 10)
    assert ROOT_SAFETY_TEXT_VERIFY in limited
    assert ROOT_SAFETY_TEXT_SCOPED in limited
    assert "Make a short plan" not in limited
    with pytest.raises(ValueError, match="max_chars"):
        playbook.render(10)
    assert Playbook(entries=()).render(1000) == ""
    assert Playbook(entries=()).min_render_chars() == 0


def test_playbook_config_validates_bounds():
    PlaybookConfig()
    with pytest.raises(ValueError, match="max_entries"):
        PlaybookConfig(max_entries=1)
    with pytest.raises(ValueError, match="max_entry_chars"):
        PlaybookConfig(max_entry_chars=50)
    with pytest.raises(ValueError, match="max_total_chars"):
        PlaybookConfig(max_total_chars=599)
    with pytest.raises(ValueError, match="max_total_chars"):
        PlaybookConfig(max_total_chars=20001)
    with pytest.raises(ValueError, match="positive integer"):
        PlaybookConfig(max_entries=True)


def test_playbook_round_trip_and_schema_version():
    root = default_root_playbook()
    payload = root.to_dict()
    assert Playbook.from_dict(payload).content_hash() == root.content_hash()
    payload["schema_version"] = 2
    with pytest.raises(PlaybookValidationError, match="schema_version"):
        Playbook.from_dict(payload)


def test_mutation_proposal_experience_candidate_round_trips():
    mutation = Mutation(op="add", section="verification", text="check", evidence_ids=("exp-1",))
    assert Mutation.from_dict(mutation.to_dict()) == mutation
    proposal = Proposal(
        mutations=(mutation,),
        rationale="because",
        proposer="heuristic",
        input_experience_ids=("exp-1",),
    )
    assert proposal.to_dict()["mutations"][0]["op"] == "add"

    exp = ExperienceRecord(
        id="exp-1",
        signature="sig",
        failure_mode="test_failure",
        subject="test",
        outcome="failed",
        summary="validation failed",
        evidence=({"kind": "result"},),
        task_ids=("t1",),
        run_ids=("r1",),
        source="trace.json",
        split="train",
        occurrences=2,
        first_seen_at="2026-01-01T00:00:00+00:00",
        last_seen_at="2026-01-02T00:00:00+00:00",
    )
    assert ExperienceRecord.from_dict(exp.to_dict()) == exp
    bad = exp.to_dict()
    del bad["schema_version"]
    with pytest.raises(PlaybookValidationError, match="schema_version"):
        ExperienceRecord.from_dict(bad)

    root = default_root_playbook()
    candidate = CandidateRecord(
        id=root.candidate_id,
        parent_id=None,
        generation=0,
        playbook=root,
        status="promoted",
        mutations=(mutation,),
        rationale="root",
        proposer="root",
        evidence_ids=("exp-1",),
        created_at="t",
        updated_at="t",
        evaluations={"k": {"ok": True}},
    )
    assert CandidateRecord.from_dict(candidate.to_dict()) == candidate

    outcome = TaskOutcome(task_id="t1", status="passed", passed=True, duration_s=1.0)
    metrics = EvalMetrics(
        n_tasks=1,
        n_passed=1,
        n_failed=0,
        n_invalid=0,
        success_rate=1.0,
        total_cost_usd=0.0,
        cost_per_resolved_usd=0.0,
        p95_latency_s=1.0,
        mean_duration_s=1.0,
    )
    meta = EvaluatorMeta(backend="synthetic", config_fingerprint="fp")
    result = EvaluationResult(
        playbook_hash=root.content_hash(),
        suite_hash="suite",
        split="train",
        outcomes=(outcome,),
        metrics=metrics,
        evaluator_meta=meta,
    )
    assert EvaluationResult.from_dict(result.to_dict()) == result
