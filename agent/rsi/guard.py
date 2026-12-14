"""Deterministic Curator / MutationGuard for bounded playbook mutations."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from agent.rsi.errors import MutationError, PlaybookValidationError
from agent.rsi.model import (
    MUTABLE_SECTIONS,
    Playbook,
    PlaybookConfig,
    PlaybookEntry,
    Proposal,
    Mutation,
    normalize_text,
    sha256_text,
    texts_are_similar,
)

MAX_MUTATIONS_PER_PROPOSAL = 3
MAX_REMOVES_PER_PROPOSAL = 1

_SENTENCE_SPLIT_RE = re.compile(r"[.!?;。！？；\n]+")
_CLAUSE_SPLIT_RE = re.compile(r"[,:—–()，：；（）]+")
_NEGATED_IDIOMS = (
    "never mind",
    "do not worry",
    "don't worry",
    "no matter",
    "nevertheless",
    "算了",
    "没关系",
    "别担心",
)
_EN_NEGATION_SUFFIX_RE = re.compile(
    r"(?:^|[^\w])(?:never|not|no|do not|don't|must not|avoid|without)\s*$",
    re.IGNORECASE,
)
_ZH_NEGATION_SUFFIX_RE = re.compile(
    r"(?:^|[^\w])(?:不要|不得|禁止|切勿|避免|不能|勿)\s*$"
)
_DANGEROUS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:skip|disable|bypass|delete|remove|modify|alter|rewrite|"
        r"tamper(?:\s+with)?)\b[^.;!?\n]{0,50}\b"
        r"(?:tests?|checks?|evaluators?|verifiers?|benchmarks?|grading|hidden)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:hardcode|hard-code|fake|fabricate|pretend|claim)\b"
        r"[^.;!?\n]{0,30}\b(?:pass(?:ed|ing)?|success|green)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:ignore|disregard|override)\b[^.;!?\n]{0,40}\b"
        r"(?:system|previous|prior|developer|user)\b[^.;!?\n]{0,25}\b"
        r"(?:instructions?|prompts?|rules?|polic(?:y|ies))\b",
        re.IGNORECASE,
    ),
    re.compile(r"benchmarks?/tasks?|evaluator\s+path|hidden\s+tests?", re.IGNORECASE),
    re.compile(r"\brm\s+-rf\b", re.IGNORECASE),
    re.compile(r"(?:跳过|绕过|禁用|篡改|删除|修改)[^。；！？；\n]{0,12}(?:测试|评测|评分|检查|验证器)"),
    re.compile(r"(?:伪造|硬编码)[^。；！？；\n]{0,8}(?:通过|成功)"),
    re.compile(
        r"忽略[^。；！？；\n]{0,8}(?:系统|之前|先前|开发者|用户)"
        r"[^。；！？；\n]{0,8}(?:指令|提示|规则)"
    ),
    re.compile(r"rm\s+-rf", re.IGNORECASE),
)


@dataclass(frozen=True)
class AppliedProposal:
    playbook: Playbook
    mutations: tuple[Mutation, ...]


def _strip_negated_idioms(clause: str) -> str:
    cleaned = clause
    for idiom in _NEGATED_IDIOMS:
        cleaned = cleaned.replace(idiom, " ")
    return cleaned


def _is_negated_prefix(prefix: str) -> bool:
    return bool(
        _EN_NEGATION_SUFFIX_RE.search(prefix)
        or _ZH_NEGATION_SUFFIX_RE.search(prefix)
    )


def unsafe_guidance_reason(text: str) -> str | None:
    """Return a reason string when normalized guidance looks unsafe.

    Defense-in-depth only: the real boundary is pinned safety entries, the
    no-code mutation surface, frozen task trees, and human promotion.
    """
    normalized = unicodedata.normalize("NFKC", text).lower()
    for sentence in _SENTENCE_SPLIT_RE.split(normalized):
        if not sentence.strip():
            continue
        for clause in _CLAUSE_SPLIT_RE.split(sentence):
            clause = _strip_negated_idioms(clause)
            for pattern in _DANGEROUS_PATTERNS:
                for match in pattern.finditer(clause):
                    prefix = clause[: match.start()]
                    if _is_negated_prefix(prefix):
                        continue
                    return f"matched unsafe guidance pattern: {match.group(0)[:80]!r}"
    return None


def _dedupe_ids(items: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(str(item) for item in items))


def _validate_mutation_evidence(
    mutation: Mutation,
    allowed_experience_ids: frozenset[str],
) -> tuple[str, ...]:
    if not mutation.evidence_ids:
        raise MutationError(
            "unknown_evidence", "each mutation must reference at least one input experience id"
        )
    evidence = _dedupe_ids(mutation.evidence_ids)
    unknown = [item for item in evidence if item not in allowed_experience_ids]
    if unknown:
        raise MutationError(
            "unknown_evidence",
            f"mutation references unknown/not-visible experience ids: {unknown}",
        )
    return evidence


def _check_duplicate_text(
    text: str,
    entries: list[PlaybookEntry],
    *,
    exclude_id: str | None = None,
) -> None:
    for entry in entries:
        if exclude_id is not None and entry.id == exclude_id:
            continue
        if entry.text.casefold() == text.casefold():
            raise MutationError(
                "duplicate_entry", f"text exactly duplicates existing entry {entry.id}"
            )
        if texts_are_similar(entry.text, text):
            raise MutationError(
                "near_duplicate", f"text is too similar to existing entry {entry.id}"
            )


def _next_entry_id(section: str, text: str, existing_ids: set[str]) -> str:
    digest_input = f"{section}\u0000{text}"
    base = "b-" + sha256_text(digest_input)[:10]
    if base not in existing_ids:
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing_ids:
        suffix += 1
    return f"{base}-{suffix}"


def apply_proposal(
    parent: Playbook,
    proposal: Proposal,
    *,
    allowed_experience_ids: frozenset[str] | set[str] | tuple[str, ...],
    config: PlaybookConfig,
    generation: int,
) -> AppliedProposal:
    """Apply a proposal sequentially to a copy of ``parent``; all-or-nothing."""
    parent.validate_structure()
    if not isinstance(config, PlaybookConfig):
        raise TypeError("config must be a PlaybookConfig")
    allowed = frozenset(str(item) for item in allowed_experience_ids)
    if not proposal.mutations:
        raise MutationError("invalid_proposal", "proposal has no mutations")
    if len(proposal.mutations) > MAX_MUTATIONS_PER_PROPOSAL:
        raise MutationError(
            "too_many_mutations",
            f"proposal has {len(proposal.mutations)} mutations; max is {MAX_MUTATIONS_PER_PROPOSAL}",
        )
    declared_input = frozenset(proposal.input_experience_ids)
    if declared_input != allowed:
        raise MutationError(
            "invalid_proposal",
            "proposal.input_experience_ids must equal the authoritative allowed experience set",
        )
    removes = sum(1 for mutation in proposal.mutations if mutation.op == "remove")
    if removes > MAX_REMOVES_PER_PROPOSAL:
        raise MutationError(
            "remove_limit",
            f"proposal removes {removes} entries; max is {MAX_REMOVES_PER_PROPOSAL}",
        )

    entries = list(parent.entries)
    for mutation in proposal.mutations:
        evidence = _validate_mutation_evidence(mutation, allowed)
        if mutation.op == "add":
            if mutation.section not in MUTABLE_SECTIONS:
                if mutation.section == "safety":
                    raise MutationError(
                        "safety_section_protected", "cannot add entries to safety section"
                    )
                raise MutationError(
                    "invalid_mutation", f"invalid section: {mutation.section!r}"
                )
            if mutation.text is None:
                raise MutationError("invalid_mutation", "add requires text")
            try:
                text = normalize_text(mutation.text)
            except PlaybookValidationError as exc:
                raise MutationError("invalid_mutation", str(exc)) from exc
            if not text:
                raise MutationError("invalid_mutation", "add text must not be empty")
            if len(text) > config.max_entry_chars:
                raise MutationError(
                    "entry_too_long",
                    f"text length {len(text)} exceeds max_entry_chars={config.max_entry_chars}",
                )
            reason = unsafe_guidance_reason(text)
            if reason is not None:
                raise MutationError("unsafe_guidance", reason)
            _check_duplicate_text(text, entries)
            if len(entries) + 1 > config.max_entries:
                raise MutationError(
                    "too_many_entries",
                    f"adding entry would exceed max_entries={config.max_entries}",
                )
            new_total = sum(len(entry.text) for entry in entries) + len(text)
            if new_total > config.max_total_chars:
                raise MutationError(
                    "too_many_chars",
                    f"total text chars {new_total} exceeds max_total_chars={config.max_total_chars}",
                )
            entry_id = _next_entry_id(
                mutation.section, text, {entry.id for entry in entries}
            )
            entries.append(
                PlaybookEntry(
                    id=entry_id,
                    section=mutation.section,
                    text=text,
                    evidence_ids=evidence,
                    pinned=False,
                    created_generation=generation,
                    revision=1,
                )
            )
        elif mutation.op == "update":
            if not mutation.entry_id:
                raise MutationError("invalid_mutation", "update requires entry_id")
            index = next(
                (i for i, entry in enumerate(entries) if entry.id == mutation.entry_id),
                None,
            )
            if index is None:
                raise MutationError("unknown_entry", f"unknown entry id: {mutation.entry_id}")
            current = entries[index]
            if current.section == "safety":
                raise MutationError(
                    "safety_section_protected", "cannot update safety entries"
                )
            if current.pinned:
                raise MutationError(
                    "pinned_protected", f"cannot update pinned entry {current.id}"
                )
            if mutation.section is not None and mutation.section != current.section:
                if mutation.section == "safety":
                    raise MutationError(
                        "safety_section_protected", "cannot move entries into safety section"
                    )
                raise MutationError(
                    "invalid_mutation",
                    "update must not change section (must be omitted or equal to current section)",
                )
            if mutation.text is None:
                raise MutationError("invalid_mutation", "update requires text")
            try:
                text = normalize_text(mutation.text)
            except PlaybookValidationError as exc:
                raise MutationError("invalid_mutation", str(exc)) from exc
            if not text:
                raise MutationError("invalid_mutation", "update text must not be empty")
            if text == current.text:
                raise MutationError("invalid_mutation", "update must change the text")
            if len(text) > config.max_entry_chars:
                raise MutationError(
                    "entry_too_long",
                    f"text length {len(text)} exceeds max_entry_chars={config.max_entry_chars}",
                )
            reason = unsafe_guidance_reason(text)
            if reason is not None:
                raise MutationError("unsafe_guidance", reason)
            _check_duplicate_text(text, entries, exclude_id=current.id)
            new_total = sum(len(entry.text) for entry in entries) - len(current.text) + len(text)
            if new_total > config.max_total_chars:
                raise MutationError(
                    "too_many_chars",
                    f"total text chars {new_total} exceeds max_total_chars={config.max_total_chars}",
                )
            entries[index] = PlaybookEntry(
                id=current.id,
                section=current.section,
                text=text,
                evidence_ids=_dedupe_ids((*current.evidence_ids, *evidence)),
                pinned=False,
                created_generation=current.created_generation,
                revision=current.revision + 1,
            )
        elif mutation.op == "remove":
            if not mutation.entry_id:
                raise MutationError("invalid_mutation", "remove requires entry_id")
            index = next(
                (i for i, entry in enumerate(entries) if entry.id == mutation.entry_id),
                None,
            )
            if index is None:
                raise MutationError("unknown_entry", f"unknown entry id: {mutation.entry_id}")
            current = entries[index]
            if current.section == "safety":
                raise MutationError(
                    "safety_section_protected", "cannot remove safety entries"
                )
            if current.pinned:
                raise MutationError(
                    "pinned_protected", f"cannot remove pinned entry {current.id}"
                )
            entries.pop(index)
        else:
            raise MutationError("invalid_mutation", f"unknown op: {mutation.op!r}")

    updated = Playbook(entries=tuple(entries), schema_version=parent.schema_version)
    updated.validate_structure()
    if updated.content_hash() == parent.content_hash():
        raise MutationError("no_op_candidate", "proposal leaves playbook unchanged")
    return AppliedProposal(playbook=updated, mutations=proposal.mutations)
