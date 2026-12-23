"""Code-review display grouping policy (application policy, not core logic).

The policy proposes *revocable display groups* only.  It never merges claims,
shares verification or alters dispositions.  The positive/negative examples
from §7.1 live in profile tests/fixtures; the rule here is deliberately
conservative: claims are grouped only when they carry the same profile-defined
controlled mechanism/effect token, condition, category and claim type, and do
not reference the same object at different revisions.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from agent.deliberation.models import AnalysisGroup, Claim, Snapshot
from agent.deliberation.policy import ResolvedPolicy


class CodeReviewGroupingPolicy:
    policy_id = "code_review.root_cause_display_v1"

    def suggest_groups(
        self,
        claims: Iterable[Claim],
        snapshot: Snapshot,
        policy: ResolvedPolicy,
    ) -> list[AnalysisGroup]:
        buckets: dict[tuple[Any, ...], list[Claim]] = {}
        for claim in claims:
            if "duplicate_source_id_conflict" in claim.validation_gaps:
                continue
            if not isinstance(claim.extension, Mapping):
                continue
            mechanism = claim.extension.get("mechanism_token")
            effect = claim.extension.get("effect_token")
            if not isinstance(mechanism, str) or not mechanism:
                if not isinstance(effect, str) or not effect:
                    continue
            key = (
                claim.condition,
                claim.category,
                claim.claim_type,
                mechanism if isinstance(mechanism, str) else "",
                effect if isinstance(effect, str) else "",
            )
            buckets.setdefault(key, []).append(claim)
        groups: list[AnalysisGroup] = []
        for key in sorted(buckets):
            members = sorted(buckets[key], key=lambda item: item.id)
            if len(members) < 2:
                continue
            # Cross-version same object must not share a root-cause group.
            revisions_by_object: dict[str, set[str]] = {}
            for claim in members:
                for ref in claim.object_refs:
                    revisions_by_object.setdefault(ref.object_id, set()).add(
                        str(ref.revision or "")
                    )
            if any(len(values) > 1 for values in revisions_by_object.values()):
                continue
            condition, category, claim_type, mechanism, effect = key
            relation = "same_mechanism" if mechanism else "same_cause"
            rationale = (
                f"shared display mechanism={mechanism or '-'} effect={effect or '-'} "
                f"condition={condition} category={category or '-'} type={claim_type}"
            )
            groups.append(
                AnalysisGroup(
                    members=tuple(claim.id for claim in members),
                    relation=relation,
                    basis_ids=tuple(claim.id for claim in members),
                    rationale=rationale,
                    display_only=True,
                    origin="host",
                )
            )
        return groups


GROUPING_POLICY = CodeReviewGroupingPolicy()


def suggest_groups(
    claims: Iterable[Claim],
    snapshot: Snapshot,
    policy: ResolvedPolicy,
) -> list[AnalysisGroup]:
    return GROUPING_POLICY.suggest_groups(claims, snapshot, policy)


__all__ = ["CodeReviewGroupingPolicy", "GROUPING_POLICY", "suggest_groups"]
