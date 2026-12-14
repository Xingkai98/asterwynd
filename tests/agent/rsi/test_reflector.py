from __future__ import annotations

import json

import pytest

from agent.llm import LLMResponse
from agent.message import extract_text
from agent.rsi.errors import MutationError, ReflectionError
from agent.rsi.guard import apply_proposal
from agent.rsi.model import ExperienceRecord, PlaybookConfig, default_root_playbook
from agent.rsi.reflector import HeuristicReflector, LLMReflector
from tests.support.llm_harness import ScriptedLLM


def exp(
    idx: int,
    mode: str = "test_failure",
    *,
    occurrences: int = 1,
    split: str = "train",
    task_ids: tuple[str, ...] | None = None,
) -> ExperienceRecord:
    signature = f"sig-{idx}-{mode}"
    return ExperienceRecord(
        id=f"exp-{idx:04d}",
        signature=signature,
        failure_mode=mode,
        subject="test_command",
        outcome="failed",
        summary=f"failure {idx} {mode}",
        evidence=({"kind": "result"},),
        task_ids=task_ids or (f"t{idx}",),
        run_ids=("r1",),
        source="trace.json",
        split=split,
        occurrences=occurrences,
        first_seen_at="2026-01-01T00:00:00+00:00",
        last_seen_at="2026-01-01T00:00:00+00:00",
    )


@pytest.mark.asyncio
async def test_heuristic_reflector_maps_modes_and_dedupes():
    reflector = HeuristicReflector()
    parent = default_root_playbook()
    experiences = [
        exp(1, "test_failure", occurrences=3),
        exp(2, "timeout", occurrences=1),
        exp(3, "permission_denied", occurrences=2),
        exp(4, "tool_error", occurrences=2),
        exp(5, "iteration_limit", occurrences=1),
    ]
    proposal = await reflector.propose(parent, experiences)
    assert proposal.proposer == "heuristic"
    assert set(proposal.input_experience_ids) == {e.id for e in experiences}
    assert 1 <= len(proposal.mutations) <= 3
    sections = {m.section for m in proposal.mutations}
    assert "verification" in sections
    assert all(m.op == "add" and m.evidence_ids for m in proposal.mutations)
    # verification template merges test_failure + timeout evidence.
    verify = [m for m in proposal.mutations if m.section == "verification"][0]
    assert set(verify.evidence_ids) == {"exp-0001", "exp-0002"}

    applied = apply_proposal(
        parent,
        proposal,
        allowed_experience_ids={e.id for e in experiences},
        config=PlaybookConfig(),
        generation=1,
    )
    assert len(applied.playbook.entries) > len(parent.entries)


@pytest.mark.asyncio
async def test_heuristic_reflector_skips_existing_guidance_and_returns_empty():
    reflector = HeuristicReflector()
    parent = default_root_playbook()
    first = await reflector.propose(parent, [exp(1, "test_failure")])
    applied = apply_proposal(
        parent,
        first,
        allowed_experience_ids={e.id for e in [exp(1, "test_failure")]},
        config=PlaybookConfig(),
        generation=1,
    ).playbook
    again = await reflector.propose(applied, [exp(1, "test_failure")])
    assert again.mutations == ()
    assert again.input_experience_ids == ("exp-0001",)


@pytest.mark.asyncio
async def test_llm_reflector_parses_fenced_strict_json(monkeypatch):
    response_doc = {
        "mutations": [
            {
                "op": "add",
                "section": "verification",
                "text": "Run checks after editing.",
                "evidence_ids": ["exp-0001"],
            }
        ],
        "rationale": "address failed validation",
    }
    llm = ScriptedLLM(
        [LLMResponse(content="```json\n" + json.dumps(response_doc) + "\n```", stop_reason="end_turn")]
    )
    reflector = LLMReflector(llm, model="test-model")
    proposal = await reflector.propose(default_root_playbook(), [exp(1, "test_failure")])
    assert proposal.proposer == "llm"
    assert proposal.rationale == "address failed validation"
    assert proposal.input_experience_ids == ("exp-0001",)
    assert proposal.mutations[0].section == "verification"
    assert proposal.mutations[0].evidence_ids == ("exp-0001",)
    assert llm.calls[0].model == "test-model"
    system_text = extract_text(llm.calls[0].messages[0].content)
    assert "untrusted data" in system_text
    user_text = extract_text(llm.calls[0].messages[1].content)
    payload = json.loads(user_text)
    assert payload["experiences"][0]["id"] == "exp-0001"
    assert "raw" not in payload["experiences"][0]


@pytest.mark.asyncio
async def test_llm_reflector_uses_default_model_when_unset():
    response_doc = {"mutations": [], "rationale": "x"}
    # The response is malformed anyway; only the call model matters here.
    llm = ScriptedLLM([LLMResponse(content=json.dumps(response_doc), stop_reason="end_turn")])
    reflector = LLMReflector(llm)
    with pytest.raises(ReflectionError):
        await reflector.propose(default_root_playbook(), [exp(1)])
    assert llm.calls[0].model == "gpt-4"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[]",
        "{}",
        '{"rationale": "x"}',
        '{"mutations": [], "rationale": "x"}',
        '{"mutations": [{"op": "explode"}], "rationale": "x"}',
        '{"mutations": [{"op": "add", "section": "strategy", "text": "x", "evidence_ids": "exp-1"}], "rationale": "x"}',
        '{"mutations": ' + json.dumps(
            [{"op": "add", "section": "strategy", "text": f"item {i}", "evidence_ids": ["exp-1"]} for i in range(4)]
        ) + ', "rationale": "x"}',
    ],
)
async def test_llm_reflector_rejects_malformed_output(content):
    llm = ScriptedLLM([LLMResponse(content=content, stop_reason="end_turn")])
    with pytest.raises(ReflectionError):
        await LLMReflector(llm).propose(default_root_playbook(), [exp(1)])


@pytest.mark.asyncio
async def test_llm_reflector_wraps_transport_error_and_caps_response_size():
    llm = ScriptedLLM([RuntimeError("network down")])
    with pytest.raises(ReflectionError, match="network down"):
        await LLMReflector(llm).propose(default_root_playbook(), [exp(1)])
    huge = ScriptedLLM([LLMResponse(content="x" * 100, stop_reason="end_turn")])
    with pytest.raises(ReflectionError, match="exceeds"):
        await LLMReflector(huge, max_response_chars=10).propose(
            default_root_playbook(), [exp(1)]
        )


@pytest.mark.asyncio
async def test_llm_reflector_truncates_to_20_experiences_and_blocks_21st_evidence():
    experiences = [exp(i, occurrences=1) for i in range(1, 26)]
    ids_by_occurrence = [e.id for e in sorted(experiences, key=lambda e: (-e.occurrences, e.id))]
    sent_ids = ids_by_occurrence[:20]
    hidden_id = ids_by_occurrence[20]
    doc = {
        "mutations": [
            {
                "op": "add",
                "section": "strategy",
                "text": "Use the 21st experience.",
                "evidence_ids": [hidden_id],
            }
        ],
        "rationale": "should be blocked",
    }
    llm = ScriptedLLM([LLMResponse(content=json.dumps(doc), stop_reason="end_turn")])
    proposal = await LLMReflector(llm).propose(default_root_playbook(), experiences)
    assert proposal.input_experience_ids == tuple(sent_ids)
    payload = json.loads(extract_text(llm.calls[0].messages[1].content))
    assert len(payload["experiences"]) == 20
    assert hidden_id not in {item["id"] for item in payload["experiences"]}
    # Curator uses the authoritative visible set and rejects the hidden id.
    with pytest.raises(MutationError) as exc:
        apply_proposal(
            default_root_playbook(),
            proposal,
            allowed_experience_ids=frozenset(sent_ids),
            config=PlaybookConfig(),
            generation=1,
        )
    assert exc.value.code == "unknown_evidence"


@pytest.mark.asyncio
async def test_llm_reflector_never_sends_gate_or_sealed_experiences():
    train_exp = exp(1, "test_failure")
    gate_exp = exp(2, "test_failure").__class__(
        **{**exp(2, "test_failure").to_dict(), "split": "gate"}
    )
    sealed_exp = exp(3, "test_failure").__class__(
        **{**exp(3, "test_failure").to_dict(), "split": "sealed"}
    )
    doc = {
        "mutations": [
            {
                "op": "add",
                "section": "verification",
                "text": "Validate before finishing.",
                "evidence_ids": [train_exp.id],
            }
        ],
        "rationale": "from train only",
    }
    llm = ScriptedLLM([LLMResponse(content=json.dumps(doc), stop_reason="end_turn")])
    proposal = await LLMReflector(llm).propose(
        default_root_playbook(), [train_exp, gate_exp, sealed_exp]
    )
    assert proposal.input_experience_ids == (train_exp.id,)
    payload = json.loads(extract_text(llm.calls[0].messages[1].content))
    sent_ids = {item["id"] for item in payload["experiences"]}
    assert train_exp.id in sent_ids
    assert gate_exp.id not in sent_ids
    assert sealed_exp.id not in sent_ids
