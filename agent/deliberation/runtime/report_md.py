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
        text = _ANSI_RE.sub("", text).replace("\r", " ").replace("\n", " ")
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
    lines.append(f"# Deliberation Report · {profile_id}@{profile_version}")
    lines.append("")
    lines.append(f"- completeness: `{report.get('completeness')}`")
    if workflow_status is not None:
        lines.append(f"- workflow_status: `{workflow_status}`")
    if report.get("workflow_id"):
        lines.append(f"- workflow_id: `{report.get('workflow_id')}`")
    lines.append(f"- evidence_scope: `{report.get('evidence_scope', '')}`")
    lines.append(f"- {_coverage_line(report)}")
    lines.append(f"- {_accounting_line(accounting or report.get('accounting_status'))}")
    lines.append(f"- report_ref: `artifact://workflow/{report.get('workflow_id', '?')}/delib.report`")
    lines.append(f"- manifest_ref: `{report.get('manifest_ref')}`")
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
            lines.append(f"- verdict: `{recommendation.get('verdict')}`")
            lines.append(f"- text: {recommendation.get('text')}")
            lines.append(
                f"- candidate_options: {recommendation.get('candidate_options', [])}"
            )
            if recommendation.get("option_assessments"):
                for option_id, cells in sorted(recommendation["option_assessments"].items()):
                    lines.append(f"- option `{option_id}`: {_bounded(cells, 400)}")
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
            f"- `{matter.get('id')}` kind=`{matter.get('kind')}` "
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
                f"- `{group.get('id')}` origin=`{group.get('origin')}` "
                f"relation=`{group.get('relation')}` validation=`{group.get('validation')}` "
                f"revocable={group.get('revocable')} "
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
        lines.append(f"### {disposition}")
        for conclusion in sorted(
            by_disposition[disposition], key=lambda item: str(item.get("id") or "")
        ):
            lines.append(
                f"#### {conclusion.get('id')} · {conclusion.get('kind')} · "
                f"{conclusion.get('verification') or 'n/a'} / "
                f"{conclusion.get('display_status') or 'n/a'}"
            )
            lines.append(f"- proposition: {_bounded(conclusion.get('proposition', ''), 1000)}")
            if conclusion.get("impact"):
                lines.append(f"- impact: `{conclusion.get('impact')}`")
            if conclusion.get("applies_when"):
                lines.append(f"- applies_when: `{conclusion.get('applies_when')}`")
            lines.append(
                f"- claims: {conclusion.get('claim_ids', [])} · "
                f"assertions: {conclusion.get('assertion_ids', [])} · "
                f"expected: {conclusion.get('expected')}"
            )
            lines.append(
                f"- evidence: {conclusion.get('evidence_ids', [])} · "
                f"conflicts: {conclusion.get('conflict_ids', [])} · "
                f"dissent: {conclusion.get('dissent_ids', [])}"
            )
            if conclusion.get("source_ids") or conclusion.get("raw_refs"):
                lines.append(
                    f"- trace: sources={conclusion.get('source_ids', [])} "
                    f"raw_refs={_bounded(conclusion.get('raw_refs', []), 400)}"
                )
            if conclusion.get("gap_reasons"):
                lines.append(f"- gaps: {conclusion.get('gap_reasons')}")
            if conclusion.get("verification_next"):
                lines.append(f"- verification_next: {conclusion.get('verification_next')}")
            if conclusion.get("action"):
                lines.append(f"- action: {conclusion.get('action')}")
            view = conclusion.get("assertion_view")
            if isinstance(view, Mapping):
                lines.append(
                    f"- assertion `{view.get('assertion_id')}` predicate="
                    f"`{view.get('predicate')}` expected=`{view.get('expected')}` "
                    f"scope={_bounded(view.get('scope'), 200)} "
                    f"params={_bounded(view.get('params'), 300)} "
                    f"validation=`{view.get('validation')}`"
                )
                for evidence in view.get("evidence") or []:
                    lines.append(
                        f"  - evidence `{evidence.get('evidence_id')}` tier="
                        f"`{evidence.get('source_tier')}` relation=`{evidence.get('relation')}` "
                        f"effective=`{evidence.get('effective_relation')}` "
                        f"mapping=`{evidence.get('mapping_result')}`"
                    )
            lines.append("")

    options = report.get("options") or []
    if options:
        lines.append("## Options")
        for option in options:
            if isinstance(option, Mapping):
                lines.append(
                    f"- `{option.get('id')}` {_bounded(option.get('title', ''), 200)}"
                )
        lines.append("")

    conflicts = report.get("conflicts") or []
    if conflicts:
        lines.append("## Conflicts")
        for conflict in conflicts:
            if isinstance(conflict, Mapping):
                lines.append(
                    f"- `{conflict.get('id')}` kind=`{conflict.get('kind')}` "
                    f"origin=`{conflict.get('origin')}` validation=`{conflict.get('validation')}` "
                    f"status=`{conflict.get('status')}` sides={_bounded(conflict.get('sides', []), 500)}"
                )
        lines.append("")

    dissent = report.get("dissent") or []
    if dissent:
        lines.append("## Dissent / Minority")
        for item in dissent:
            if isinstance(item, Mapping):
                lines.append(
                    f"- `{item.get('id')}` claims={item.get('claim_ids', [])} "
                    f"sources={item.get('source_ids', [])} reason={item.get('reason')}"
                )
        lines.append("")

    pending = report.get("pending") or []
    if pending:
        lines.append("## Pending Verification / Human Decision")
        for item in pending:
            if isinstance(item, Mapping):
                lines.append(
                    f"- `{item.get('id')}` target={_bounded(item.get('target'), 200)} "
                    f"reason=`{item.get('reason_code')}` gaps={item.get('gap_reasons', [])} "
                    f"next={item.get('verification_next', [])}"
                )
        lines.append("")

    questions = report.get("questions") or []
    if questions:
        lines.append("## Open Questions")
        for item in questions:
            if isinstance(item, Mapping):
                lines.append(
                    f"- `{item.get('id')}` [{item.get('status')}] {_bounded(item.get('text', ''), 500)}"
                )
        lines.append("")

    if report.get("unmentioned_by_analyst"):
        lines.append(
            "## Unmentioned by Analyst\n- " + ", ".join(report["unmentioned_by_analyst"])
        )
        lines.append("")
    if report.get("unassigned"):
        lines.append("## Unassigned Items\n- " + ", ".join(report["unassigned"]))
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
