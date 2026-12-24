"""Pure offline synthesis core: ``replay(bundle) -> DecisionSet``.

No model calls, no network, no clock, no filesystem and no scheduler/storage
side effects.  Every ordering decision is canonical so the same bundle (and
permutations of passes/observations/claims) yields identical results.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping

from agent.deliberation.assertions import (
    DIRECT_TIERS,
    TIER_RANK,
    EvidenceBinding,
    _canonical_key_dict,
    _snapshot_object,
    assertion_evidence_rows,
    assertion_key_digest,
    bind_and_settle_assertion,
    direction_mapping,
    normalize_claim_refs,
)
from agent.deliberation.canonical import (
    canonical_copy,
    canonical_digest,
    canonical_json,
    normalize_condition,
    sha256_hex,
    stable_id,
)
from agent.deliberation.models import (
    AnalysisGroup,
    AnalysisLink,
    AnalysisOutput,
    Assertion,
    AssertionEvidence,
    AssertionKey,
    AssertionView,
    Claim,
    Conclusion,
    Conflict,
    ConflictSide,
    DecisionSet,
    Dissent,
    DisplayGroup,
    Matter,
    MatterPosition,
    ObjectRef,
    Observation,
    Option,
    Pending,
    Question,
    ReplayBundle,
    Snapshot,
    Source,
    DELIBERATION_DECISIONS_VERSION,
    CONFLICT_KINDS,
)
from agent.deliberation.normalize import (
    NormalizedCorpus,
    ParticipantQuestion,
    build_corpus,
)
from agent.deliberation.policy import ResolvedPolicy, parse_decision_policy
from agent.deliberation.parsing import SchemaError

_ALLOWED_CORE_VERSION_KEYS = {
    "bundle": "deliberation.bundle.v1",
    "pass": "deliberation.pass.v1",
    "analysis": "deliberation.analysis.v1",
    "report": "deliberation.report.v1",
    "decisions": "deliberation.decisions.v1",
}

_VERIFICATION_OK = {"verified_true", "verified_false"}

#: Observation provenance modes accepted by :func:`replay`.
#: ``unverified`` is the safe default for offline/external bundles: without a
#: verifiable signature/manifest chain, self-reported ``trusted_checker`` /
#: ``verified_material`` observations are downgraded to the clue tier
#: (``user_supplied``) so they cannot produce ``confirmed`` verification,
#: satisfy required checks, or trigger positive dispositions.
#: ``host_internal`` is reserved for the runtime finalize path, which builds
#: its bundle from host-controlled workflow state and host-signed observations.
OBSERVATION_PROVENANCE_UNVERIFIED = "unverified"
OBSERVATION_PROVENANCE_HOST_INTERNAL = "host_internal"
_OBSERVATION_PROVENANCE_MODES = frozenset(
    {OBSERVATION_PROVENANCE_UNVERIFIED, OBSERVATION_PROVENANCE_HOST_INTERNAL}
)
_TRUSTED_OBSERVATION_TIERS = ("trusted_checker", "verified_material")
_DOWNGRADED_OBSERVATION_TIER = "user_supplied"


# ---------------------------------------------------------------------------
# Small structural helpers
# ---------------------------------------------------------------------------


def _unique_sorted(values: Any) -> tuple[str, ...]:
    return tuple(sorted({str(item) for item in values if item is not None and str(item) != ""}))


def _raw_ref_strings(claim: Claim) -> tuple[str, ...]:
    pieces: list[str] = []
    raw_ref = claim.raw_ref or claim.source.raw_ref
    pointer = claim.raw_pointer or claim.source.pointer
    if raw_ref and pointer:
        pieces.append(f"{raw_ref}#{pointer}")
    elif raw_ref:
        pieces.append(raw_ref)
    elif pointer:
        pieces.append(pointer)
    return tuple(pieces)


def _claim_raw_refs(claims: list[Claim]) -> tuple[str, ...]:
    out: set[str] = set()
    for claim in claims:
        out.update(_raw_ref_strings(claim))
    return tuple(sorted(out))


def _claim_source_ids(claims: list[Claim]) -> tuple[str, ...]:
    return _unique_sorted(
        claim.source.participant_id or claim.source.node_id or "" for claim in claims
    )


def _claim_statements(claims: list[Claim]) -> str:
    statements = [claim.statement for claim in claims if claim.statement]
    if statements:
        return " | ".join(dict.fromkeys(statements))
    return ""


def _default_matter_id(kind: str, anchor: Any, input_hash: str) -> str:
    return stable_id("matter", {"kind": kind, "anchor": anchor}, input_hash)


def _assertion_identity(assertion: Assertion) -> str:
    return f"{assertion.assertion_id}"


def _tier_for(tier: str) -> int:
    return TIER_RANK.get(tier, -1)


def _is_isolated_claim(claim: Claim) -> bool:
    return "duplicate_source_id_conflict" in claim.validation_gaps


def _is_isolated_option(option_id: str, corpus: NormalizedCorpus) -> bool:
    for item in corpus.diagnostics.get("duplicate_source_id_conflicts", []):
        if option_id in item.get("isolated_option_ids", []):
            return True
    return False


def _validate_versions(bundle: ReplayBundle) -> dict[str, Any]:
    policy = bundle.policy
    diagnostics: dict[str, Any] = {}
    if bundle.schema_version != "deliberation.bundle.v1" and bundle.schema_version != "deliberation.replay.v1":
        raise ValueError(f"unsupported bundle schema_version {bundle.schema_version!r}")
    if not policy.profile_id or not policy.profile_version:
        raise ValueError("resolved policy is missing profile id/version")
    for key, value in bundle.versions.items():
        if key == "profile":
            if value != policy.profile_version:
                raise ValueError(
                    f"bundle version mismatch for profile: {value!r} != {policy.profile_version!r}"
                )
            continue
        expected_prefix = _ALLOWED_CORE_VERSION_KEYS.get(key)
        if expected_prefix is not None:
            if value != expected_prefix and not value.startswith(expected_prefix + "."):
                raise ValueError(
                    f"unsupported major version for {key}: {value!r} (expected {expected_prefix!r})"
                )
    return diagnostics


# ---------------------------------------------------------------------------
# Observation identity dedupe
# ---------------------------------------------------------------------------


def _dedupe_observations(
    observations: tuple[Observation, ...],
    snapshot: Snapshot,
    policy: ResolvedPolicy,
    diagnostics: dict[str, Any],
) -> tuple[tuple[Observation, ...], set[str]]:
    grouped: dict[str, list[Observation]] = {}
    for obs in observations:
        grouped.setdefault(obs.id, []).append(obs)
    usable: list[Observation] = []
    ambiguous: set[str] = set()
    for obs_id in sorted(grouped):
        entries = grouped[obs_id]
        digests = {canonical_digest(entry.to_dict()) for entry in entries}
        if len(digests) == 1:
            usable.append(
                sorted(entries, key=lambda item: canonical_json(item.to_dict()))[0]
            )
            if len(entries) > 1:
                diagnostics.setdefault("deduplicated_observations", []).append(
                    {"observation_id": obs_id, "count": len(entries)}
                )
            continue
        ambiguous.add(obs_id)
        diagnostics["duplicate_observation_conflicts"].append(
            {
                "code": "duplicate_observation_id_conflict",
                "observation_id": obs_id,
                "digests": sorted(digests),
                "occurrences": [
                    {
                        "content_digest": canonical_digest(entry.to_dict()),
                        "target_claim_id": entry.target_claim_id,
                        "target_assertion_id": entry.target_assertion_id,
                        "check_id": entry.check_id,
                        "result": entry.result,
                    }
                    for entry in sorted(
                        entries, key=lambda item: canonical_digest(item.to_dict())
                    )
                ],
            }
        )
    return tuple(sorted(usable, key=lambda item: item.id)), ambiguous


# ---------------------------------------------------------------------------
# Observation provenance
# ---------------------------------------------------------------------------


def _apply_observation_provenance(
    observations: tuple[Observation, ...],
    observation_provenance: str,
    diagnostics: dict[str, Any],
) -> tuple[tuple[Observation, ...], int]:
    """Apply the bundle provenance policy to observations.

    Offline/external bundles cannot prove who issued self-reported trusted
    observations, so under the safe default they are downgraded to the clue
    tier (``user_supplied``) with issuer cleared.  Host-internal runtime
    bundles may opt in explicitly.
    """
    if observation_provenance == OBSERVATION_PROVENANCE_HOST_INTERNAL:
        diagnostics["observation_provenance"] = {
            "mode": observation_provenance,
            "trusted_observations": sum(
                1
                for obs in observations
                if obs.source_tier in _TRUSTED_OBSERVATION_TIERS
            ),
            "downgraded_count": 0,
            "downgrades": [],
        }
        return observations, 0

    downgraded: list[dict[str, Any]] = []
    effective: list[Observation] = []
    for obs in observations:
        if obs.source_tier in _TRUSTED_OBSERVATION_TIERS:
            downgraded.append(
                {
                    "observation_id": obs.id,
                    "claimed_source_tier": obs.source_tier,
                    "claimed_issuer": obs.issuer,
                    "effective_source_tier": _DOWNGRADED_OBSERVATION_TIER,
                    "reason": "offline_bundle_missing_verifiable_provenance",
                }
            )
            effective.append(
                replace(
                    obs,
                    source_tier=_DOWNGRADED_OBSERVATION_TIER,
                    issuer=None,
                )
            )
        else:
            effective.append(obs)
    effective.sort(key=lambda item: item.id)
    downgraded.sort(key=lambda item: item["observation_id"])
    diagnostics["observation_provenance"] = {
        "mode": observation_provenance,
        "trusted_observations": len(downgraded),
        "downgraded_count": len(downgraded),
        "downgrades": downgraded,
    }
    return tuple(effective), len(downgraded)


# ---------------------------------------------------------------------------
# Matter organization
# ---------------------------------------------------------------------------


@dataclass
class _MatterBuilder:
    id: str
    kind: str
    anchor: Any
    statement: str | None = None
    ref: str | None = None
    positions: list[MatterPosition] = None  # type: ignore[assignment]
    claim_ids: set[str] = None  # type: ignore[assignment]
    option_ids: set[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.positions is None:
            self.positions = []
        if self.claim_ids is None:
            self.claim_ids = set()
        if self.option_ids is None:
            self.option_ids = set()


def _build_matters(
    bundle: ReplayBundle,
    corpus: NormalizedCorpus,
    input_hash: str,
    policy: ResolvedPolicy,
    options_active: list[Option],
) -> tuple[dict[str, _MatterBuilder], dict[str, list[str]], dict[str, str]]:
    """Build matters and return (matters_by_id, claim_matters, primary_matter)."""
    snapshot = bundle.snapshot
    matters: dict[str, _MatterBuilder] = {}
    claim_matters: dict[str, list[str]] = {}
    option_matters: dict[str, list[str]] = {}

    def add_matter(kind: str, anchor: Any, *, statement: str | None = None, ref: str | None = None) -> _MatterBuilder:
        matter_id = _default_matter_id(kind, anchor, input_hash)
        builder = matters.get(matter_id)
        if builder is None:
            builder = _MatterBuilder(
                id=matter_id, kind=kind, anchor=anchor, statement=statement, ref=ref
            )
            matters[matter_id] = builder
        else:
            if builder.statement is None and statement:
                builder.statement = statement
            if builder.ref is None and ref:
                builder.ref = ref
        return builder

    criterion_matter_ids: dict[str, str] = {}
    for criterion in snapshot.criteria:
        builder = add_matter(
            "criterion", criterion.id, statement=criterion.text, ref=criterion.id
        )
        criterion_matter_ids[criterion.id] = builder.id

    option_matter_id: str | None = None
    if options_active:
        sorted_option_ids = sorted(option.id for option in options_active)
        anchor = tuple(sorted_option_ids)
        builder = add_matter(
            "option_group",
            anchor,
            ref=f"option_group:{canonical_digest(list(sorted_option_ids))[:12]}",
        )
        option_matter_id = builder.id
        for option in sorted(options_active, key=lambda item: item.id):
            builder.option_ids.add(option.id)
            option_matters.setdefault(option.id, []).append(builder.id)

    valid_claims = [claim for claim in corpus.claims if not _is_isolated_claim(claim)]
    criterion_ids_set = set(criterion_matter_ids)
    option_ids_set = {option.id for option in options_active}
    option_local_lookup = {
        (option.source.participant_id, option.identifier): option.id
        for option in options_active
    }

    attached: set[str] = set()
    # Explicit target_id proposition matters first (when not criterion/option).
    target_claims: dict[str, list[Claim]] = {}
    for claim in valid_claims:
        target = claim.target_id
        option_target = _claim_option_id(claim, option_ids_set, snapshot, option_local_lookup)
        if (
            target
            and target not in criterion_ids_set
            and target not in option_ids_set
            and option_target is None
        ):
            target_claims.setdefault(target, []).append(claim)
    for target in sorted(target_claims):
        builder = add_matter("proposition", target, ref=target)
        for claim in sorted(target_claims[target], key=lambda item: item.id):
            builder.claim_ids.add(claim.id)
            claim_matters.setdefault(claim.id, []).append(builder.id)
            attached.add(claim.id)

    # Criterion matters.
    for claim in valid_claims:
        for criterion_id in sorted(set(claim.criterion_ids)):
            matter_id = criterion_matter_ids.get(criterion_id)
            if matter_id is None:
                continue
            matters[matter_id].claim_ids.add(claim.id)
            claim_matters.setdefault(claim.id, []).append(matter_id)
            attached.add(claim.id)
        if claim.target_id in criterion_matter_ids:
            matter_id = criterion_matter_ids[claim.target_id]  # type: ignore[index]
            matters[matter_id].claim_ids.add(claim.id)
            claim_matters.setdefault(claim.id, []).append(matter_id)
            attached.add(claim.id)

    # Option-targeted claims attach to option_group matter.
    if option_matter_id is not None:
        for claim in valid_claims:
            target_option = _claim_option_id(
                claim, option_ids_set, snapshot, option_local_lookup
            )
            if target_option in option_ids_set:
                matters[option_matter_id].claim_ids.add(claim.id)
                claim_matters.setdefault(claim.id, []).append(option_matter_id)
                attached.add(claim.id)

    # Standalone claims: each claim with no bindable target gets its own
    # proposition matter (v8: independent proposition, never collapsed by a
    # shared structural anchor).
    for claim in sorted(valid_claims, key=lambda item: item.id):
        if claim.id in attached:
            continue
        builder = add_matter("proposition", (claim.id,))
        builder.claim_ids.add(claim.id)
        claim_matters.setdefault(claim.id, []).append(builder.id)

    # Deduplicate claim matter lists deterministically.
    for claim_id in list(claim_matters):
        claim_matters[claim_id] = sorted(dict.fromkeys(claim_matters[claim_id]))
    # Primary matter: criterion matter first, then option_group, then first.
    primary: dict[str, str] = {}
    for claim in valid_claims:
        candidates = claim_matters.get(claim.id, [])
        if not candidates:
            continue
        criterion_candidates = [
            mid
            for mid in candidates
            if matters[mid].kind == "criterion"
        ]
        primary[claim.id] = (criterion_candidates or candidates)[0]
    for option in options_active:
        candidates = option_matters.get(option.id, [])
        if candidates:
            primary[f"option:{option.id}"] = candidates[0]
    return matters, claim_matters, primary


def _claim_option_id(
    claim: Claim,
    option_ids: set[str],
    snapshot: Snapshot,
    option_local_lookup: Mapping[tuple[str, str], str] | None = None,
) -> str | None:
    lookup = option_local_lookup or {}
    participant = claim.source.participant_id
    if claim.target_id in option_ids:
        return claim.target_id
    if isinstance(claim.target_id, str):
        mapped_target = lookup.get((participant, claim.target_id))
        if mapped_target in option_ids:
            return mapped_target
    extension = claim.extension if isinstance(claim.extension, Mapping) else {}
    ext_option = extension.get("option_id")
    if isinstance(ext_option, str) and ext_option in option_ids:
        return ext_option
    if isinstance(ext_option, str):
        mapped = lookup.get((participant, ext_option))
        if mapped in option_ids:
            return mapped
    return None


# ---------------------------------------------------------------------------
# Analyst suggestion validation
# ---------------------------------------------------------------------------


@dataclass
class _AcceptedSuggestions:
    groups: list[DisplayGroup]
    links: list[AnalysisLink]
    conflicts: list[Conflict]
    challenges: list[dict[str, Any]]
    comparisons: list[dict[str, Any]]
    open_questions: list[Any]
    referenced_ids: set[str]
    analyst_referenced_ids: set[str]
    analyst_status_note: str | None


def _claim_map(claims: tuple[Claim, ...]) -> dict[str, Claim]:
    return {claim.id: claim for claim in claims}


def _is_cross_version(claims: list[Claim], snapshot: Snapshot, policy: ResolvedPolicy) -> bool:
    """True when two claims reference the same object_id at different revisions."""
    revisions_by_object: dict[str, set[str]] = {}
    for claim in claims:
        canonical, _ = normalize_claim_refs(claim.object_refs, snapshot, policy)
        for ref in canonical:
            revisions_by_object.setdefault(ref.object_id, set()).add(
                str(ref.revision or "")
            )
    return any(len(revs) > 1 for revs in revisions_by_object.values())


def _normalize_side(
    raw_side: Any,
    claims_by_id: Mapping[str, Claim],
    option_ids: set[str],
    obs_ids: set[str],
) -> ConflictSide | None:
    if isinstance(raw_side, str):
        if raw_side in claims_by_id:
            return ConflictSide(claim_ids=(raw_side,))
        if raw_side in obs_ids:
            return ConflictSide(evidence_ids=(raw_side,))
        return None
    if isinstance(raw_side, (list, tuple)):
        claim_ids = [item for item in raw_side if isinstance(item, str) and item in claims_by_id]
        if len(claim_ids) != len(raw_side):
            return None
        return ConflictSide(claim_ids=tuple(sorted(set(claim_ids))))
    if not isinstance(raw_side, Mapping):
        return None
    allowed = {"claim_ids", "assertion_ids", "evidence_ids", "assumptions"}
    if set(raw_side) - allowed:
        return None
    claim_ids_raw = raw_side.get("claim_ids", [])
    assertion_ids_raw = raw_side.get("assertion_ids", [])
    evidence_ids_raw = raw_side.get("evidence_ids", [])
    assumptions_raw = raw_side.get("assumptions", [])
    if not all(isinstance(x, list) for x in (claim_ids_raw, assertion_ids_raw, evidence_ids_raw)):
        return None
    if not all(isinstance(x, str) for x in claim_ids_raw):
        return None
    if not all(isinstance(x, str) for x in assertion_ids_raw):
        return None
    if not all(isinstance(x, str) for x in evidence_ids_raw):
        return None
    claim_ids = sorted(set(claim_ids_raw))
    if any(cid not in claims_by_id for cid in claim_ids):
        return None
    assertion_ids = sorted(set(assertion_ids_raw))
    known_ids: set[str] = set()
    for claim in claims_by_id.values():
        for assertion in claim.assertions:
            known_ids.add(assertion.assertion_id)
            known_ids.add(f"{claim.id}.{assertion.assertion_id}")
            known_ids.add(f"{claim.id}:{assertion.assertion_id}")
    if any(aid not in known_ids for aid in assertion_ids):
        return None
    evidence_ids = sorted(set(evidence_ids_raw))
    if any(eid not in obs_ids for eid in evidence_ids):
        return None
    assumptions = tuple(canonical_copy(item) for item in assumptions_raw)
    if not claim_ids and not assertion_ids and not evidence_ids and not assumptions:
        return None
    return ConflictSide(
        claim_ids=tuple(claim_ids),
        assertion_ids=tuple(assertion_ids),
        evidence_ids=tuple(evidence_ids),
        assumptions=assumptions,
    )


def _formal_claim_key(
    claim: Claim,
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> tuple[Any, ...] | None:
    """Formal proposition identity: same target/structural anchor + revisions."""
    canonical, gaps = normalize_claim_refs(claim.object_refs, snapshot, policy)
    if gaps:
        return None
    refs = tuple(
        sorted(
            (ref.object_id, ref.kind, ref.revision or "")
            for ref in canonical
        )
    )
    if claim.target_id:
        target = claim.target_id
    else:
        target = None
    return (
        target,
        refs,
        claim.claim_type,
        tuple(sorted(set(claim.criterion_ids))),
        normalize_condition(claim.condition),
        claim.anchor_key or "",
    )


def _validate_suggestions(
    bundle: ReplayBundle,
    corpus: NormalizedCorpus,
    observations: tuple[Observation, ...],
    matters: Mapping[str, _MatterBuilder],
    claim_matters: Mapping[str, list[str]],
    primary_matter: Mapping[str, str],
    input_hash: str,
    policy: ResolvedPolicy,
) -> _AcceptedSuggestions:
    snapshot = bundle.snapshot
    diagnostics = corpus.diagnostics
    all_claims_by_id = _claim_map(corpus.claims)
    isolated_claims = {
        claim.id for claim in corpus.claims if _is_isolated_claim(claim)
    }
    valid_claims = {
        claim.id: claim
        for claim in corpus.claims
        if claim.id not in isolated_claims
    }
    options_active = {
        option.id: option
        for option in corpus.options
        if not _is_isolated_option(option.id, corpus)
    }
    option_ids = set(options_active)
    observation_ids = {obs.id for obs in observations}
    known_item_ids = set(valid_claims) | option_ids | observation_ids
    rejected: list[dict[str, Any]] = diagnostics.setdefault("rejected_suggestions", [])
    accepted_groups: list[DisplayGroup] = []
    accepted_links: list[AnalysisLink] = []
    accepted_conflicts: list[Conflict] = []
    accepted_challenges: list[dict[str, Any]] = []
    accepted_comparisons: list[dict[str, Any]] = []
    accepted_questions: list[Any] = []
    referenced: set[str] = set()

    def basis_valid(basis_ids: tuple[str, ...]) -> bool:
        return all(item in known_item_ids for item in basis_ids)

    def matter_for_claims(claim_ids: list[str], fallback_ref: str) -> str:
        if not claim_ids:
            return _ensure_synthetic_matter(
                matters, primary_matter, snapshot, input_hash, "decision", fallback_ref
            )
        matter_sets = [set(claim_matters.get(cid, [])) for cid in claim_ids]
        if matter_sets and all(matter_sets):
            common = set.intersection(*matter_sets)
            if common:
                return sorted(common)[0]
        first_primary = primary_matter.get(sorted(claim_ids)[0])
        if first_primary:
            return first_primary
        return _ensure_synthetic_matter(
            matters,
            primary_matter,
            snapshot,
            input_hash,
            "proposition",
            tuple(sorted(claim_ids)),
        )

    def add_group_from(
        suggestion: AnalysisGroup,
        origin: str,
        grouping_policy: str | None,
        path: str,
        *,
        count_as_analyst_reference: bool = True,
    ) -> None:
        members = list(suggestion.members)
        if not members:
            rejected.append({"path": path, "reason": "empty_group"})
            return
        if len(set(members)) != len(members):
            rejected.append({"path": path, "reason": "duplicate_members"})
            return
        missing = [member for member in members if member not in valid_claims]
        if missing:
            rejected.append(
                {"path": path, "reason": "unknown_member", "members": sorted(missing)}
            )
            return
        if not suggestion.display_only:
            rejected.append({"path": path, "reason": "display_only_required"})
            return
        if len(members) > policy.max_group_members:
            rejected.append(
                {"path": path, "reason": "group_too_large",
                 "limit": policy.max_group_members}
            )
            return
        if not basis_valid(suggestion.basis_ids):
            rejected.append(
                {"path": path, "reason": "unknown_basis_id",
                 "basis_ids": list(suggestion.basis_ids)}
            )
            return
        member_claims = [valid_claims[member] for member in members]
        cross_version = _is_cross_version(member_claims, snapshot, policy)
        if cross_version and suggestion.relation in (
            "same_cause", "same_issue", "same_mechanism"
        ):
            rejected.append(
                {"path": path, "reason": "cross_version_requires_related"}
            )
            return
        members_sorted = tuple(sorted(members))
        # Check accepted links for structural contradiction / relation set.
        related_links: list[AnalysisLink] = []
        pair_relations: dict[tuple[str, str], str] = {}
        for link in accepted_links:
            if link.left in members_sorted and link.right in members_sorted:
                key = tuple(sorted((link.left, link.right)))
                pair_relations[key] = link.relation
                related_links.append(link)
        if suggestion.relation in ("same_cause", "same_issue", "same_mechanism"):
            for (left, right), relation in pair_relations.items():
                if relation in ("independent", "contradicts"):
                    rejected.append(
                        {
                            "path": path,
                            "reason": "contradictory_links",
                            "pair": [left, right],
                            "link_relation": relation,
                        }
                    )
                    return
        group_identity = {
            "policy": policy.profile_digest or policy.profile_version,
            "grouping": grouping_policy or origin,
            "members": list(members_sorted),
            "relation": suggestion.relation,
        }
        group_id = stable_id("group", group_identity, input_hash)
        unresolved_pairs: list[dict[str, str]] = []
        for i, left in enumerate(members_sorted):
            for right in members_sorted[i + 1:]:
                key = tuple(sorted((left, right)))
                if key not in pair_relations:
                    unresolved_pairs.append(
                        {"left": left, "right": right, "relation": "unknown"}
                    )
        validation = (
            "proposed_unverified"
            if suggestion.relation in ("same_cause", "same_issue", "same_mechanism")
            else "valid"
        )
        group = DisplayGroup(
            id=group_id,
            members=members_sorted,
            related=tuple(
                sorted(
                    related_links,
                    key=lambda item: (item.left, item.right, item.relation),
                )
            ),
            basis_ids=tuple(sorted(set(suggestion.basis_ids))),
            rationale=(suggestion.rationale,) if suggestion.rationale else (),
            origin=origin,
            grouping_policy=grouping_policy,
            revocable=True,
            relation=suggestion.relation,
            validation=validation,
            unresolved_links=tuple(unresolved_pairs),
        )
        existing = {item.id: item for item in accepted_groups}
        if group_id in existing:
            diagnostics.setdefault("deduplicated_groups", []).append(group_id)
            return
        accepted_groups.append(group)
        if count_as_analyst_reference:
            referenced.update(members_sorted)

    analysis = bundle.analysis

    # Links first so groups can reference them.
    raw_links: list[AnalysisLink] = list(analysis.links) if analysis else []
    # Host groups carry their own links? not in contract; use analyst links.
    sorted_links = sorted(
        raw_links, key=lambda item: (item.left, item.right, item.relation)
    )
    max_links = policy.max_links
    kept_links: list[AnalysisLink] = []
    for index, link in enumerate(sorted_links):
        path = f"/analysis/links/{index}"
        if len(kept_links) >= max_links:
            rejected.append({"path": path, "reason": "link_budget_exceeded"})
            continue
        if link.left == link.right:
            rejected.append({"path": path, "reason": "self_reference"})
            continue
        if link.left not in valid_claims or link.right not in valid_claims:
            rejected.append({"path": path, "reason": "unknown_member"})
            continue
        if not basis_valid(link.basis_ids):
            rejected.append({"path": path, "reason": "unknown_basis_id"})
            continue
        left_claim = valid_claims[link.left]
        right_claim = valid_claims[link.right]
        relation = link.relation
        effective_link = link
        if _is_cross_version([left_claim, right_claim], snapshot, policy) and relation in (
            "same_cause", "contradicts"
        ):
            effective_link = replace(
                link,
                relation="related",
                reason=(link.reason + " [cross-version downgraded to related]").strip(),
            )
            diagnostics.setdefault("downgraded_links", []).append(
                {"left": link.left, "right": link.right, "from": relation, "to": "related"}
            )
        kept_links.append(effective_link)
        referenced.update((link.left, link.right))

    accepted_links = kept_links

    # Analyst/host groups.
    if analysis is not None:
        for index, suggestion in enumerate(analysis.groups):
            add_group_from(suggestion, suggestion.origin, None, f"/analysis/groups/{index}")
    for index, suggestion in enumerate(bundle.host_groups):
        add_group_from(
            suggestion,
            "host",
            policy.grouping_policy or "host",
            f"/host_groups/{index}",
            count_as_analyst_reference=False,
        )

    # Analyst conflicts.
    if analysis is not None:
        for index, raw_conflict in enumerate(analysis.conflicts):
            path = f"/analysis/conflicts/{index}"
            sides: list[ConflictSide] = []
            side_ok = True
            for s_index, raw_side in enumerate(raw_conflict.sides):
                normalized_side = _normalize_side(
                    raw_side, valid_claims, option_ids, observation_ids
                )
                if normalized_side is None:
                    side_ok = False
                    rejected.append(
                        {
                            "path": f"{path}/sides/{s_index}",
                            "reason": "unknown_side_reference",
                        }
                    )
                    break
                sides.append(normalized_side)
            if not side_ok or len(sides) < 1:
                if side_ok:
                    rejected.append({"path": path, "reason": "missing_sides"})
                continue
            if not basis_valid(raw_conflict.basis_ids):
                rejected.append({"path": path, "reason": "unknown_basis_id"})
                continue
            sorted_sides = tuple(
                sorted(sides, key=lambda side: canonical_json(side.to_dict()))
            )
            claim_ids = sorted({cid for side in sides for cid in side.claim_ids})
            target_ref = raw_conflict.target_ref or (
                "claims:" + ",".join(claim_ids)
                if claim_ids
                else "conflict:" + canonical_digest([s.to_dict() for s in sorted_sides])[:12]
            )
            matter_id = matter_for_claims(claim_ids, target_ref)
            validation = "proposed"
            if raw_conflict.kind == "fact" and _conflict_sides_opposite(
                sides, valid_claims, snapshot, policy
            ):
                validation = "formal"
            conflict_id = stable_id(
                "conflict",
                {
                    "matter_id": matter_id,
                    "kind": raw_conflict.kind,
                    "target_ref": target_ref,
                    "sides": [side.to_dict() for side in sorted_sides],
                },
                input_hash,
            )
            accepted_conflicts.append(
                Conflict(
                    id=conflict_id,
                    kind=raw_conflict.kind,
                    origin="analyst_candidate",
                    matter_id=matter_id,
                    target_ref=target_ref,
                    validation=validation,
                    basis_ids=tuple(sorted(set(raw_conflict.basis_ids))),
                    sides=sorted_sides,
                    status="open",
                    rationale=(raw_conflict.rationale,) if raw_conflict.rationale else (),
                    history=(),
                )
            )
            referenced.update(claim_ids)

    # Analyst links of relation "contradicts" also become conflict candidates.
    for link in accepted_links:
        if link.relation != "contradicts":
            continue
        left_claim = valid_claims[link.left]
        right_claim = valid_claims[link.right]
        sides = (
            ConflictSide(claim_ids=(link.left,)),
            ConflictSide(claim_ids=(link.right,)),
        )
        matter_id = matter_for_claims([link.left, link.right], f"{link.left}|{link.right}")
        validation = (
            "formal"
            if _conflict_sides_opposite(sides, valid_claims, snapshot, policy)
            else "proposed"
        )
        target_ref = f"{link.left}|{link.right}"
        conflict_id = stable_id(
            "conflict",
            {
                "matter_id": matter_id,
                "kind": "fact",
                "target_ref": target_ref,
                "sides": [side.to_dict() for side in sides],
            },
            input_hash,
        )
        accepted_conflicts.append(
            Conflict(
                id=conflict_id,
                kind="fact",
                origin="analyst_candidate",
                matter_id=matter_id,
                target_ref=target_ref,
                validation=validation,
                basis_ids=tuple(sorted(set(link.basis_ids))),
                sides=sides,
                status="open",
                rationale=(link.reason or "analyst_contradicts_link",),
            )
        )

    # Challenges.
    if analysis is not None:
        for index, challenge in enumerate(analysis.challenges):
            path = f"/analysis/challenges/{index}"
            target_id = challenge.target_id
            if target_id in valid_claims or target_id in option_ids or target_id in observation_ids:
                accepted_challenges.append(
                    {
                        "target_id": target_id,
                        "condition": challenge.condition,
                        "statement": challenge.statement,
                        "evidence_requests": [canonical_copy(item) for item in challenge.evidence_requests],
                        "test": canonical_copy(challenge.test),
                    }
                )
                referenced.add(target_id)
            else:
                rejected.append(
                    {"path": path, "reason": "unknown_target", "target_id": target_id}
                )

    # Comparisons.
    if analysis is not None:
        for index, comparison in enumerate(analysis.comparisons):
            path = f"/analysis/comparisons/{index}"
            if comparison.option_id not in option_ids:
                rejected.append(
                    {"path": path, "reason": "unknown_option", "option_id": comparison.option_id}
                )
                continue
            criterion = snapshot.criterion_by_id(comparison.criterion_id)
            if criterion is None:
                # Comparisons may reference a claim-declared criterion id only when
                # it exists in the frozen snapshot.
                rejected.append(
                    {
                        "path": path,
                        "reason": "unknown_criterion",
                        "criterion_id": comparison.criterion_id,
                    }
                )
                continue
            if any(cid not in valid_claims for cid in comparison.claim_ids):
                rejected.append({"path": path, "reason": "unknown_claim_id"})
                continue
            assessment = comparison.assessment or ""
            normalized_assessment = assessment if assessment in (
                "met", "violated", "unknown", "not_applicable"
            ) else "unknown"
            accepted_comparisons.append(
                {
                    "option_id": comparison.option_id,
                    "criterion_id": comparison.criterion_id,
                    "claim_ids": sorted(set(comparison.claim_ids)),
                    "assessment": normalized_assessment,
                    "raw_assessment": assessment,
                    "assumptions": [canonical_copy(item) for item in comparison.assumptions],
                }
            )
            referenced.add(comparison.option_id)
            referenced.update(comparison.claim_ids)

    # Analyst open questions.
    if analysis is not None:
        for index, raw_question in enumerate(analysis.open_questions):
            path = f"/analysis/open_questions/{index}"
            if isinstance(raw_question, str):
                text = raw_question
                local_id = "aq" + canonical_digest(raw_question)[:8]
                criterion_id = None
                claim_ids: list[str] = []
                option_refs: list[str] = []
            elif isinstance(raw_question, Mapping):
                text_raw = raw_question.get("text", raw_question.get("question"))
                if not isinstance(text_raw, str) or not text_raw.strip():
                    rejected.append({"path": path, "reason": "invalid_question"})
                    continue
                text = text_raw
                local_id = raw_question.get("id", raw_question.get("local_id"))
                if not isinstance(local_id, str) or not local_id:
                    local_id = "aq" + canonical_digest(raw_question)[:8]
                criterion_id = raw_question.get("criterion_id")
                if criterion_id is not None and not isinstance(criterion_id, str):
                    criterion_id = None
                claim_raw = raw_question.get("claim_ids", [])
                if not isinstance(claim_raw, list) or not all(isinstance(x, str) for x in claim_raw):
                    rejected.append({"path": path, "reason": "invalid_question_claims"})
                    continue
                claim_ids = sorted(set(claim_raw))
                if any(cid not in valid_claims for cid in claim_ids):
                    rejected.append({"path": path, "reason": "unknown_question_claim"})
                    continue
                option_raw = raw_question.get("option_ids", [])
                if not isinstance(option_raw, list) or not all(isinstance(x, str) for x in option_raw):
                    rejected.append({"path": path, "reason": "invalid_question_options"})
                    continue
                option_refs = sorted(set(option_raw))
                if any(oid not in option_ids for oid in option_refs):
                    rejected.append({"path": path, "reason": "unknown_question_option"})
                    continue
            else:
                rejected.append({"path": path, "reason": "invalid_question"})
                continue
            if criterion_id is not None and snapshot.criterion_by_id(criterion_id) is None:
                rejected.append(
                    {"path": path, "reason": "unknown_criterion", "criterion_id": criterion_id}
                )
                continue
            accepted_questions.append(
                {
                    "origin": "analyst",
                    "source_id": "analyst",
                    "local_id": local_id,
                    "text": text,
                    "criterion_id": criterion_id,
                    "claim_ids": claim_ids,
                    "option_ids": option_refs,
                    "raw_ref": (analysis.to_dict().get("schema_version") or "analysis"),
                }
            )
            referenced.update(claim_ids)
            referenced.update(option_refs)

    # Proposed choice: record only after validating option refs (never auto-recommend).
    if analysis is not None and analysis.proposed_choice is not None:
        choice = analysis.proposed_choice
        valid_choice = True
        if isinstance(choice, str):
            valid_choice = choice in option_ids
        elif isinstance(choice, Mapping):
            opt = choice.get("option_id")
            valid_choice = isinstance(opt, str) and opt in option_ids
        if valid_choice:
            diagnostics["analyst_proposed_choice"] = canonical_copy(choice)
            if isinstance(choice, str):
                referenced.add(choice)
            elif isinstance(choice, Mapping) and isinstance(choice.get("option_id"), str):
                referenced.add(choice["option_id"])
        else:
            rejected.append(
                {"path": "/analysis/proposed_choice", "reason": "unknown_option"}
            )

    diagnostics["challenges"] = accepted_challenges
    diagnostics["comparisons"] = accepted_comparisons
    diagnostics["analyst_open_questions"] = accepted_questions
    diagnostics["accepted_links"] = [link_to_dict(item) for item in accepted_links]
    return _AcceptedSuggestions(
        groups=accepted_groups,
        links=accepted_links,
        conflicts=accepted_conflicts,
        challenges=accepted_challenges,
        comparisons=accepted_comparisons,
        open_questions=accepted_questions,
        referenced_ids=referenced,
        analyst_referenced_ids=set(referenced),
        analyst_status_note=None,
    )


def link_to_dict(link: AnalysisLink) -> dict[str, Any]:
    return {
        "left": link.left,
        "right": link.right,
        "relation": link.relation,
        "common_mechanism": link.common_mechanism,
        "basis_ids": list(link.basis_ids),
        "reason": link.reason,
    }


def _conflict_sides_opposite(
    sides: list[ConflictSide] | tuple[ConflictSide, ...],
    claims_by_id: Mapping[str, Claim],
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> bool:
    if len(sides) < 2:
        return False
    stances: set[str] = set()
    keys: set[tuple[Any, ...]] = set()
    for side in sides:
        if not side.claim_ids:
            return False
        side_stances: set[str] = set()
        for claim_id in side.claim_ids:
            claim = claims_by_id.get(claim_id)
            if claim is None:
                return False
            key = _formal_claim_key(claim, snapshot, policy)
            if key is None:
                return False
            keys.add(key)
            side_stances.add(claim.stance)
        if len(side_stances) != 1:
            return False
        stances.update(side_stances)
    if len(keys) != 1:
        return False
    return stances == {"affirm", "deny"}


def _ensure_synthetic_matter(
    matters: dict[str, _MatterBuilder],
    primary_matter: dict[str, str],
    snapshot: Snapshot,
    input_hash: str,
    kind: str,
    anchor: Any,
) -> str:
    matter_id = _default_matter_id(kind, anchor, input_hash)
    if matter_id not in matters:
        matters[matter_id] = _MatterBuilder(id=matter_id, kind=kind, anchor=anchor)
    return matter_id


# ---------------------------------------------------------------------------
# Conflict construction
# ---------------------------------------------------------------------------


def _host_formal_conflicts(
    valid_claims: list[Claim],
    claim_matters: Mapping[str, list[str]],
    primary_matter: Mapping[str, str],
    matters: dict[str, _MatterBuilder],
    snapshot: Snapshot,
    policy: ResolvedPolicy,
    input_hash: str,
) -> list[Conflict]:
    groups: dict[tuple[Any, ...], list[Claim]] = {}
    for claim in valid_claims:
        key = _formal_claim_key(claim, snapshot, policy)
        if key is None:
            continue
        # Only claims sharing an explicit target_id or identical anchor are
        # candidates; grouping by full formal key covers both.
        groups.setdefault(key, []).append(claim)
    conflicts: list[Conflict] = []
    for key in sorted(groups, key=lambda item: canonical_json(item)):
        claims = sorted(groups[key], key=lambda item: item.id)
        affirm = [claim for claim in claims if claim.stance == "affirm"]
        deny = [claim for claim in claims if claim.stance == "deny"]
        if not affirm or not deny:
            continue
        sides = (
            ConflictSide(claim_ids=tuple(claim.id for claim in affirm)),
            ConflictSide(claim_ids=tuple(claim.id for claim in deny)),
        )
        target_ref = key[0] or ("anchor:" + (key[5] or ""))
        claim_ids = [claim.id for claim in claims]
        matter_sets = [set(claim_matters.get(cid, [])) for cid in claim_ids]
        common = set.intersection(*matter_sets) if matter_sets and all(matter_sets) else set()
        if common:
            matter_id = sorted(common)[0]
        else:
            matter_id = primary_matter.get(claim_ids[0]) or _ensure_synthetic_matter(
                matters, primary_matter, snapshot, input_hash, "proposition", tuple(sorted(claim_ids))
            )
        kind = "tradeoff" if all(claim.claim_type == "preference" for claim in claims) else "fact"
        conflict_id = stable_id(
            "conflict",
            {
                "matter_id": matter_id,
                "kind": kind,
                "target_ref": target_ref,
                "sides": [side.to_dict() for side in sides],
            },
            input_hash,
        )
        conflicts.append(
            Conflict(
                id=conflict_id,
                kind=kind,
                origin="host_formal",
                matter_id=matter_id,
                target_ref=target_ref,
                validation="formal",
                basis_ids=tuple(sorted({claim.id for claim in claims})),
                sides=sides,
                status="open",
                rationale=("same_proposition_opposite_stance.v1", key[0] or key[5] or ""),
            )
        )
    return conflicts


# ---------------------------------------------------------------------------
# Main replay
# ---------------------------------------------------------------------------


def replay(
    bundle: ReplayBundle | Mapping[str, Any],
    *,
    revoked_group_ids: tuple[str, ...] | set[str] = (),
    profile_spec: Any = None,
    observation_provenance: str = OBSERVATION_PROVENANCE_UNVERIFIED,
) -> DecisionSet:
    from agent.deliberation.parse import parse_replay_bundle

    if observation_provenance not in _OBSERVATION_PROVENANCE_MODES:
        raise ValueError(
            f"unsupported observation_provenance {observation_provenance!r}; "
            f"expected one of {sorted(_OBSERVATION_PROVENANCE_MODES)}"
        )
    if not isinstance(bundle, ReplayBundle):
        bundle = parse_replay_bundle(bundle)
    _validate_versions(bundle)
    snapshot = bundle.snapshot
    policy = bundle.policy
    trusted_policy = getattr(profile_spec, "policy", None)
    resolved_profile_spec = getattr(profile_spec, "spec", profile_spec)
    if resolved_profile_spec is not None:
        if (
            policy.profile_id != getattr(resolved_profile_spec, "id", policy.profile_id)
            or policy.profile_version
            != getattr(resolved_profile_spec, "version", policy.profile_version)
        ):
            raise ValueError(
                "replay bundle policy profile id/version does not match profile_spec"
            )
    if trusted_policy is not None:
        bundle_data = policy.to_dict()
        trusted_data = trusted_policy.to_dict()
        if canonical_json(bundle_data) != canonical_json(trusted_data):
            differing = sorted(
                key
                for key in set(bundle_data) | set(trusted_data)
                if canonical_json(bundle_data.get(key)) != canonical_json(trusted_data.get(key))
            )
            raise ValueError(
                "replay bundle policy does not match trusted profile; differing field(s): "
                + ", ".join(differing)
            )
    elif resolved_profile_spec is not None:
        # ProfileSpec-only callers (offline fixtures) still get strict checks for
        # every declarative field carried by the spec itself.
        spec_limits = dict(getattr(resolved_profile_spec, "limits", {}) or {})
        spec_checks = {
            "profile_id": getattr(resolved_profile_spec, "id", None),
            "profile_version": getattr(resolved_profile_spec, "version", None),
            "object_ref_schema": getattr(resolved_profile_spec, "object_ref_schema", None),
            "object_text_reader": getattr(resolved_profile_spec, "object_text_reader", None),
            "search_scope": getattr(resolved_profile_spec, "search_scope", None),
            "object_kinds": list(getattr(resolved_profile_spec, "object_kinds", ()) or ()),
            "categories": list(getattr(resolved_profile_spec, "categories", ()) or ()),
            "impact_scale": list(getattr(resolved_profile_spec, "impact_scale", ()) or ()),
            "dispositions": list(getattr(resolved_profile_spec, "dispositions", ()) or ()),
            "report_template": getattr(resolved_profile_spec, "report_template", None),
            "grouping_policy": getattr(resolved_profile_spec, "grouping_policy", None),
            "verified_material_sources": list(
                getattr(resolved_profile_spec, "verified_material_sources", ()) or ()
            ),
            "profile_limits": spec_limits,
            "max_links": int(spec_limits.get("max_links", 24)),
            "max_group_members": int(spec_limits.get("max_group_members", 64)),
            "exact_key_experiment": False,
        }
        bundle_data = policy.to_dict()
        for field, expected in spec_checks.items():
            if expected is None or expected == [] or expected == {}:
                continue
            if canonical_json(bundle_data.get(field)) != canonical_json(expected):
                raise ValueError(
                    f"replay bundle policy field {field!r} does not match profile spec"
                )
        aliases = getattr(resolved_profile_spec, "object_aliases", None)
        if aliases is not None and canonical_json(policy.object_aliases) != canonical_json(dict(aliases)):
            raise ValueError("replay bundle policy field 'object_aliases' does not match profile spec")
        # ProfileSpec-only callers must not accept a tampered decision policy
        # (e.g. a dangerous fallback/grant) that the ResolvedProfile branch
        # would reject.
        spec_decision_policy = getattr(resolved_profile_spec, "decision_policy", None)
        if isinstance(spec_decision_policy, Mapping):
            try:
                expected_decision_policy = parse_decision_policy(
                    spec_decision_policy, path="profile.decision_policy"
                ).to_dict()
            except Exception as exc:  # noqa: BLE001 - malformed spec fails closed
                raise ValueError(
                    f"profile spec decision_policy is invalid: {exc}"
                ) from exc
            if canonical_json(bundle_data.get("decision_policy")) != canonical_json(
                expected_decision_policy
            ):
                raise ValueError(
                    "replay bundle policy field 'decision_policy' does not match profile spec"
                )
        elif isinstance(spec_decision_policy, str) and spec_decision_policy:
            # A string component reference cannot be resolved from a
            # ProfileSpec alone; fail closed rather than trusting self-declared
            # grants/fallback in an external bundle.
            raise ValueError(
                "replay bundle policy field 'decision_policy' references string component "
                f"{spec_decision_policy!r}; pass a ResolvedProfile to verify the resolved "
                "decision policy"
            )
        capabilities = {
            str(item)
            for item in (
                getattr(resolved_profile_spec, "evidence_capabilities", ()) or ()
            )
        }
        if capabilities:
            bundle_check_ids = {
                str(item.get("check_id"))
                for item in (bundle_data.get("checkers") or [])
                if isinstance(item, Mapping) and item.get("check_id")
            }
            if bundle_check_ids != capabilities:
                raise ValueError(
                    "replay bundle policy field 'checkers' does not match profile spec"
                )
        expected_digest = getattr(resolved_profile_spec, "digest", None)
        if isinstance(expected_digest, str) and expected_digest:
            if not policy.profile_digest or policy.profile_digest != expected_digest:
                raise ValueError(
                    "replay bundle policy field 'profile_digest' does not match profile spec"
                )
    profile_spec = resolved_profile_spec
    input_hash = snapshot.input_hash
    diagnostics: dict[str, Any] = {}

    # 1. Normalize passes and source identities.
    corpus = build_corpus(
        bundle.passes, snapshot, policy, profile_spec=profile_spec
    )
    diagnostics.update(corpus.diagnostics)
    diagnostics["omitted"] = list(corpus.omitted)

    # 2. Dedupe observations by identity, then enforce provenance policy:
    # offline/external bundles cannot prove self-reported trusted tiers.
    observations, ambiguous_obs = _dedupe_observations(
        bundle.observations, snapshot, policy, diagnostics
    )
    observations, provenance_downgraded = _apply_observation_provenance(
        observations, observation_provenance, diagnostics
    )
    diagnostics["provenance_downgraded_observations"] = provenance_downgraded

    # 3. Build active options list and matters.
    options_active = [
        option for option in corpus.options if not _is_isolated_option(option.id, corpus)
    ]
    matters_map, claim_matters, primary_matter = _build_matters(
        bundle, corpus, input_hash, policy, options_active
    )

    # 4. Validate analyst/host suggestions.
    suggestions = _validate_suggestions(
        bundle,
        corpus,
        observations,
        matters_map,
        claim_matters,
        primary_matter,
        input_hash,
        policy,
    )
    # _validate_suggestions writes accepted_links/rejected_suggestions into
    # corpus.diagnostics; merge them into the replay diagnostics snapshot.
    diagnostics.update(corpus.diagnostics)

    valid_original_ids = list(corpus.valid_original_participants)
    expected = bundle.expected_participants
    plan_known = expected is not None
    expected_ids: list[str] = []
    if expected is not None:
        expected_ids = [participant.id for participant in expected]
        if len(set(expected_ids)) != len(expected_ids):
            raise ValueError("expected_participants contains duplicate participant ids")
    unexpected = sorted(set(valid_original_ids) - set(expected_ids)) if plan_known else []
    if unexpected:
        diagnostics["unexpected_participants"] = unexpected

    # 5. Settle every claim and assertion.
    valid_claims = [claim for claim in corpus.claims if not _is_isolated_claim(claim)]
    claims_by_id = _claim_map(corpus.claims)
    option_ids = {option.id for option in options_active}
    option_local_lookup = {
        (option.source.participant_id, option.identifier): option.id
        for option in options_active
    }
    conclusions: list[Conclusion] = []
    pending_records: dict[tuple[Any, ...], dict[str, Any]] = {}
    evidence_conflicts: list[Conflict] = []
    lower_tier_conflicts: list[dict[str, Any]] = []
    assertion_settlements: dict[tuple[str, str], Any] = {}
    assertion_bindings: dict[tuple[str, str], tuple[EvidenceBinding, ...]] = {}
    pending_conclusions_claim_ids: set[str] = set()
    assertion_conclusion_by_key: dict[tuple[str, str], Conclusion] = {}
    conflict_by_identity: dict[str, Conflict] = {
        conflict.id: conflict for conflict in suggestions.conflicts
    }

    def add_pending(
        *,
        matter_id: str,
        target_kind: str,
        reason_code: str,
        gap_reasons: tuple[str, ...] = (),
        verification_next: tuple[str, ...] = (),
        human_required: bool = False,
        claim_id: str | None = None,
        assertion_id: str | None = None,
        conflict_id: str | None = None,
    ) -> None:
        target = (
            ("assertion", claim_id, assertion_id)
            if target_kind == "assertion"
            else ("conflict", conflict_id)
        )
        key = (matter_id, target, reason_code)
        existing = pending_records.get(key)
        if existing is None:
            pending_id = stable_id(
                "pending",
                {
                    "matter_id": matter_id,
                    "target_kind": target_kind,
                    "target": list(target),
                    "reason_code": reason_code,
                },
                input_hash,
            )
            pending_records[key] = {
                "id": pending_id,
                "matter_id": matter_id,
                "target_kind": target_kind,
                "reason_code": reason_code,
                "gap_reasons": set(gap_reasons),
                "verification_next": set(verification_next),
                "human_required": human_required,
                "claim_id": claim_id,
                "assertion_id": assertion_id,
                "conflict_id": conflict_id,
            }
        else:
            existing["gap_reasons"].update(gap_reasons)
            existing["verification_next"].update(verification_next)
            existing["human_required"] = existing["human_required"] or human_required

    def matter_for_claim(claim_id: str) -> str:
        return primary_matter.get(claim_id) or _ensure_synthetic_matter(
            matters_map,
            primary_matter,
            snapshot,
            input_hash,
            "proposition",
            (claim_id,),
        )

    def conclusion_id_for(
        *,
        kind: str,
        matter_id: str,
        criterion_id: str | None,
        option_id: str | None,
        axis: str,
        target_ref: str,
        claim_ids: tuple[str, ...],
        assertion_id: str | None = None,
        expected: str | None = None,
    ) -> str:
        parts: dict[str, Any] = {
            "kind": kind,
            "matter_id": matter_id,
            "criterion_id": criterion_id,
            "option_id": option_id,
            "axis": axis,
            "target_ref": target_ref,
            "claim_ids": list(sorted(claim_ids)),
        }
        if kind == "assertion":
            parts["assertion_id"] = assertion_id
            parts["expected"] = expected
        return stable_id("conclusion", parts, input_hash)

    claim_conflict_participation: dict[str, list[str]] = {}
    assertion_conflict_participation: dict[tuple[str, str], list[str]] = {}

    for claim in sorted(valid_claims, key=lambda item: item.id):
        matter_id = matter_for_claim(claim.id)
        option_id = _claim_option_id(claim, option_ids, snapshot, option_local_lookup)
        claim_valid_assertions = [
            assertion
            for assertion in claim.assertions
            if assertion.validation == "valid"
        ]
        invalid_assertions = [
            assertion
            for assertion in claim.assertions
            if assertion.validation != "valid"
        ]
        for assertion in invalid_assertions:
            add_pending(
                matter_id=matter_id,
                target_kind="assertion",
                reason_code="assertion_invalid",
                gap_reasons=assertion.gap_reasons,
                verification_next=(),
                human_required=True,
                claim_id=claim.id,
                assertion_id=assertion.assertion_id,
            )
        for assertion in claim_valid_assertions:
            bindings, settlement = bind_and_settle_assertion(
                claim, assertion, observations, snapshot, policy
            )
            assertion_bindings[(claim.id, assertion.assertion_id)] = bindings
            assertion_settlements[(claim.id, assertion.assertion_id)] = settlement
            key = assertion.assertion_key
            criterion_id = key.criterion_id or (
                sorted(claim.criterion_ids)[0] if claim.criterion_ids else None
            )
            assertion_ref = f"{claim.id}.{assertion.assertion_id}"
            axis = claim.claim_type
            conflict_ids: list[str] = []
            # Same-tier evidence conflict -> formal conflict + disputed.
            if settlement.same_tier_conflict is not None:
                payload = settlement.same_tier_conflict
                supports_ids = tuple(payload["supports_ids"])
                refutes_ids = tuple(payload["refutes_ids"])
                sides = (
                    ConflictSide(
                        claim_ids=(claim.id,),
                        assertion_ids=(assertion.assertion_id,),
                        evidence_ids=supports_ids,
                    ),
                    ConflictSide(
                        claim_ids=(claim.id,),
                        assertion_ids=(assertion.assertion_id,),
                        evidence_ids=refutes_ids,
                    ),
                )
                target_ref = assertion_ref
                conflict_id = stable_id(
                    "conflict",
                    {
                        "matter_id": matter_id,
                        "kind": "evidence",
                        "target_ref": target_ref,
                        "sides": [side.to_dict() for side in sorted(sides, key=lambda s: canonical_json(s.to_dict()))],
                    },
                    input_hash,
                )
                conflict = Conflict(
                    id=conflict_id,
                    kind="evidence",
                    origin="host_formal",
                    matter_id=matter_id,
                    target_ref=target_ref,
                    validation="formal",
                    basis_ids=_unique_sorted([*supports_ids, *refutes_ids]),
                    sides=sides,
                    status="open",
                    rationale=(
                        "same_tier_direct_evidence_conflict",
                        payload.get("tier", ""),
                        ",".join(payload.get("check_ids", [])),
                    ),
                )
                conflict_by_identity[conflict_id] = conflict
                evidence_conflicts.append(conflict)
                conflict_ids.append(conflict_id)
                claim_conflict_participation.setdefault(claim.id, []).append(conflict_id)
                assertion_conflict_participation.setdefault(
                    (claim.id, assertion.assertion_id), []
                ).append(conflict_id)
                add_pending(
                    matter_id=matter_id,
                    target_kind="conflict",
                    reason_code="disputed_evidence_conflict",
                    gap_reasons=("same_tier_evidence_conflict",),
                    verification_next=settlement.verification_next,
                    human_required=True,
                    conflict_id=conflict_id,
                )
            # Lower-tier conflict -> resolved formal record, context demotion only.
            if settlement.lower_tier_conflict is not None:
                payload = settlement.lower_tier_conflict
                adopted = tuple(payload["adopted_evidence_ids"])
                context_ids = tuple(payload["lower_tier_context_ids"])
                sides = (
                    ConflictSide(
                        claim_ids=(claim.id,),
                        assertion_ids=(assertion.assertion_id,),
                        evidence_ids=adopted,
                    ),
                    ConflictSide(
                        claim_ids=(claim.id,),
                        assertion_ids=(assertion.assertion_id,),
                        evidence_ids=context_ids,
                    ),
                )
                target_ref = assertion_ref
                conflict_id = stable_id(
                    "conflict",
                    {
                        "matter_id": matter_id,
                        "kind": "evidence",
                        "target_ref": target_ref,
                        "sides": [side.to_dict() for side in sorted(sides, key=lambda s: canonical_json(s.to_dict()))],
                    },
                    input_hash,
                )
                conflict = Conflict(
                    id=conflict_id,
                    kind="evidence",
                    origin="host_formal",
                    matter_id=matter_id,
                    target_ref=target_ref,
                    validation="formal",
                    basis_ids=_unique_sorted([*adopted, *context_ids]),
                    sides=sides,
                    status="resolved",
                    resolution={
                        "adopted_evidence_ids": list(adopted),
                        "adopted_tier": payload.get("adopted_tier"),
                        "lower_tier_effective_relation": "context",
                        "rule_id": "higher_tier_priority.v1",
                    },
                    rationale=("lower_tier_conflict", payload.get("reason", "")),
                    history=({"event": "resolved_by_tier_policy", "rule": "higher_tier_priority.v1"},),
                )
                conflict_by_identity[conflict_id] = conflict
                evidence_conflicts.append(conflict)
                conflict_ids.append(conflict_id)
                lower_tier_conflicts.append(
                    {
                        "claim_id": claim.id,
                        "assertion_id": assertion.assertion_id,
                        "conflict_id": conflict_id,
                        **payload,
                    }
                )
            bindings_view = assertion_evidence_rows(bindings)
            assertion_view = AssertionView(
                claim_id=claim.id,
                assertion_id=assertion.assertion_id,
                predicate=key.predicate,
                expected=assertion.expected,
                scope=canonical_copy(key.scope),
                params=canonical_copy(key.params),
                validation="valid",
                evidence=bindings_view,
                verification=settlement.verification,
                gap_reasons=settlement.gap_reasons,
                verification_next=settlement.verification_next,
                redactions=(),
            )
            human_required = settlement.verification == "disputed"
            conclusion = Conclusion(
                id=conclusion_id_for(
                    kind="assertion",
                    matter_id=matter_id,
                    criterion_id=criterion_id,
                    option_id=option_id,
                    axis=axis,
                    target_ref=assertion_ref,
                    claim_ids=(claim.id,),
                    assertion_id=assertion.assertion_id,
                    expected=assertion.expected,
                ),
                kind="assertion",
                matter_id=matter_id,
                target_ref=assertion_ref,
                criterion_id=criterion_id,
                option_id=option_id,
                claim_ids=(claim.id,),
                assertion_ids=(assertion.assertion_id,),
                expected=assertion.expected,
                raw_refs=_raw_ref_strings(claim),
                proposition=claim.statement,
                applies_when=normalize_condition(assertion.assertion_key.condition),
                axis=axis,
                gap_reasons=settlement.gap_reasons,
                verification=settlement.verification,
                display_status=settlement.display_status,
                assertion_view=assertion_view,
                impact=claim.impact,
                evidence_ids=settlement.evidence_ids,
                source_ids=_claim_source_ids([claim]),
                conflict_ids=tuple(sorted(conflict_ids)),
                rule_ids=settlement.rule_ids,
                rationale=tuple(claim.rationale),
                action="",
                verification_next=settlement.verification_next,
                human_required=human_required,
                decision_state="pending",
            )
            conclusions.append(conclusion)
            assertion_conclusion_by_key[(claim.id, assertion.assertion_id)] = conclusion
            # Pending records for assertions that still need verification.
            if settlement.verification in ("disputed", "likely_true", "likely_false", "unsubstantiated"):
                reason_code = {
                    "disputed": "disputed",
                    "likely_true": "likely_true",
                    "likely_false": "likely_false",
                    "unsubstantiated": "unsubstantiated",
                }[settlement.verification]
                add_pending(
                    matter_id=matter_id,
                    target_kind="assertion",
                    reason_code=reason_code,
                    gap_reasons=settlement.gap_reasons,
                    verification_next=settlement.verification_next,
                    human_required=settlement.verification == "disputed",
                    claim_id=claim.id,
                    assertion_id=assertion.assertion_id,
                )

        # Non-assertion claim conclusions (tradeoff/pending).
        if not claim.assertions or not claim_valid_assertions:
            kind = "pending"
            gap_reasons: list[str] = []
            if claim.assertions and not claim_valid_assertions:
                gap_reasons.append("assertion_invalid")
            else:
                gap_reasons.append("no_verifiable_assertion")
                if claim.stance in ("uncertain", "not_applicable"):
                    gap_reasons.append(f"stance_{claim.stance}")
                if claim.claim_type == "preference":
                    kind = "tradeoff"
                    gap_reasons.append("preference_tradeoff")
            if option_id is not None and claim.criterion_ids:
                kind = "tradeoff"
                gap_reasons.append("option_criterion_tradeoff")
            group_only = any(
                claim.id in group.members for group in suggestions.groups
            )
            if group_only and kind == "pending":
                gap_reasons.append("display_group_only")
            criterion_id = (
                sorted(claim.criterion_ids)[0] if claim.criterion_ids else None
            )
            axis = (
                "tradeoff"
                if kind == "tradeoff"
                else (claim.claim_type if claim.claim_type != "preference" else "preference")
            )
            target_ref = f"claim:{claim.id}"
            conclusion = Conclusion(
                id=conclusion_id_for(
                    kind=kind,
                    matter_id=matter_id,
                    criterion_id=criterion_id,
                    option_id=option_id,
                    axis=axis,
                    target_ref=target_ref,
                    claim_ids=(claim.id,),
                ),
                kind=kind,
                matter_id=matter_id,
                target_ref=target_ref,
                criterion_id=criterion_id,
                option_id=option_id,
                claim_ids=(claim.id,),
                assertion_ids=(),
                expected=None,
                raw_refs=_raw_ref_strings(claim),
                proposition=claim.statement,
                applies_when=normalize_condition(claim.condition),
                axis=axis,
                gap_reasons=tuple(dict.fromkeys(gap_reasons)),
                verification=None,
                display_status=None,
                assertion_view=None,
                impact=claim.impact,
                evidence_ids=(),
                source_ids=_claim_source_ids([claim]),
                conflict_ids=(),
                rule_ids=(),
                rationale=tuple(claim.rationale),
                action="",
                verification_next=(),
                human_required=False,
                decision_state="pending",
            )
            conclusions.append(conclusion)
            pending_conclusions_claim_ids.add(claim.id)

    # 6. Host formal claim conflicts + analyst link conflicts + analyst conflicts.
    host_conflicts = _host_formal_conflicts(
        valid_claims,
        claim_matters,
        primary_matter,
        matters_map,
        snapshot,
        policy,
        input_hash,
    )
    all_conflicts: dict[str, Conflict] = {}
    # Host formal claim conflicts first, but analyst conflict proposals with the
    # same identity may already exist; merge deterministically.
    for conflict in host_conflicts:
        all_conflicts[conflict.id] = conflict
    for conflict in suggestions.conflicts:
        existing = all_conflicts.get(conflict.id)
        if existing is not None:
            # Same identity -> merge provenance/history rather than overwrite.
            merged_origin = existing.origin if existing.origin == "host_formal" else conflict.origin
            merged_validation = "formal" if "formal" in {existing.validation, conflict.validation} else existing.validation
            rationale = tuple(sorted(set(existing.rationale) | set(conflict.rationale)))
            all_conflicts[conflict.id] = replace(
                existing,
                origin=merged_origin,
                validation=merged_validation,
                rationale=rationale,
                history=tuple(existing.history) + (
                    {"event": "merged_analyst_candidate", "origin": conflict.origin},
                ),
            )
        else:
            all_conflicts[conflict.id] = conflict
    for conflict in evidence_conflicts:
        existing = all_conflicts.get(conflict.id)
        if existing is not None:
            all_conflicts[conflict.id] = replace(
                existing,
                history=tuple(existing.history) + ({"event": "merged_evidence_record"},),
            )
        else:
            all_conflicts[conflict.id] = conflict

    # Deduplicate identical conflict identity conflicts (same id but different
    # content should never overwrite silently): report as diagnostics.
    conflict_id_groups: dict[str, list[Conflict]] = {}
    for conflict in (
        [*host_conflicts, *suggestions.conflicts, *evidence_conflicts]
    ):
        conflict_id_groups.setdefault(conflict.id, []).append(conflict)
    for cid, entries in conflict_id_groups.items():
        digests = {canonical_digest(entry.to_dict()) for entry in entries}
        if len(digests) > 1:
            diagnostics.setdefault("conflicting_conflict_identities", []).append(
                {"conflict_id": cid, "variants": len(entries)}
            )
    active_conflicts = sorted(all_conflicts.values(), key=lambda item: item.id)

    # Attach conflict IDs to claim-participating conclusions and pending records.
    conflict_claim_ids: dict[str, set[str]] = {}
    conflict_assertion_keys: dict[tuple[str, str], set[str]] = {}
    for conflict in active_conflicts:
        for side in conflict.sides:
            for cid in side.claim_ids:
                conflict_claim_ids.setdefault(cid, set()).add(conflict.id)
            for aid in side.assertion_ids:
                # Assertion IDs may be claim-scoped (claim.assertion) or bare local.
                if "." in aid:
                    claim_part, assertion_part = aid.split(".", 1)
                    conflict_assertion_keys.setdefault(
                        (claim_part, assertion_part), set()
                    ).add(conflict.id)
                else:
                    for cid in side.claim_ids:
                        conflict_assertion_keys.setdefault((cid, aid), set()).add(
                            conflict.id
                        )
    # Include evidence conflict participation recorded during settlement.
    for cid, ids in claim_conflict_participation.items():
        conflict_claim_ids.setdefault(cid, set()).update(ids)
    for key, ids in assertion_conflict_participation.items():
        conflict_assertion_keys.setdefault(key, set()).update(ids)

    # Mark open unresolved conflicts as human_required and add pending records.
    conflict_human_claim_ids: set[str] = set()
    for conflict in active_conflicts:
        if conflict.validation == "rejected":
            continue
        if conflict.status in ("open", "escalated"):
            for side in conflict.sides:
                conflict_human_claim_ids.update(side.claim_ids)
            if conflict.kind in ("tradeoff", "impact", "scope", "incompatible") or conflict.validation == "formal":
                if conflict.kind == "evidence":
                    reason_code = "disputed_evidence_conflict"
                    gap = ("same_tier_evidence_conflict",)
                else:
                    reason_code = f"{conflict.validation}_{conflict.kind}_conflict"
                    gap = (f"{conflict.kind}_conflict",)
                add_pending(
                    matter_id=conflict.matter_id,
                    target_kind="conflict",
                    reason_code=reason_code,
                    gap_reasons=gap,
                    verification_next=(),
                    human_required=True,
                    conflict_id=conflict.id,
                )

    # Tradeoff/pending conclusions for conflicts spanning claims without assertions.
    for conflict in active_conflicts:
        if conflict.validation == "rejected":
            continue
        if conflict.status not in ("open", "escalated"):
            continue
        if conflict.kind not in ("tradeoff", "impact", "scope", "incompatible"):
            continue
        side_claims = [
            claims_by_id[cid]
            for side in conflict.sides
            for cid in side.claim_ids
            if cid in claims_by_id
        ]
        if not side_claims:
            continue
        side_claim_ids = tuple(sorted({claim.id for claim in side_claims}))
        # Only add a multi-claim tradeoff conclusion when claims have no valid
        # assertion conclusion of their own; verified fact conclusions coexist.
        if all(
            claims_by_id[cid].assertions
            and any(a.validation == "valid" for a in claims_by_id[cid].assertions)
            for cid in side_claim_ids
        ):
            continue
        matter_id = conflict.matter_id
        target_ref = conflict.id
        axis = conflict.kind
        conclusion = Conclusion(
            id=conclusion_id_for(
                kind="tradeoff",
                matter_id=matter_id,
                criterion_id=None,
                option_id=None,
                axis=axis,
                target_ref=target_ref,
                claim_ids=side_claim_ids,
            ),
            kind="tradeoff",
            matter_id=matter_id,
            target_ref=target_ref,
            claim_ids=side_claim_ids,
            assertion_ids=(),
            expected=None,
            raw_refs=_claim_raw_refs(side_claims),
            proposition=_claim_statements(side_claims) or conflict.target_ref,
            applies_when="",
            axis=axis,
            gap_reasons=(f"{conflict.kind}_conflict",),
            verification=None,
            display_status=None,
            assertion_view=None,
            evidence_ids=_unique_sorted(
                eid for side in conflict.sides for eid in side.evidence_ids
            ),
            source_ids=_claim_source_ids(side_claims),
            conflict_ids=(conflict.id,),
            rule_ids=("tradeoff_axis.v1",),
            rationale=tuple(conflict.rationale),
            action="",
            verification_next=(),
            human_required=True,
            decision_state="pending",
        )
        conclusions.append(conclusion)

    # 7. Rebuild final conclusions with conflict ids/human_required/grouping ids.
    active_conflicts_by_id = {conflict.id: conflict for conflict in active_conflicts}
    enriched_conclusions: list[Conclusion] = []
    for conclusion in conclusions:
        conflict_ids = set(conclusion.conflict_ids)
        for cid in conclusion.claim_ids:
            conflict_ids.update(conflict_claim_ids.get(cid, set()))
        for aid in conclusion.assertion_ids:
            for cid in conclusion.claim_ids:
                conflict_ids.update(conflict_assertion_keys.get((cid, aid), set()))
        if conclusion.kind == "assertion":
            bare_assertion = conclusion.target_ref.split(".")[-1]
            for cid in conclusion.claim_ids:
                conflict_ids.update(
                    conflict_assertion_keys.get((cid, bare_assertion), set())
                )
        human_required = conclusion.human_required or any(
            cid in conflict_human_claim_ids for cid in conclusion.claim_ids
        )
        for conflict_id in conflict_ids:
            conflict = active_conflicts_by_id.get(conflict_id)
            if conflict is not None and conflict.kind in (
                "tradeoff", "impact", "scope", "incompatible"
            ) and conflict.validation != "rejected":
                human_required = True
        enriched_conclusions.append(
            replace(
                conclusion,
                conflict_ids=tuple(sorted(conflict_ids)),
                human_required=human_required,
            )
        )
    conclusions = enriched_conclusions
    conclusions.sort(key=lambda item: item.id)

    # 8. Questions (input + participant + analyst).
    questions: list[Question] = []
    question_seen: set[str] = set()

    def add_question(
        *,
        matter_id: str,
        origin: str,
        source_id: str,
        local_id: str,
        text: str,
        claim_ids: tuple[str, ...] = (),
        criterion_id: str | None = None,
        option_ids: tuple[str, ...] = (),
        status: str = "open",
        answer_ref: str | None = None,
    ) -> None:
        qid = stable_id(
            "question",
            {
                "matter_id": matter_id,
                "origin": origin,
                "source_id": source_id,
                "local_id": local_id,
            },
            input_hash,
        )
        if qid in question_seen:
            return
        question_seen.add(qid)
        questions.append(
            Question(
                id=qid,
                matter_id=matter_id,
                origin=origin,
                source_id=source_id,
                local_id=local_id,
                text=text,
                claim_ids=tuple(sorted(set(claim_ids))),
                criterion_id=criterion_id,
                option_ids=tuple(sorted(set(option_ids))),
                status=status,
                answer_ref=answer_ref,
            )
        )

    def question_matter_for(
        criterion_id: str | None,
        claim_ids: tuple[str, ...],
        option_ids: tuple[str, ...],
        anchor_ref: str,
    ) -> str:
        if criterion_id:
            criterion_matter = None
            for matter in matters_map.values():
                if matter.kind == "criterion" and matter.anchor == criterion_id:
                    criterion_matter = matter.id
                    break
            if criterion_matter:
                return criterion_matter
        if claim_ids and primary_matter.get(claim_ids[0]):
            return primary_matter[claim_ids[0]]
        if option_ids:
            for matter in matters_map.values():
                if matter.kind == "option_group":
                    return matter.id
        return _ensure_synthetic_matter(
            matters_map,
            primary_matter,
            snapshot,
            input_hash,
            "question",
            anchor_ref,
        )

    # Input questions (snapshot.questions).
    for index, raw_question in enumerate(snapshot.questions):
        if isinstance(raw_question, str):
            text = raw_question
            ref = "input_q_" + canonical_digest(raw_question)[:8]
            local_id = ref
            criterion_id = None
            claim_refs: tuple[str, ...] = ()
            option_refs: tuple[str, ...] = ()
            status = "open"
            answer_ref = None
        elif isinstance(raw_question, Mapping):
            text = raw_question.get("text", raw_question.get("question", ""))
            if not isinstance(text, str) or not text.strip():
                diagnostics.setdefault("rejected_input_questions", []).append(
                    {"index": index, "reason": "missing_text"}
                )
                continue
            item_id = raw_question.get("id", raw_question.get("local_id", raw_question.get("ref")))
            if not isinstance(item_id, str) or not item_id:
                item_id = "input_q_" + canonical_digest(raw_question)[:8]
            ref = str(raw_question.get("ref") or item_id)
            local_id = str(item_id)
            criterion_id = raw_question.get("criterion_id")
            if criterion_id is not None and not isinstance(criterion_id, str):
                criterion_id = None
            claim_raw = raw_question.get("claim_ids", [])
            claim_ids_list: list[str] = []
            if isinstance(claim_raw, list):
                for item in claim_raw:
                    if isinstance(item, str) and item in {
                        c.id for c in valid_claims
                    }:
                        claim_ids_list.append(item)
                    elif isinstance(item, str) and item in claims_by_id:
                        # input-side local/ambiguous reference: do not confirm
                        # ambiguous claim ids; record warning.
                        diagnostics.setdefault("ignored_question_claims", []).append(
                            {"question": local_id, "claim_id": item}
                        )
            claim_refs = tuple(sorted(set(claim_ids_list)))
            option_raw = raw_question.get("option_ids", [])
            option_refs = (
                tuple(sorted({o for o in option_raw if isinstance(o, str) and o in option_ids}))
                if isinstance(option_raw, list)
                else ()
            )
            status = raw_question.get("status", "open")
            if status not in ("open", "answered"):
                status = "open"
            answer_ref = raw_question.get("answer_ref")
            if answer_ref is not None and not isinstance(answer_ref, str):
                answer_ref = None
        else:
            diagnostics.setdefault("rejected_input_questions", []).append(
                {"index": index, "reason": "invalid_question"}
            )
            continue
        matter_id = question_matter_for(criterion_id, claim_refs, option_refs, ref)
        add_question(
            matter_id=matter_id,
            origin="input",
            source_id="input",
            local_id=local_id,
            text=text,
            claim_ids=claim_refs,
            criterion_id=criterion_id,
            option_ids=option_refs,
            status=status,
            answer_ref=answer_ref,
        )

    # Participant questions.
    for pq in sorted(
        corpus.questions,
        key=lambda item: (item.participant_id, item.local_id, item.pointer or ""),
    ):
        resolved_claim_ids: list[str] = []
        for local_claim_id in pq.claim_local_ids:
            source_id = stable_id(
                "claim",
                {"participant_id": pq.participant_id, "local_id": local_claim_id},
                input_hash,
            )
            if source_id in {claim.id for claim in valid_claims}:
                resolved_claim_ids.append(source_id)
            else:
                # Try local identifier match for this participant first.
                matches = [
                    claim.id
                    for claim in valid_claims
                    if claim.identifier == local_claim_id
                    and claim.source.participant_id == pq.participant_id
                ]
                if len(matches) == 1:
                    resolved_claim_ids.append(matches[0])
                else:
                    diagnostics.setdefault("ignored_question_claims", []).append(
                        {
                            "participant_id": pq.participant_id,
                            "local_question_id": pq.local_id,
                            "claim_id": local_claim_id,
                        }
                    )
        claim_refs = tuple(sorted(set(resolved_claim_ids)))
        matter_id = question_matter_for(
            pq.criterion_id,
            claim_refs,
            (),
            f"participant:{pq.participant_id}:{pq.local_id}",
        )
        add_question(
            matter_id=matter_id,
            origin="participant",
            source_id=pq.participant_id,
            local_id=pq.local_id,
            text=pq.text,
            claim_ids=claim_refs,
            criterion_id=pq.criterion_id,
        )

    # Analyst open questions.
    for aq in suggestions.open_questions:
        matter_id = question_matter_for(
            aq.get("criterion_id"),
            tuple(aq.get("claim_ids", ())),
            tuple(aq.get("option_ids", ())),
            f"analyst:{aq.get('local_id')}",
        )
        add_question(
            matter_id=matter_id,
            origin="analyst",
            source_id="analyst",
            local_id=str(aq["local_id"]),
            text=str(aq["text"]),
            claim_ids=tuple(aq.get("claim_ids", ())),
            criterion_id=aq.get("criterion_id"),
            option_ids=tuple(aq.get("option_ids", ())),
        )

    questions.sort(key=lambda item: item.id)

    # 9. DisplayGroups + attach grouping ids.
    groups = sorted(suggestions.groups, key=lambda item: item.id)
    revoked = set(revoked_group_ids)
    if revoked:
        groups = [group for group in groups if group.id not in revoked]
    group_by_claim: dict[str, list[str]] = {}
    for group in groups:
        for member in group.members:
            group_by_claim.setdefault(member, []).append(group.id)
    enriched = []
    for conclusion in conclusions:
        gids = sorted(
            {
                gid
                for cid in conclusion.claim_ids
                for gid in group_by_claim.get(cid, [])
            }
        )
        enriched.append(replace(conclusion, grouping_ids=tuple(gids)))
    conclusions = enriched

    # 10. Coverage / completeness / missing denominator reconciliation.
    missing: list[dict[str, Any]] = []
    coverage = _compute_coverage(
        bundle,
        corpus,
        valid_claims,
        observations,
        conclusions,
        active_conflicts,
        questions,
        pending_records,
    )
    required_check_results = _evaluate_required_checks(
        bundle,
        observations,
        snapshot,
        policy,
        {claim.id: claim for claim in corpus.claims},
    )
    coverage["required_checks"] = {
        "total": len(bundle.required_checks),
        "required_total": required_check_results["required_total"],
        "satisfied": required_check_results["satisfied"],
        "failed": required_check_results["failed"],
        "optional_missing": required_check_results["optional_missing"],
        "checks_covered": f"{required_check_results['satisfied']}/{required_check_results['required_total']}",
        "details": required_check_results["details"],
    }
    for gap in required_check_results["missing"]:
        if gap.get("required", True):
            missing.append(gap)
    coverage["optional_checks"] = required_check_results["optional_gaps"]

    valid_original_set = set(valid_original_ids)
    if plan_known:
        for participant in expected or ():
            if participant.id not in valid_original_set:
                related = [
                    norm
                    for norm in corpus.pass_normalizations
                    if norm.opinion.source.participant_id == participant.id
                ]
                if related:
                    reason = related[0].status
                    if related[0].reasons:
                        reason = ",".join(related[0].reasons)
                else:
                    reason = "no_pass"
                missing.append(
                    {
                        "kind": "participant",
                        "participant_id": participant.id,
                        "role": participant.role,
                        "required": True,
                        "reason": reason,
                    }
                )
    else:
        missing.append(
            {
                "kind": "plan_missing",
                "required": False,
                "reason": "expected_participants missing; coverage cannot be determined from received passes",
            }
        )

    # Analyst status / coverage gaps.
    legal_empty_review = bool(valid_original_ids) and all(
        participant in corpus.legal_empty_participants
        and not corpus.claims
        and not corpus.options
        for participant in valid_original_ids
    )
    analyst_gap = _analyst_missing_gap(bundle, legal_empty_review)
    if analyst_gap is not None:
        missing.append(analyst_gap)
    duplicate_conflicts = diagnostics.get("duplicate_source_id_conflicts") or []
    if duplicate_conflicts:
        missing.append(
            {
                "kind": "duplicate_source_id_conflict",
                "required": True,
                "reason": "duplicate source claim/option ids with differing content were isolated",
                "detail": canonical_copy(duplicate_conflicts),
            }
        )
    coverage["analyst"] = {
        "planned": bundle.analyst.planned,
        "status": bundle.analyst.status,
        "reason": bundle.analyst.reason,
        "legal_empty_review": legal_empty_review,
        "coverage": canonical_copy(bundle.analyst.coverage),
    }

    stop_reason = (bundle.stop_reason or "").strip().lower()
    cancelled = stop_reason in ("cancelled", "canceled", "user_cancelled") or stop_reason.startswith(
        "cancelled:"
    )
    if cancelled:
        completeness = "cancelled"
    elif not valid_original_ids:
        completeness = "insufficient"
    elif missing:
        completeness = "partial"
    else:
        completeness = "complete"

    # 11. unassigned / unmentioned_by_analyst.
    unassigned_ids: set[str] = set()
    conclusion_claim_ids = {
        cid for conclusion in conclusions for cid in conclusion.claim_ids
    }
    pending_claim_ids = {
        pending["claim_id"]
        for pending in pending_records.values()
        if pending.get("claim_id")
    }
    conflict_side_claim_ids = {
        cid
        for conflict in active_conflicts
        if conflict.validation != "rejected"
        for side in conflict.sides
        for cid in side.claim_ids
    }
    group_member_ids = {member for group in groups for member in group.members}
    for claim in corpus.claims:
        if _is_isolated_claim(claim):
            unassigned_ids.add(claim.id)
            continue
        assigned = (
            claim.id in conclusion_claim_ids
            or claim.id in pending_claim_ids
            or claim.id in conflict_side_claim_ids
            or claim.id in group_member_ids
        )
        if not assigned:
            unassigned_ids.add(claim.id)
    option_assigned_ids = {
        conclusion.option_id
        for conclusion in conclusions
        if conclusion.option_id is not None
    }
    option_assigned_ids.update(
        comp["option_id"] for comp in suggestions.comparisons
    )
    for conflict in active_conflicts:
        if conflict.validation == "rejected":
            continue
        for side in conflict.sides:
            option_assigned_ids.update(
                cid for cid in side.claim_ids if cid in option_ids
            )
    for option in corpus.options:
        if _is_isolated_option(option.id, corpus):
            unassigned_ids.add(option.id)
        elif option.id not in option_assigned_ids:
            unassigned_ids.add(option.id)

    valid_item_ids: set[str] = {claim.id for claim in valid_claims} | option_ids
    referenced_by_analyst = suggestions.analyst_referenced_ids & valid_item_ids
    unmentioned = sorted(valid_item_ids - referenced_by_analyst)
    coverage["unmentioned_by_analyst"] = len(unmentioned)
    coverage["unassigned"] = len(unassigned_ids)

    # 12. Dissent entries from active conflicts (both sides preserved).
    dissent: list[Dissent] = []
    dissent_seen: set[str] = set()
    for conflict in active_conflicts:
        if conflict.validation == "rejected":
            continue
        for side in conflict.sides:
            side_claim_ids = tuple(sorted(set(side.claim_ids)))
            side_assertions = tuple(sorted(set(side.assertion_ids)))
            source_ids = _unique_sorted(
                claims_by_id[cid].source.participant_id
                for cid in side_claim_ids
                if cid in claims_by_id
            )
            verification = None
            for cid in side_claim_ids:
                for aid in side_assertions:
                    bare = aid.split(".", 1)[-1]
                    settlement = assertion_settlements.get((cid, bare))
                    if settlement is not None:
                        verification = settlement.verification
                        break
                if verification is not None:
                    break
            dissent_id = stable_id(
                "dissent",
                {
                    "matter_id": conflict.matter_id,
                    "conflict_id": conflict.id,
                    "side": side.to_dict(),
                    "reason": f"{conflict.kind}_conflict_side",
                },
                input_hash,
            )
            if dissent_id in dissent_seen:
                continue
            dissent_seen.add(dissent_id)
            dissent.append(
                Dissent(
                    id=dissent_id,
                    matter_id=conflict.matter_id,
                    claim_ids=side_claim_ids,
                    assertion_ids=side_assertions,
                    source_ids=source_ids,
                    reason=f"{conflict.kind}_conflict_side",
                    verification=verification,
                )
            )
    dissent.sort(key=lambda item: item.id)

    # Attach dissent ids to conclusions (claim match).
    claim_dissent: dict[str, list[str]] = {}
    for entry in dissent:
        for cid in entry.claim_ids:
            claim_dissent.setdefault(cid, []).append(entry.id)
    conclusions = [
        replace(
            conclusion,
            dissent_ids=tuple(
                sorted(
                    {
                        did
                        for cid in conclusion.claim_ids
                        for did in claim_dissent.get(cid, [])
                    }
                )
            ),
        )
        for conclusion in conclusions
    ]

    # 13. Pending records finalize + attach to matters.
    pending_list: list[Pending] = []
    for entry in pending_records.values():
        pending_list.append(
            Pending(
                id=entry["id"],
                matter_id=entry["matter_id"],
                target_kind=entry["target_kind"],
                reason_code=entry["reason_code"],
                gap_reasons=tuple(sorted(entry["gap_reasons"])),
                verification_next=tuple(sorted(entry["verification_next"])),
                human_required=bool(entry["human_required"]),
                claim_id=entry.get("claim_id"),
                assertion_id=entry.get("assertion_id"),
                conflict_id=entry.get("conflict_id"),
            )
        )
    pending_list.sort(key=lambda item: item.id)

    # 14. Matter projections (positions, ids).
    matters = _finalize_matters(
        matters_map,
        valid_claims,
        options_active,
        conclusions,
        active_conflicts,
        pending_list,
        questions,
        groups,
        observations,
        claims_by_id,
        claim_matters,
        snapshot=snapshot,
        option_local_lookup=option_local_lookup,
    )

    # 15. Diagnostics normalization.
    diagnostics["lower_tier_conflicts"] = sorted(
        lower_tier_conflicts,
        key=lambda item: (item.get("claim_id", ""), item.get("assertion_id", ""), item.get("conflict_id", "")),
    )
    diagnostics["same_tier_conflicts"] = sorted(
        {
            c.id: c.to_dict()
            for c in evidence_conflicts
            if c.status == "open" and c.kind == "evidence"
        }.values(),
        key=lambda item: item["id"],
    )
    diagnostics["duplicate_observation_conflicts"] = list(
        diagnostics.get("duplicate_observation_conflicts", [])
    )
    diagnostics["ambiguous_observation_ids"] = sorted(ambiguous_obs)
    diagnostics["stop_reason"] = bundle.stop_reason
    diagnostics["profile_id"] = policy.profile_id
    diagnostics["profile_version"] = policy.profile_version
    diagnostics["profile_digest"] = policy.profile_digest
    diagnostics["expected_participants_known"] = plan_known
    diagnostics["valid_original_participants"] = valid_original_ids
    diagnostics["legal_empty_review"] = legal_empty_review
    if bundle.analysis is not None:
        diagnostics["analyst_omitted_ids"] = sorted(set(bundle.analysis.omitted_ids))
        diagnostics["analysis_present"] = True
    else:
        diagnostics["analysis_present"] = False
        diagnostics["analyst_absent_note"] = (
            "analyst output absent; all valid items are listed as unmentioned_by_analyst"
        )
    # Remove unused / duplicate diagnostics bookkeeping keys in a canonical shape.
    diagnostics["duplicate_source_id_conflicts"] = sorted(
        diagnostics.get("duplicate_source_id_conflicts", []),
        key=lambda item: (
            item.get("participant_id", ""),
            item.get("local_claim_id", item.get("local_option_id", "")),
        ),
    )
    diagnostics["rejected_suggestions"] = sorted(
        diagnostics.get("rejected_suggestions", []),
        key=lambda item: canonical_json(item),
    )
    diagnostics["invalid_assertions"] = sorted(
        diagnostics.get("invalid_assertions", []),
        key=lambda item: (item.get("claim_id", ""), item.get("assertion_id", "")),
    )
    diagnostics["pass_errors"] = {
        key: value for key, value in sorted(diagnostics.get("pass_errors", {}).items())
    }
    diagnostics["verified_originals"] = len(valid_original_ids)
    diagnostics["plan_known"] = plan_known

    # Coverage final numbers.
    coverage.update(
        {
            "expected_participants": len(expected) if plan_known else None,
            "valid_originals": len(valid_original_ids),
            "missing_count": len(missing),
        }
    )

    # Ensure every non-isolated valid claim has a disposition bucket.
    accounted_claim_ids = conclusion_claim_ids | pending_claim_ids | conflict_side_claim_ids
    for claim in valid_claims:
        if claim.id not in accounted_claim_ids and claim.id not in unassigned_ids:
            unassigned_ids.add(claim.id)
    unmentioned = sorted(unmentioned)
    unassigned_sorted = sorted(unassigned_ids)

    decisions = DecisionSet(
        matters=tuple(matters),
        claims=tuple(sorted(corpus.claims, key=lambda item: item.id)),
        options=tuple(sorted(corpus.options, key=lambda item: item.id)),
        observations=tuple(observations),
        conclusions=tuple(sorted(conclusions, key=lambda item: item.id)),
        groups=tuple(groups),
        conflicts=tuple(active_conflicts),
        dissent=tuple(dissent),
        questions=tuple(questions),
        pending=tuple(pending_list),
        unassigned=tuple(unassigned_sorted),
        unmentioned_by_analyst=tuple(unmentioned),
        coverage=coverage,
        missing=tuple(sorted(missing, key=lambda item: canonical_json(item))),
        completeness=completeness,
        diagnostics=diagnostics,
        input_hash=input_hash,
        policy=policy,
        snapshot=snapshot,
    )
    return decisions


def _compute_coverage(
    bundle: ReplayBundle,
    corpus: NormalizedCorpus,
    valid_claims: list[Claim],
    observations: tuple[Observation, ...],
    conclusions: list[Conclusion],
    conflicts: list[Conflict],
    questions: list[Question],
    pending_records: Mapping[tuple[Any, ...], dict[str, Any]],
) -> dict[str, Any]:
    valid_original_ids = corpus.valid_original_participants
    return {
        "valid_originals": len(valid_original_ids),
        # Delivery-order/duplicate invariant: count unique participants, not
        # raw duplicate deliveries (same-content duplicate passes are deduped).
        "passes_received": len(
            {item.opinion.source.participant_id for item in corpus.pass_normalizations}
        ),
        "passes_completed": len(
            {
                item.opinion.source.participant_id
                for item in corpus.pass_normalizations
                if item.valid_original
            }
        ),
        "legal_empty_originals": len(corpus.legal_empty_participants),
        "claims": len(valid_claims),
        "claims_total_including_isolated": len(corpus.claims),
        "options": len(corpus.options),
        "observations": len(observations),
        "conclusions": len(conclusions),
        "conflicts": len(conflicts),
        "questions": len(questions),
        "pending": len(pending_records),
    }


def _evaluate_required_checks(
    bundle: ReplayBundle,
    observations: tuple[Observation, ...],
    snapshot: Snapshot,
    policy: ResolvedPolicy,
    claims_by_id: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    optional_gaps: list[dict[str, Any]] = []
    satisfied = 0
    failed = 0
    required_total = 0
    optional_missing = 0
    for index, check in enumerate(bundle.required_checks):
        is_required = bool(check.required)
        if is_required:
            required_total += 1
        checker = policy.checker(check.check_id, check.checker_version)
        criterion_id = check.criterion_id
        if (
            criterion_id is None
            and isinstance(check.reason, str)
            and check.reason.startswith("criterion:")
        ):
            criterion_id = check.reason.split(":", 1)[1].strip() or None
        targetless = (
            check.target_claim_id is None
            and check.target_assertion_id is None
            and check.assertion_key is None
            and criterion_id is None
        )
        candidates: list[Observation] = []
        for obs in observations:
            if obs.check_id != check.check_id:
                continue
            if checker is None:
                # A required check whose checker is not registered cannot be
                # satisfied by self-declared observations.
                continue
            if obs.checker_version != checker.checker_version:
                continue
            if check.checker_version and obs.checker_version != check.checker_version:
                continue
            if obs.input_hash != snapshot.input_hash:
                continue
            if obs.source_tier == "trusted_checker":
                if obs.issuer != check.check_id:
                    continue
            elif obs.source_tier == "verified_material":
                if (
                    not obs.issuer
                    or obs.issuer != check.check_id
                    or obs.issuer not in policy.verified_material_sources
                ):
                    continue
            else:
                # user_supplied / model_claim can never satisfy a required check.
                continue
            if targetless:
                # Required checks must name a criterion/claim/assertion target;
                # targetless checks are never satisfied implicitly.
                continue
            if criterion_id is not None:
                key_criterion = (
                    obs.assertion_key.criterion_id
                    if obs.assertion_key is not None
                    else None
                )
                claim = (
                    claims_by_id.get(obs.target_claim_id)
                    if claims_by_id is not None and obs.target_claim_id
                    else None
                )
                if key_criterion != criterion_id and not (
                    claim is not None and criterion_id in claim.criterion_ids
                ):
                    continue
            if check.target_claim_id is not None:
                if obs.target_claim_id != check.target_claim_id:
                    continue
            if check.target_assertion_id is not None:
                if obs.target_assertion_id != check.target_assertion_id:
                    continue
            if check.predicate is not None:
                if obs.assertion_key is None or obs.assertion_key.predicate != check.predicate:
                    continue
            if check.assertion_key is not None:
                if obs.assertion_key is None:
                    continue
                if canonical_json(_canonical_key_dict(obs.assertion_key, snapshot, policy)) != canonical_json(
                    _canonical_key_dict(check.assertion_key, snapshot, policy)
                ):
                    continue
                if check.predicate is None:
                    pass
            candidates.append(obs)
        rejected_ids = sorted(
            obs.id
            for obs in observations
            if obs.check_id == check.check_id and obs not in candidates
        )
        ok_obs = [
            obs for obs in candidates
            if obs.status == "ok" and obs.relation in ("supports", "refutes")
        ]
        if checker is None:
            status = "checker_not_registered"
            outcome = "failed"
        elif targetless:
            status = "missing_target"
            outcome = "failed"
        elif ok_obs:
            status = "satisfied"
            outcome = "satisfied"
        elif candidates:
            status = "failed"
            outcome = "failed"
        else:
            status = "not_run"
            outcome = "missing"
        if outcome == "satisfied" and is_required:
            satisfied += 1
        detail = {
            "index": index,
            "check_id": check.check_id,
            "predicate": check.predicate,
            "target_claim_id": check.target_claim_id,
            "target_assertion_id": check.target_assertion_id,
            "required": is_required,
            "status": status,
            "observation_ids": sorted(obs.id for obs in candidates),
            "rejected_observation_ids": rejected_ids,
        }
        details.append(detail)
        if outcome == "satisfied":
            continue
        gap = {
            "kind": "required_check" if is_required else "optional_check",
            "required": is_required,
            "check_id": check.check_id,
            "predicate": check.predicate,
            "target_claim_id": check.target_claim_id,
            "target_assertion_id": check.target_assertion_id,
            "reason": status,
            "index": index,
        }
        if status == "failed" or status == "checker_not_registered":
            failed += 1 if is_required else 0
        if is_required:
            missing.append(gap)
        else:
            optional_missing += 1
            optional_gaps.append(gap)
    return {
        "required_total": required_total,
        "satisfied": satisfied,
        "failed": failed,
        "optional_missing": optional_missing,
        "details": details,
        "missing": missing,
        "optional_gaps": optional_gaps,
    }


def _analyst_missing_gap(bundle: ReplayBundle, legal_empty_review: bool) -> dict[str, Any] | None:
    plan = bundle.analyst
    if not plan.planned:
        return None
    coverage = plan.coverage
    truncated = False
    if isinstance(coverage, Mapping):
        if coverage.get("truncated") is True or coverage.get("complete") is False:
            truncated = True
    if plan.status == "completed":
        if bundle.analysis is None:
            return {
                "kind": "analyst",
                "required": True,
                "reason": "analyst_output_missing",
                "status": plan.status,
            }
        if truncated:
            return {
                "kind": "analyst",
                "required": True,
                "reason": "analyst_coverage_truncated",
                "status": plan.status,
            }
        if bundle.analysis.omitted_ids:
            return {
                "kind": "analyst",
                "required": True,
                "reason": "analyst_omitted_ids",
                "status": plan.status,
                "detail": sorted(set(bundle.analysis.omitted_ids)),
            }
        return None
    if plan.status == "skipped":
        if legal_empty_review and plan.skip_allowed:
            return None
        return {
            "kind": "analyst",
            "required": True,
            "reason": "analyst_skipped",
            "status": plan.status,
            "detail": plan.reason,
        }
    if legal_empty_review and plan.skip_allowed and (plan.reason or "") in (
        "legal_empty_review", "no_analyzable_items", "empty_review"
    ):
        return None
    return {
        "kind": "analyst",
        "required": True,
        "reason": "analyst_not_completed",
        "status": plan.status,
        "detail": plan.reason,
    }


def _finalize_matters(
    matters_map: dict[str, _MatterBuilder],
    valid_claims: list[Claim],
    options_active: list[Option],
    conclusions: list[Conclusion],
    conflicts: list[Conflict],
    pending_list: list[Pending],
    questions: list[Question],
    groups: list[DisplayGroup],
    observations: tuple[Observation, ...],
    claims_by_id: Mapping[str, Claim],
    claim_matters: Mapping[str, list[str]],
    *,
    snapshot: Snapshot | None = None,
    option_local_lookup: Mapping[tuple[str, str], str] | None = None,
) -> list[Matter]:
    conclusion_by_matter: dict[str, list[Conclusion]] = {}
    for conclusion in conclusions:
        conclusion_by_matter.setdefault(conclusion.matter_id, []).append(conclusion)
    conflicts_by_matter: dict[str, list[Conflict]] = {}
    for conflict in conflicts:
        conflicts_by_matter.setdefault(conflict.matter_id, []).append(conflict)
    pending_by_matter: dict[str, list[Pending]] = {}
    for pending in pending_list:
        pending_by_matter.setdefault(pending.matter_id, []).append(pending)
    questions_by_matter: dict[str, list[Question]] = {}
    for question in questions:
        questions_by_matter.setdefault(question.matter_id, []).append(question)
    group_ids = [group.id for group in groups]
    observation_bindings_by_claim: dict[str, set[str]] = {}
    # Evidence navigation index: evidence attached to any conclusion of a claim.
    for conclusion in conclusions:
        for cid in conclusion.claim_ids:
            observation_bindings_by_claim.setdefault(cid, set()).update(
                conclusion.evidence_ids
            )

    result: list[Matter] = []
    for matter_id in sorted(matters_map):
        builder = matters_map[matter_id]
        positions: list[MatterPosition] = []
        if builder.kind == "option_group":
            option_id_list = sorted(builder.option_ids)
            option_claim_ids: dict[str, list[str]] = {}
            other_claim_ids: list[str] = []
            for cid in sorted(builder.claim_ids):
                claim = claims_by_id.get(cid)
                option_id = None
                if claim is not None:
                    if claim.target_id in builder.option_ids:
                        option_id = claim.target_id
                    else:
                        mapped = _claim_option_id(
                            claim,
                            set(builder.option_ids),
                            snapshot,
                            option_local_lookup,
                        )
                        if mapped in builder.option_ids:
                            option_id = mapped
                if option_id is None:
                    other_claim_ids.append(cid)
                else:
                    option_claim_ids.setdefault(option_id, []).append(cid)
            for oid in option_id_list:
                positions.append(
                    MatterPosition(
                        claim_ids=tuple(sorted(option_claim_ids.get(oid, []))),
                        option_ids=(oid,),
                    )
                )
            if other_claim_ids:
                positions.append(
                    MatterPosition(claim_ids=tuple(sorted(other_claim_ids)), option_ids=())
                )
        else:
            by_stance: dict[str, list[str]] = {}
            for cid in sorted(builder.claim_ids):
                claim = claims_by_id.get(cid)
                stance = claim.stance if claim is not None else "affirm"
                by_stance.setdefault(stance, []).append(cid)
            for stance in sorted(by_stance):
                positions.append(
                    MatterPosition(claim_ids=tuple(sorted(by_stance[stance])), option_ids=())
                )
        evidence_ids: set[str] = set()
        for cid in builder.claim_ids:
            evidence_ids.update(observation_bindings_by_claim.get(cid, set()))
        # Only evidence referenced by conclusions in this matter; deterministic.
        for conclusion in conclusion_by_matter.get(matter_id, []):
            evidence_ids.update(conclusion.evidence_ids)
        matter_conflicts = sorted(
            conflict.id
            for conflict in conflicts_by_matter.get(matter_id, [])
            if conflict.validation != "rejected"
        )
        matter_pending = sorted(
            pending.id for pending in pending_by_matter.get(matter_id, [])
        )
        matter_questions = sorted(
            question.id
            for question in questions_by_matter.get(matter_id, [])
            if question.status == "open"
        )
        matter_groups = sorted(
            gid
            for gid in group_ids
            if any(member in builder.claim_ids for group in groups if group.id == gid for member in group.members)
        )
        human_required = any(
            conclusion.human_required
            for conclusion in conclusion_by_matter.get(matter_id, [])
        ) or any(
            conflict.validation != "rejected"
            and conflict.status in ("open", "escalated")
            and conflict.kind in ("tradeoff", "impact", "scope", "incompatible")
            for conflict in conflicts_by_matter.get(matter_id, [])
        )
        result.append(
            Matter(
                id=matter_id,
                kind=builder.kind,
                statement=builder.statement,
                ref=builder.ref,
                positions=tuple(positions),
                evidence_ids=tuple(sorted(evidence_ids)),
                conflict_ids=tuple(matter_conflicts),
                open_question_ids=tuple(matter_questions),
                pending_ids=tuple(matter_pending),
                grouping_ids=tuple(matter_groups),
                human_required=human_required,
            )
        )
    return result


def apply_group_revocations(
    decisions: DecisionSet,
    revoked_group_ids: tuple[str, ...] | set[str] | list[str],
) -> DecisionSet:
    """Pure display-layer group revocation; conclusions and traces stay intact."""
    revoked = set(revoked_group_ids)
    if not revoked:
        return decisions
    groups = tuple(group for group in decisions.groups if group.id not in revoked)
    conclusions = tuple(
        replace(
            conclusion,
            grouping_ids=tuple(gid for gid in conclusion.grouping_ids if gid not in revoked),
        )
        for conclusion in decisions.conclusions
    )
    matters = tuple(
        replace(
            matter,
            grouping_ids=tuple(gid for gid in matter.grouping_ids if gid not in revoked),
        )
        for matter in decisions.matters
    )
    return replace(decisions, groups=groups, conclusions=conclusions, matters=matters)


__all__ = [
    "OBSERVATION_PROVENANCE_HOST_INTERNAL",
    "OBSERVATION_PROVENANCE_UNVERIFIED",
    "apply_group_revocations",
    "replay",
]
