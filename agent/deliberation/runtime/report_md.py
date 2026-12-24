"""Human-readable Markdown projection of a deliberation report (bounded)."""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from agent.deliberation.canonical import canonical_json


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_MD_ESCAPE_RE = re.compile(r"([\\*_{}\[\]()#<>|])")


def _safe_text(value: Any) -> str:
    text = value if isinstance(value, str) else str(value)
    text = _ANSI_RE.sub("", text)
    text = "".join(
        ch if (ord(ch) >= 32 and ord(ch) != 127) or ch == " " else " "
        for ch in text
    )
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    # Escape markdown metacharacters, then neutralize backticks as an HTML
    # entity so they cannot close inline code spans or inject fenced blocks.
    text = _MD_ESCAPE_RE.sub(r"\\\1", text)
    return text.replace("`", "&#96;")


def _bounded(value: Any, limit: int = 1200) -> str:
    if isinstance(value, str):
        text = _safe_text(value)
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            text = str(value)
        text = _ANSI_RE.sub("", text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
        text = "".join(
            ch if (ord(ch) >= 32 and ord(ch) != 127) else " "
            for ch in text
        )
        text = _MD_ESCAPE_RE.sub(r"\\\1", text)
        text = text.replace("`", "&#96;")
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _coverage_line(report: Mapping[str, Any]) -> str:
    coverage = report.get("coverage") or {}
    expected = coverage.get("expected_participants")
    valid = coverage.get("valid_originals", 0)
    checks = coverage.get("required_checks", {}) or {}
    covered = checks.get("checks_covered", "0/0")
    return (
        f"预期参与者 {expected if expected is not None else '未知'} / "
        f"实际有效原件 {valid} / 检查覆盖 {covered}"
    )


def _accounting_line(accounting: Any) -> str:
    if not isinstance(accounting, Mapping):
        return "accounting_status: unavailable"
    return (
        "aggregation_llm_calls={} · phase==workflow_aggregation={} · "
        "workflow_id=None={} · accounting_incomplete={} · usage_unknown={} · estimated={}".format(
            accounting.get("aggregation_llm_calls", 0),
            accounting.get("phase_workflow_aggregation_count", 0),
            accounting.get("workflow_id_null_count", 0),
            bool(accounting.get("accounting_incomplete", False)),
            bool(accounting.get("usage_unknown", False)),
            bool(accounting.get("estimated", False)),
        )
    )


def render_report_markdown(
    report: Mapping[str, Any],
    *,
    decisions: Mapping[str, Any] | None = None,
    accounting: Mapping[str, Any] | None = None,
    workflow_status: str | None = None,
) -> str:
    lines: list[str] = []
    profile = report.get("profile") or {}
    profile_id = profile.get("id", "unknown") if isinstance(profile, Mapping) else "unknown"
    profile_version = (
        profile.get("version", "?") if isinstance(profile, Mapping) else "?"
    )
    lines.append(
        f"# Deliberation Report · {_bounded(profile_id, 120)}@{_bounded(profile_version, 80)}"
    )
    lines.append("")
    lines.append(f"- completeness: `{_bounded(report.get('completeness'), 80)}`")
    if workflow_status is not None:
        lines.append(f"- workflow_status: `{_bounded(workflow_status, 80)}`")
    if report.get("workflow_id"):
        lines.append(f"- workflow_id: `{_bounded(report.get('workflow_id'), 160)}`")
    lines.append(f"- evidence_scope: `{_bounded(report.get('evidence_scope', ''), 120)}`")
    lines.append(f"- {_coverage_line(report)}")
    lines.append(f"- {_accounting_line(accounting or report.get('accounting_status'))}")
    lines.append(f"- report_ref: `artifact://workflow/{report.get('workflow_id', '?')}/delib.report`")
    lines.append(f"- manifest_ref: `{_bounded(report.get('manifest_ref'), 300)}`")
    offline = report.get("offline_replay")
    if isinstance(offline, Mapping):
        downgraded = offline.get("trusted_observations_downgraded", 0)
        lines.append(
            "- offline_replay: `"
            + _bounded(offline.get("mode", "offline_replay"), 80)
            + "` · observation_provenance: `"
            + _bounded(offline.get("observation_provenance", "unverified"), 80)
            + f"` · trusted_observations_downgraded={_bounded(str(downgraded), 20)}"
        )
        lines.append(
            "- provenance notice: 外部 bundle 来源未核验；自报 trusted_checker/"
            "verified_material 观察已降级为仅线索层级（user_supplied），"
            "不能产生 confirmed 核验或 must_fix/suggest_fix 处置。"
        )
    missing = report.get("missing") or []
    if missing:
        lines.append("")
        lines.append("## Missing / Coverage Gaps")
        for item in missing:
            lines.append(f"- `{_bounded(item, 400)}`")

    recommendation = report.get("recommendation")
    if recommendation is not None:
        lines.append("")
        lines.append("## Recommendation (profile policy; human decides)")
        if isinstance(recommendation, Mapping):
            lines.append(f"- verdict: `{_bounded(recommendation.get('verdict'), 120)}`")
            lines.append(f"- text: {_bounded(recommendation.get('text', ''), 1000)}")
            lines.append(
                f"- candidate_options: {_bounded(recommendation.get('candidate_options', []), 500)}"
            )
            if recommendation.get("option_assessments"):
                for option_id, cells in sorted(recommendation["option_assessments"].items()):
                    lines.append(
                        f"- option `{_bounded(option_id, 120)}`: {_bounded(cells, 400)}"
                    )
        else:
            lines.append(f"- {_bounded(recommendation, 800)}")

    matters = report.get("matters") or []
    lines.append("")
    lines.append("## Matters")
    if not matters:
        lines.append("- 无议题记录。")
    for matter in matters:
        if not isinstance(matter, Mapping):
            continue
        lines.append(
            f"- `{_bounded(matter.get('id'), 120)}` kind=`{_bounded(matter.get('kind'), 80)}` "
            f"statement={_bounded(matter.get('statement') or '', 400)} "
            f"ref={_bounded(matter.get('ref') or '', 200)}"
        )
        positions = matter.get("positions") or []
        if positions:
            lines.append(f"  - positions: {_bounded(positions, 500)}")
        if matter.get("grouping_ids"):
            lines.append(f"  - grouping_ids: {_bounded(matter.get('grouping_ids'), 300)}")

    groups = report.get("groups") or []
    if groups:
        lines.append("")
        lines.append("## Display Groups (revocable, display-only)")
        for group in groups:
            if not isinstance(group, Mapping):
                continue
            lines.append(
                f"- `{_bounded(group.get('id'), 120)}` origin=`{_bounded(group.get('origin'), 80)}` "
                f"relation=`{_bounded(group.get('relation'), 80)}` validation=`{_bounded(group.get('validation'), 80)}` "
                f"revocable={_bounded(group.get('revocable'), 20)} "
                f"members={_bounded(group.get('members') or [], 500)} "
                f"rationale={_bounded(group.get('rationale') or [], 400)}"
            )

    # Conclusions grouped by disposition.
    conclusions = report.get("conclusions") or []
    lines.append("")
    lines.append("## Conclusions")
    if not conclusions:
        lines.append("- 未发现可报告条目（本报告不构成通过或合并结论）。")
    by_disposition: dict[str, list[Mapping[str, Any]]] = {}
    for conclusion in conclusions:
        if not isinstance(conclusion, Mapping):
            continue
        by_disposition.setdefault(str(conclusion.get("disposition") or "unclassified"), []).append(
            conclusion
        )
    for disposition in sorted(by_disposition):
        lines.append("")
        lines.append(f"### {_safe_text(disposition)}")
        for conclusion in sorted(
            by_disposition[disposition], key=lambda item: str(item.get("id") or "")
        ):
            lines.append(
                f"#### {_bounded(conclusion.get('id'), 120)} · {_bounded(conclusion.get('kind'), 80)} · "
                f"{_bounded(conclusion.get('verification') or 'n/a', 80)} / "
                f"{_bounded(conclusion.get('display_status') or 'n/a', 80)}"
            )
            lines.append(f"- proposition: {_bounded(conclusion.get('proposition', ''), 1000)}")
            if conclusion.get("impact"):
                lines.append(f"- impact: `{_bounded(conclusion.get('impact'), 240)}`")
            if conclusion.get("applies_when"):
                lines.append(
                    f"- applies_when: `{_bounded(conclusion.get('applies_when'), 400)}`"
                )
            lines.append(
                f"- claims: {_bounded(conclusion.get('claim_ids', []), 400)} · "
                f"assertions: {_bounded(conclusion.get('assertion_ids', []), 400)} · "
                f"expected: {_bounded(conclusion.get('expected'), 160)}"
            )
            lines.append(
                f"- evidence: {_bounded(conclusion.get('evidence_ids', []), 400)} · "
                f"conflicts: {_bounded(conclusion.get('conflict_ids', []), 300)} · "
                f"dissent: {_bounded(conclusion.get('dissent_ids', []), 300)}"
            )
            if conclusion.get("source_ids") or conclusion.get("raw_refs"):
                lines.append(
                    f"- trace: sources={_bounded(conclusion.get('source_ids', []), 300)} "
                    f"raw_refs={_bounded(conclusion.get('raw_refs', []), 400)}"
                )
            if conclusion.get("gap_reasons"):
                lines.append(f"- gaps: {_bounded(conclusion.get('gap_reasons'), 600)}")
            if conclusion.get("verification_next"):
                lines.append(
                    f"- verification_next: {_bounded(conclusion.get('verification_next'), 800)}"
                )
            if conclusion.get("action"):
                lines.append(f"- action: {_bounded(conclusion.get('action'), 400)}")
            view = conclusion.get("assertion_view")
            if isinstance(view, Mapping):
                lines.append(
                    f"- assertion `{_bounded(view.get('assertion_id'), 120)}` predicate="
                    f"`{_bounded(view.get('predicate'), 80)}` expected=`{_bounded(view.get('expected'), 120)}` "
                    f"scope={_bounded(view.get('scope'), 200)} "
                    f"params={_bounded(view.get('params'), 300)} "
                    f"validation=`{_bounded(view.get('validation'), 80)}`"
                )
                for evidence in view.get("evidence") or []:
                    lines.append(
                        f"  - evidence `{_bounded(evidence.get('evidence_id'), 120)}` tier="
                        f"`{_bounded(evidence.get('source_tier'), 80)}` relation=`{_bounded(evidence.get('relation'), 80)}` "
                        f"effective=`{_bounded(evidence.get('effective_relation'), 80)}` "
                        f"mapping=`{_bounded(evidence.get('mapping_result'), 100)}`"
                    )
            lines.append("")

    options = report.get("options") or []
    if options:
        lines.append("## Options")
        for option in options:
            if isinstance(option, Mapping):
                lines.append(
                    f"- `{_bounded(option.get('id'), 120)}` {_bounded(option.get('title', ''), 200)}"
                )
        lines.append("")

    conflicts = report.get("conflicts") or []
    if conflicts:
        lines.append("## Conflicts")
        for conflict in conflicts:
            if isinstance(conflict, Mapping):
                lines.append(
                    f"- `{_bounded(conflict.get('id'), 120)}` kind=`{_bounded(conflict.get('kind'), 80)}` "
                    f"origin=`{_bounded(conflict.get('origin'), 80)}` validation=`{_bounded(conflict.get('validation'), 80)}` "
                    f"status=`{_bounded(conflict.get('status'), 80)}` sides={_bounded(conflict.get('sides', []), 500)}"
                )
        lines.append("")

    dissent = report.get("dissent") or []
    if dissent:
        lines.append("## Dissent / Minority")
        for item in dissent:
            if isinstance(item, Mapping):
                lines.append(
                    f"- `{_bounded(item.get('id'), 120)}` claims={_bounded(item.get('claim_ids', []), 300)} "
                    f"sources={_bounded(item.get('source_ids', []), 300)} reason={_bounded(item.get('reason', ''), 400)}"
                )
        lines.append("")

    pending = report.get("pending") or []
    if pending:
        lines.append("## Pending Verification / Human Decision")
        for item in pending:
            if isinstance(item, Mapping):
                lines.append(
                    f"- `{_bounded(item.get('id'), 120)}` target={_bounded(item.get('target'), 200)} "
                    f"reason=`{_bounded(item.get('reason_code'), 120)}` gaps={_bounded(item.get('gap_reasons', []), 400)} "
                    f"next={_bounded(item.get('verification_next', []), 500)}"
                )
        lines.append("")

    questions = report.get("questions") or []
    if questions:
        lines.append("## Open Questions")
        for item in questions:
            if isinstance(item, Mapping):
                lines.append(
                    f"- `{_bounded(item.get('id'), 120)}` [{_bounded(item.get('status'), 80)}] {_bounded(item.get('text', ''), 500)}"
                )
        lines.append("")

    if report.get("unmentioned_by_analyst"):
        lines.append(
            "## Unmentioned by Analyst\n- "
            + _bounded(report["unmentioned_by_analyst"], 1200)
        )
        lines.append("")
    if report.get("unassigned"):
        lines.append("## Unassigned Items\n- " + _bounded(report["unassigned"], 1200))
        lines.append("")
    lines.append("")
    lines.append(
        "本报告仅组织主张、证据与待决定事项，不修改代码、不发布 PR 评论、不替代人工审批。"
    )
    return "\n".join(lines) + "\n"


def report_preview(report: Mapping[str, Any], *, max_chars: int = 1200) -> str:
    profile = report.get("profile") or {}
    missing = report.get("missing") or []
    coverage = report.get("coverage") or {}
    text = (
        f"profile={profile.get('id')}@{profile.get('version')} "
        f"completeness={report.get('completeness')} "
        f"workflow_status={report.get('workflow_status')} "
        f"expected={coverage.get('expected_participants')} "
        f"valid_originals={coverage.get('valid_originals')} "
        f"checks={((coverage.get('required_checks') or {}).get('checks_covered'))} "
        f"conclusions={len(report.get('conclusions') or [])} "
        f"conflicts={len(report.get('conflicts') or [])} "
        f"missing={len(missing)}"
    )
    if len(text) > max_chars:
        return text[: max_chars - 1] + "…"
    return text


__all__ = ["render_report_markdown", "report_preview"]
