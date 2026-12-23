from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest


WEB = Path(__file__).resolve().parents[2] / "web" / "static"


def test_index_registers_deliberation_tab_and_view():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="deliberation-tab"' in html
    assert 'data-tab="deliberation"' in html
    assert 'id="deliberation-view"' in html
    assert '/static/deliberation.js' in html
    assert 'id="delib-workspace-select"' in html
    assert 'id="delib-list"' in html
    assert 'id="delib-content"' in html
    # Required view areas/controls are present.
    for marker in (
        "delib-refresh-btn",
        "delib-status-filter",
        "delib-cancel-btn",
        "delib-export-md-btn",
        "delib-download-json-btn",
        "data-delib-subtab=\"report\"",
        "data-delib-subtab=\"opinions\"",
        "data-delib-subtab=\"conflicts\"",
        "data-delib-subtab=\"evidence\"",
        "data-delib-subtab=\"trace\"",
        "data-delib-subtab=\"cost\"",
    ):
        assert marker in html, marker


def test_deliberation_js_syntax_and_required_behaviors():
    js = (WEB / "deliberation.js").read_text(encoding="utf-8")
    node = shutil.which("node")
    if node:
        proc = subprocess.run(
            [node, "--check", str(WEB / "deliberation.js")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
    # Read APIs & WS endpoints.
    assert "/api/workspaces" in js
    assert "/api/deliberations" in js
    assert "/ws/deliberations/" in js
    assert "/report" in js
    assert "/evidence/" in js
    assert "/cancel" in js
    assert "/groups/" in js and "/revoke" in js
    assert "renderMatters" in js
    assert "renderProgressBar" in js
    # Untrusted content rendered via textContent helpers, not innerHTML.
    assert "innerHTML" not in js
    assert "textContent" in js
    # Assertion card fields and evidence mapping details.
    for token in (
        "assertion_view",
        "assertion_id",
        "predicate",
        "expected",
        "scope",
        "params",
        "effective_relation",
        "mapping_result",
        "verification_next",
        "conflict",
        "dissent",
        "aggregation_llm_calls",
        "phase_workflow_aggregation_count",
        "workflow_id_null_count",
        "accounting_incomplete",
        "usage_unknown",
        "estimated",
        "unmentioned_by_analyst",
        "unassigned",
        "human_required",
        "matters",
        "delib-matter-card",
    ):
        assert token in js, token
    # No approval / merge/apply buttons or misleading positive wording.
    for forbidden in ("approve", "apply", "merge", "可合并", "通过", "批准"):
        assert forbidden not in js.lower(), forbidden
    assert "onHide" in js
    assert "export_md" in js or "export-md" in js or "buildMarkdown" in js


def test_chat_js_switches_to_deliberation_view_and_deep_link():
    chat = (WEB / "chat.js").read_text(encoding="utf-8")
    assert "deliberation-view" in chat
    assert "AsterwyndDeliberation" in chat
    assert "urlParams.get('tab') === 'deliberation'" in chat
    assert "AsterwyndShowView" in chat


def test_deliberation_css_has_layout_and_modal_styles():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    for selector in (
        "#deliberation-view",
        ".delib-layout",
        ".delib-columns",
        ".delib-assertion-card",
        ".delib-modal",
        ".delib-evidence-table",
    ):
        assert selector in css
