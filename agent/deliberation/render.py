"""Report projection and declarative decision-policy execution (§3.3 / §7).

Pure functions of ``(DecisionSet, ResolvedPolicy)``: no domain literals live in
this module.  Profiles declare grants, action texts and recommendation rules;
the core validates policy outputs against those declarations and never fills
profile-specific defaults.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping

from agent.deliberation.assertions import _observation_trusted
from agent.deliberation.canonical import canonical_copy, canonical_json
from agent.deliberation.models import (
    Claim,
    Conclusion,
    DecisionSet,
    Pending,
    Report,
    Snapshot,
    DELIBERATION_REPORT_VERSION,
)
from agent.deliberation.policy import (
    DecisionPolicy,
    Grant,
    RecommendationRule,
    ResolvedPolicy,
)

_RESOLVED_VERIFICATIONS = {"verified_true", "verified_false"}
_OPPOSITE_ASSESSMENT = {"met": "violated", "violated": "met"}


def _policy_profile(decisions: DecisionSet) -> dict[str, Any]:
    policy = decisions.policy
    if policy is None:
        return {}
    return {
        "id": policy.profile_id,
        "version": policy.profile_version,
        "digest": policy.profile_digest,
    }


def _conclusion_by_claim_assertion(decisions: DecisionSet) -> dict[tuple[str, str], Conclusion]:
    mapping: dict[tuple[str, str], Conclusion] = {}
    for conclusion in decisions.conclusions:
        if conclusion.kind == "assertion" and len(conclusion.claim_ids) == 1 and len(conclusion.assertion_ids) == 1:
            mapping[(conclusion.claim_ids[0], conclusion.assertion_ids[0])] = conclusion
    return mapping


def _observation_map(decisions: DecisionSet) -> dict[str, Any]:
    return {obs.id: obs for obs in decisions.observations}


def _status(decisions: DecisionSet, claim_id: str, assertion_id: str) -> str | None:
    for conclusion in decisions.conclusions:
        if (
            conclusion.kind == "assertion"
            and conclusion.claim_ids == (claim_id,)
            and conclusion.assertion_ids == (assertion_id,)
        ):
            return conclusion.verification
    return None


def _assertion_by_id(claim: Claim, assertion_id: str):
    for assertion in claim.assertions:
        if assertion.assertion_id == assertion_id:
            return assertion
    return None


def _extension_equal(claim: Claim, key: str, expected: Any) -> bool:
    if not isinstance(claim.extension, Mapping):
        return False
    if key not in claim.extension:
        return False
    try:
        return canonical_json(claim.extension[key]) == canonical_json(expected)
    except Exception:
        return False


def _criterion_priorities(
    decisions: DecisionSet, claim: Claim
) -> set[str]:
    snapshot = decisions.snapshot
    if snapshot is None:
        return set()
    priorities: set[str] = set()
    for criterion_id in claim.criterion_ids:
        criterion = snapshot.criterion_by_id(criterion_id)
        if criterion is not None:
            priorities.add(criterion.priority)
    return priorities


def evaluate_condition(
    condition: Any,
    *,
    decisions: DecisionSet,
    claim: Claim | None = None,
    assertion_id: str | None = None,
    policy: ResolvedPolicy | None = None,
    recommendation_context: dict[str, Any] | None = None,
) -> bool:
    """Generic declarative condition evaluator (no profile literals here)."""
    if not isinstance(condition, Mapping):
        return False
    cond_type = condition.get("type")
    if cond_type == "all":
        return all(
            evaluate_condition(
                item,
                decisions=decisions,
                claim=claim,
                assertion_id=assertion_id,
                policy=policy,
                recommendation_context=recommendation_context,
            )
            for item in condition.get("conditions", [])
        )
    if cond_type == "any_of":
        return any(
            evaluate_condition(
                item,
                decisions=decisions,
                claim=claim,
                assertion_id=assertion_id,
                policy=policy,
                recommendation_context=recommendation_context,
            )
            for item in condition.get("conditions", [])
        )
    if cond_type == "not":
        return not evaluate_condition(
            condition.get("condition"),
            decisions=decisions,
            claim=claim,
            assertion_id=assertion_id,
            policy=policy,
            recommendation_context=recommendation_context,
        )
    if cond_type == "impact_in":
        return claim is not None and claim.impact in condition.get("values", [])
    if cond_type == "claim_type_in":
        return claim is not None and claim.claim_type in condition.get("values", [])
    if cond_type == "criterion_priority_in":
        if claim is None:
            return False
        return bool(_criterion_priorities(decisions, claim) & set(condition.get("values", [])))
    if cond_type == "extension_equals":
        if claim is None:
            return False
        return _extension_equal(claim, str(condition.get("key")), condition.get("value"))
    if cond_type == "no_unresolved_roles":
        if claim is None:
            return False
        roles = set(condition.get("roles", []))
        for assertion in claim.assertions:
            if assertion.role not in roles:
                continue
            status = _status(decisions, claim.id, assertion.assertion_id)
            if assertion.validation != "valid":
                return False
            if status not in _RESOLVED_VERIFICATIONS:
                return False
        return True
    if cond_type == "verified_assertion_in_claim":
        if claim is None:
            return False
        predicate = condition.get("predicate")
        role = condition.get("role")
        expected = condition.get("expected")
        for conclusion in decisions.conclusions:
            if conclusion.kind != "assertion" or conclusion.claim_ids != (claim.id,):
                continue
            assertion = _assertion_by_id(claim, conclusion.assertion_ids[0])
            if assertion is None:
                continue
            if predicate is not None and assertion.assertion_key.predicate != predicate:
                continue
            if role is not None and assertion.role != role:
                continue
            if expected is not None and expected != "any" and assertion.expected != expected:
                continue
            if conclusion.verification == "verified_true":
                return True
        return False
    if cond_type == "has_assertion_in_claim":
        if claim is None:
            return False
        predicate = condition.get("predicate")
        role = condition.get("role")
        expected = condition.get("expected")
        for assertion in claim.assertions:
            if predicate is not None and assertion.assertion_key.predicate != predicate:
                continue
            if role is not None and assertion.role != role:
                continue
            if expected is not None and expected != "any" and assertion.expected != expected:
                continue
            return True
        return False
    if cond_type == "completeness_in":
        return decisions.completeness in condition.get("values", [])
    if cond_type == "min_options":
        options = (
            recommendation_context or {}
        ).get("independent_option_count", 0)
        return options >= int(condition.get("value", 0))

    # Recommendation-only structural conditions.
    if recommendation_context is not None:
        if cond_type == "any_option_hard_violated":
            return bool(recommendation_context.get("any_hard_violated"))
        if cond_type == "all_options_hard_violated":
            return bool(recommendation_context.get("all_hard_violated"))
        if cond_type == "no_independent_alternative":
            return bool(recommendation_context.get("no_independent_alternative"))
        if cond_type == "any_hard_unknown":
            return bool(recommendation_context.get("any_hard_unknown"))
        if cond_type == "unresolved_tradeoff":
            return bool(recommendation_context.get("unresolved_tradeoff"))
        if cond_type == "all_hard_met":
            return bool(recommendation_context.get("all_hard_met"))
    return False


def _evidence_matches_grant(
    decision_evidence: tuple[Any, ...],
    grant: Grant,
    *,
    verification: str,
    conclusions_obs: Mapping[str, Any],
    predicate: str,
) -> bool:
    for item in decision_evidence:
        if item.mapping_result != verification:
            continue
        if item.effective_relation not in ("supports", "refutes"):
            continue
        observation = conclusions_obs.get(item.evidence_id)
        if observation is None:
            continue
        if observation.check_id != grant.check_id:
            continue
        if observation.assertion_key is None:
            continue
        if observation.assertion_key.predicate != predicate:
            continue
        if observation.source_tier not in ("trusted_checker", "verified_material"):
            continue
        return True
    # Some offline fixtures omit applied evidence for non-assertion? Only
    # assertion grants reach here; without matching direct evidence no grant.
    return False


def _project_conclusion_disposition(
    conclusion: Conclusion,
    decisions: DecisionSet,
    policy: ResolvedPolicy,
    claims_by_id: Mapping[str, Claim],
    obs_by_id: Mapping[str, Any],
) -> Conclusion:
    dispositions = set(policy.dispositions)
    dp: DecisionPolicy = policy.decision_policy
    fallback = dp.fallback
    if dispositions and fallback is not None and fallback not in dispositions:
        fallback = None
    human = dp.human_disposition
    if dispositions and human is not None and human not in dispositions:
        human = None

    def action_for(value: str | None) -> str:
        if value is None:
            return ""
        return str(dp.actions.get(value, ""))

    rule_ids = list(conclusion.rule_ids)
    gap_reasons = list(conclusion.gap_reasons)
    human_required = conclusion.human_required
    chosen: str | None = None

    claim = claims_by_id.get(conclusion.claim_ids[0]) if conclusion.claim_ids else None
    active_claim_conflicts = [
        conflict
        for conflict in decisions.conflicts
        if conflict.validation != "rejected"
        and conflict.status in ("open", "escalated")
        and any(
            side.claim_ids and set(side.claim_ids) & set(conclusion.claim_ids)
            for side in conflict.sides
        )
    ]
    human_conflict = any(
        conflict.validation == "formal"
        or conflict.kind in ("tradeoff", "impact", "scope", "incompatible")
        for conflict in active_claim_conflicts
    )

    if conclusion.kind != "assertion":
        if (conclusion.human_required or human_conflict) and human is not None:
            chosen = human
            rule_ids.append(f"human:{human}")
            human_required = True
        elif conclusion.kind == "tradeoff" and human is not None:
            chosen = human
            rule_ids.append(f"human:{human}")
            human_required = True
        elif fallback is not None:
            chosen = fallback
            rule_ids.append(f"fallback:{fallback}")
        else:
            rule_ids.append("no_permitted_disposition")
    else:
        # 1. Fact conflicts / disputes handled first.
        if (conclusion.verification == "disputed" or human_conflict) and human is not None:
            chosen = human
            rule_ids.append(f"human:{human}")
            human_required = True
        else:
            # 2. Match declarative grants in order.
            assertion = (
                _assertion_by_id(claim, conclusion.assertion_ids[0])
                if claim is not None and conclusion.assertion_ids
                else None
            )
            view = conclusion.assertion_view
            matched_grant: Grant | None = None
            if assertion is not None and view is not None:
                for grant in dp.grants:
                    if dispositions and grant.disposition not in dispositions:
                        # Policy declaration references a disposition the profile
                        # does not expose: reject rather than escalate.
                        rule_ids.append(f"rejected_disposition:{grant.disposition}")
                        continue
                    if grant.role != assertion.role:
                        continue
                    if grant.expected != assertion.expected:
                        continue
                    if grant.predicate != view.predicate:
                        continue
                    if conclusion.verification not in grant.allowed_verifications:
                        continue
                    if not _evidence_matches_grant(
                        view.evidence,
                        grant,
                        verification=conclusion.verification or "",
                        conclusions_obs=obs_by_id,
                        predicate=view.predicate,
                    ):
                        continue
                    if not all(
                        evaluate_condition(
                            cond,
                            decisions=decisions,
                            claim=claim,
                            assertion_id=assertion.assertion_id,
                            policy=policy,
                        )
                        for cond in grant.required_conditions
                    ):
                        continue
                    matched_grant = grant
                    break
            if matched_grant is not None:
                chosen = matched_grant.disposition
                rule_ids.append(matched_grant.rule_id)
            elif fallback is not None:
                chosen = fallback
                rule_ids.append(f"fallback:{fallback}")
            else:
                rule_ids.append("no_permitted_disposition")

        # Core safety invariants are declarative (profile policy supplies the
        # disposition names; core carries no domain disposition literals).
        declarative_likely = set(dp.likely_false_dispositions)
        declarative_ignorable = set(dp.ignorable_dispositions)
        if conclusion.verification == "likely_false":
            allowed_likely = {
                item
                for item in (fallback, human)
                if item is not None and item not in declarative_ignorable
            }
            if declarative_likely:
                allowed_likely &= declarative_likely
                if not allowed_likely:
                    allowed_likely = set(declarative_likely) & {
                        item for item in (fallback, human) if item is not None
                    }
            if chosen not in allowed_likely:
                if chosen is not None:
                    rule_ids.append(f"rejected_disposition:{chosen}")
                if fallback in allowed_likely:
                    chosen = fallback
                    rule_ids.append(f"fallback:{chosen}")
                elif human in allowed_likely:
                    chosen = human
                    rule_ids.append(f"human:{chosen}")
                elif allowed_likely:
                    chosen = sorted(allowed_likely)[0]
                    rule_ids.append(f"safety_disposition:{chosen}")
                else:
                    chosen = None
                    rule_ids.append("no_permitted_disposition")
        # Ignorable dispositions are only valid for an assertion directly
        # verified false; unsubstantiated/likely/true marks or non-assertion
        # conclusions must never be projected as ignorable.
        ignorable_allowed = (
            conclusion.kind == "assertion"
            and conclusion.verification == "verified_false"
        )
        if chosen in declarative_ignorable and not ignorable_allowed:
            rule_ids.append(f"rejected_disposition:{chosen}")
            safe_fallbacks = [
                item for item in (fallback, human)
                if item is not None and item not in declarative_ignorable
            ]
            chosen = safe_fallbacks[0] if safe_fallbacks else None
            if chosen is not None:
                rule_ids.append(f"fallback:{chosen}")
            else:
                rule_ids.append("no_permitted_disposition")

    if chosen is not None and dispositions and chosen not in dispositions:
        rule_ids.append(f"rejected_disposition:{chosen}")
        chosen = fallback

    if chosen == human and human is not None:
        human_required = True
    if chosen == fallback and conclusion.verification == "disputed":
        human_required = True

    return replace(
        conclusion,
        disposition=chosen,
        action=action_for(chosen),
        rule_ids=tuple(dict.fromkeys(rule_ids)),
        gap_reasons=tuple(dict.fromkeys(gap_reasons)),
        human_required=human_required,
    )


def _option_core_signature(option: Any) -> str:
    data = {
        "title": option.title,
        "assumptions": list(option.assumptions),
        "decisions": list(option.decisions),
        "criterion_claims": list(option.criterion_claims),
        "risks": list(option.risks),
        "alternatives": list(option.alternatives),
        "extension": option.extension,
    }
    return canonical_json(canonical_copy(data))


def _evidence_rule_allows_cell(
    conclusion: Any,
    decisions: DecisionSet,
    policy: ResolvedPolicy,
    criterion: Any,
    obs_by_id: Mapping[str, Any],
    assertion: Any,
) -> bool:
    rules = policy.decision_policy.evidence_rules
    if not rules:
        return True
    if conclusion.assertion_view is None or assertion is None:
        return False
    view = conclusion.assertion_view
    for rule in rules:
        if rule.predicate != view.predicate:
            continue
        if assertion.role != rule.role or assertion.expected != rule.expected:
            continue
        if conclusion.verification not in rule.allowed_verifications:
            continue
        if rule.criterion_ids and criterion.id not in rule.criterion_ids:
            continue
        if rule.criterion_check_ids and criterion.check_id not in rule.criterion_check_ids:
            continue
        for item in view.evidence:
            if item.mapping_result != conclusion.verification:
                continue
            obs = obs_by_id.get(item.evidence_id)
            if obs is None or obs.check_id != rule.check_id:
                continue
            if obs.assertion_key is not None and obs.assertion_key.predicate != rule.predicate:
                continue
            if obs.status != "ok" or obs.strength != "direct":
                continue
            if obs.relation not in ("supports", "refutes"):
                continue
            trusted, _, _ = _observation_trusted(obs, policy)
            if not trusted:
                continue
            return True
    return False


def _derive_option_statuses(
    decisions: DecisionSet,
    policy: ResolvedPolicy,
) -> dict[str, Any]:
    snapshot = decisions.snapshot
    active_options = list(decisions.options)
    # Exclude isolated duplicate-conflict options (marked in diagnostics).
    isolated_option_ids: set[str] = set()
    for conflict in decisions.diagnostics.get("duplicate_source_id_conflicts", []):
        isolated_option_ids.update(conflict.get("isolated_option_ids", []))
    active_options = [opt for opt in active_options if opt.id not in isolated_option_ids]
    distinct_signatures: dict[str, list[str]] = {}
    for option in active_options:
        distinct_signatures.setdefault(_option_core_signature(option), []).append(option.id)
    equivalent_groups = sorted(
        (sorted(ids) for ids in distinct_signatures.values()), key=lambda ids: ids
    )
    independent_option_count = len(equivalent_groups)

    claims_by_id = {claim.id: claim for claim in decisions.claims}
    obs_by_id = {obs.id: obs for obs in decisions.observations}
    statuses: dict[str, dict[str, dict[str, Any]]] = {}
    comparison_suggestions: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for comparison in decisions.diagnostics.get("comparisons", []):
        key = (comparison["option_id"], comparison["criterion_id"])
        comparison_suggestions.setdefault(key, []).append(comparison)

    hard_criteria = (
        [criterion.id for criterion in snapshot.criteria if criterion.priority == "hard"]
        if snapshot is not None
        else []
    )
    hard_violated: dict[str, list[str]] = {option.id: [] for option in active_options}
    hard_unknown: dict[str, list[str]] = {option.id: [] for option in active_options}
    hard_met: dict[str, list[str]] = {option.id: [] for option in active_options}
    hard_not_applicable: dict[str, list[str]] = {option.id: [] for option in active_options}

    for option in active_options:
        option_status: dict[str, dict[str, Any]] = {}
        criteria_ids = (
            [criterion.id for criterion in snapshot.criteria]
            if snapshot is not None
            else []
        )
        for criterion_id in criteria_ids:
            verified_cell: list[tuple[str, str, str]] = []  # (assessment, conclusion_id, verification)
            for conclusion in decisions.conclusions:
                if conclusion.option_id != option.id or conclusion.criterion_id != criterion_id:
                    continue
                claim = (
                    claims_by_id.get(conclusion.claim_ids[0])
                    if conclusion.claim_ids
                    else None
                )
                if conclusion.kind != "assertion":
                    continue
                criterion = snapshot.criterion_by_id(criterion_id) if snapshot is not None else None
                assertion = (
                    _assertion_by_id(claim, conclusion.assertion_ids[0])
                    if claim is not None and conclusion.assertion_ids
                    else None
                )
                if criterion is None or not _evidence_rule_allows_cell(
                    conclusion, decisions, policy, criterion, obs_by_id, assertion
                ):
                    continue
                verification = conclusion.verification
                # Model-authored claim.extensions.assessment is only a suggestion;
                # verified cells derive exclusively from trusted verification plus
                # the assertion's declared direction (one-time mapping).
                if assertion is not None and assertion.expected == "holds":
                    if verification == "verified_true":
                        cell = "met"
                    elif verification == "verified_false":
                        cell = "violated"
                    else:
                        cell = "unknown"
                elif assertion is not None and assertion.expected == "not_holds":
                    if verification == "verified_true":
                        cell = "violated"
                    elif verification == "verified_false":
                        cell = "met"
                    else:
                        cell = "unknown"
                else:
                    cell = "unknown"
                verified_cell.append((cell, conclusion.id, verification or "unknown"))
            if verified_cell:
                cells = {cell[0] for cell in verified_cell}
                if len(cells) == 1 and next(iter(cells)) in ("met", "violated", "not_applicable"):
                    cell_status = next(iter(cells))
                    cell_sources = [cell[1] for cell in verified_cell]
                    cell_basis = "verified_conclusion"
                else:
                    cell_status = "unknown"
                    cell_sources = [cell[1] for cell in verified_cell]
                    cell_basis = "conflicting_or_unverified"
            else:
                # Analyst comparison without verified evidence is a suggestion,
                # not a verified met/violated cell.
                suggestions = comparison_suggestions.get((option.id, criterion_id), [])
                cell_status = "unknown"
                cell_sources = []
                cell_basis = (
                    "analyst_suggestion_only" if suggestions else "no_evidence"
                )
            option_status[criterion_id] = {
                "status": cell_status,
                "conclusion_ids": sorted(cell_sources),
                "basis": cell_basis,
                "analyst_assessments": [
                    {
                        "assessment": item.get("assessment"),
                        "claim_ids": item.get("claim_ids", []),
                        "basis": "analyst_suggestion",
                    }
                    for item in comparison_suggestions.get((option.id, criterion_id), [])
                ],
            }
            if snapshot is not None:
                criterion = snapshot.criterion_by_id(criterion_id)
                if criterion is not None and criterion.priority == "hard":
                    if cell_status == "violated":
                        hard_violated[option.id].append(criterion_id)
                    elif cell_status == "met":
                        hard_met[option.id].append(criterion_id)
                    elif cell_status == "not_applicable":
                        hard_not_applicable[option.id].append(criterion_id)
                        hard_unknown[option.id].append(criterion_id)
                    else:
                        hard_unknown[option.id].append(criterion_id)
        statuses[option.id] = option_status

    any_hard_violated = any(bool(ids) for ids in hard_violated.values())
    all_hard_violated = bool(active_options) and all(
        bool(hard_violated[option.id]) for option in active_options
    )
    any_hard_unknown = any(bool(ids) for ids in hard_unknown.values())
    all_hard_met = bool(active_options) and bool(hard_criteria) and all(
        len(hard_met[option.id]) == len(hard_criteria)
        and not hard_violated[option.id]
        and not hard_unknown[option.id]
        for option in active_options
    )
    unresolved_tradeoff = any(
        conflict.validation != "rejected"
        and conflict.status in ("open", "escalated")
        and conflict.kind in ("tradeoff", "impact", "scope", "incompatible")
        for conflict in decisions.conflicts
    )
    return {
        "active_options": active_options,
        "equivalent_groups": equivalent_groups,
        "independent_option_count": independent_option_count,
        "no_independent_alternative": independent_option_count < 2,
        "statuses": statuses,
        "hard_criteria": hard_criteria,
        "hard_violated": hard_violated,
        "hard_unknown": hard_unknown,
        "hard_met": hard_met,
        "hard_not_applicable": hard_not_applicable,
        "any_hard_violated": any_hard_violated,
        "all_hard_violated": all_hard_violated,
        "any_hard_unknown": any_hard_unknown,
        "all_hard_met": all_hard_met,
        "unresolved_tradeoff": unresolved_tradeoff,
    }


def _compute_recommendation(
    decisions: DecisionSet,
    policy: ResolvedPolicy,
) -> dict[str, Any] | None:
    if decisions.completeness in ("cancelled", "insufficient"):
        return None
    rules = policy.decision_policy.recommendation_rules
    if not rules:
        return None
    option_info = _derive_option_statuses(decisions, policy)
    context = {
        "independent_option_count": option_info["independent_option_count"],
        "no_independent_alternative": option_info["no_independent_alternative"],
        "any_hard_violated": option_info["any_hard_violated"],
        "all_hard_violated": option_info["all_hard_violated"],
        "any_hard_unknown": option_info["any_hard_unknown"],
        "all_hard_met": option_info["all_hard_met"],
        "unresolved_tradeoff": option_info["unresolved_tradeoff"],
    }
    for rule in rules:
        if rule.requires_complete and decisions.completeness != "complete":
            continue
        if not evaluate_condition(
            rule.when,
            decisions=decisions,
            policy=policy,
            recommendation_context=context,
        ):
            continue
        feasible_options = sorted(
            option.id
            for option in option_info["active_options"]
            if not option_info["hard_violated"].get(option.id)
        )
        candidates = (
            list(rule.candidate_options)
            if rule.candidate_options
            else (
                feasible_options
                if rule.verdict in ("conditionally_recommended", "recommended")
                else []
            )
        )
        # Validate candidate option ids (policy output consistency).
        active_ids = {option.id for option in option_info["active_options"]}
        invalid_candidates = [cid for cid in candidates if cid not in active_ids]
        if invalid_candidates:
            candidates = [cid for cid in candidates if cid in active_ids]
        recommendation = {
            "verdict": rule.verdict,
            "text": rule.text,
            "rule_ids": [rule.rule_id],
            "candidate_options": candidates,
            "feasible_option_ids": feasible_options,
            "conditions": [canonical_copy(rule.when)],
            "rationale": rule.rationale,
            "human_required": rule.verdict
            in ("tradeoff_requires_human_decision", "no_feasible_solution", "missing_independent_alternative")
            or rule.verdict not in ("recommended", "conditionally_recommended"),
            "option_assessments": {
                option_id: {
                    criterion_id: cell["status"]
                    for criterion_id, cell in cells.items()
                }
                for option_id, cells in option_info["statuses"].items()
            },
            "equivalent_option_groups": option_info["equivalent_groups"],
            "completeness": decisions.completeness,
        }
        if invalid_candidates:
            recommendation["rejected_candidate_options"] = invalid_candidates
            recommendation["rule_ids"].append("candidate_options_rejected")
        return recommendation
    return None


def render(
    decisions: DecisionSet,
    policy: ResolvedPolicy | None = None,
    *,
    revoked_group_ids: tuple[str, ...] | set[str] | list[str] = (),
) -> Report:
    """Project a verified DecisionSet into a display report (§3.3 / §10.2)."""
    from agent.deliberation.replay import apply_group_revocations

    effective_policy = policy or decisions.policy
    if effective_policy is None:
        raise ValueError("render requires a resolved policy on decisions or as an argument")
    if decisions.policy is not None and effective_policy is not decisions.policy:
        # Ensure the projection policy matches the recorded decision policy.
        if (
            effective_policy.profile_id != decisions.policy.profile_id
            or effective_policy.profile_version != decisions.policy.profile_version
            or effective_policy.decision_policy.id != decisions.policy.decision_policy.id
        ):
            raise ValueError("render policy does not match the decisions' resolved policy")
    if revoked_group_ids:
        decisions = apply_group_revocations(decisions, revoked_group_ids)

    claims_by_id = {claim.id: claim for claim in decisions.claims}
    obs_by_id = _observation_map(decisions)
    projected_conclusions = tuple(
        sorted(
            (
                _project_conclusion_disposition(
                    conclusion,
                    decisions,
                    effective_policy,
                    claims_by_id,
                    obs_by_id,
                )
                for conclusion in decisions.conclusions
            ),
            key=lambda item: item.id,
        )
    )
    # Recompute recommendation using the projected conclusions? Status derives
    # from verification/claim extension, unchanged by disposition projection.
    report_decisions = replace(decisions, conclusions=projected_conclusions)
    recommendation = _compute_recommendation(report_decisions, effective_policy)
    snapshot = decisions.snapshot
    return Report(
        schema_version=DELIBERATION_REPORT_VERSION,
        profile=_policy_profile(decisions),
        completeness=decisions.completeness,
        evidence_scope=snapshot.evidence_scope if snapshot is not None else "",
        matters=decisions.matters,
        groups=decisions.groups,
        pending=decisions.pending,
        unassigned=decisions.unassigned,
        unmentioned_by_analyst=decisions.unmentioned_by_analyst,
        coverage=decisions.coverage,
        missing=decisions.missing,
        conclusions=projected_conclusions,
        options=decisions.options,
        conflicts=decisions.conflicts,
        dissent=decisions.dissent,
        questions=decisions.questions,
        recommendation=recommendation,
        workflow_id=None,
        workflow_status=None,
        manifest_ref=None,
        trace_ref=None,
        attribution_ref=None,
        accounting_status=None,
    )


__all__ = ["render", "evaluate_condition"]
