"""S3 CLI triggers list/run-once entry and disabled rollback."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from typer.testing import CliRunner

from agent.main import app

runner = CliRunner()


def _write_config(tmp_path, *, supervisor_enabled: bool, triggers_enabled: bool) -> str:
    cfg = tmp_path / "asterwynd.yaml"
    cfg.write_text(
        f"""
supervisor:
  enabled: {'true' if supervisor_enabled else 'false'}
triggers:
  enabled: {'true' if triggers_enabled else 'false'}
  default_bot_id: b1234567890a
  max_pending_events: 9
  sources:
    - id: daily-check
      type: cron
      bot_id: b1234567890a
      schedule: "*/5 * * * *"
      prompt: "check"
    - id: docs-watch
      type: fs
      bot_id: b1234567890a
      paths: ["docs"]
      prompt: "changed {{op}}: {{path}}"
    - id: future-ci
      type: ci
      enabled: false
  rules:
    - id: docs-thread
      source: fs
      source_id: docs-watch
      path_prefix: docs/
      bot_id: b1234567890a
      thread_id: t1234567890a
""",
        encoding="utf-8",
    )
    return str(cfg)


def test_cli_triggers_list_outputs_readonly_sources_without_llm(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = _write_config(tmp_path, supervisor_enabled=True, triggers_enabled=False)
    result = runner.invoke(
        app,
        [
            "supervisor",
            "triggers",
            "list",
            "--workspace",
            str(tmp_path),
            "--config",
            cfg,
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["enabled"] is False
    assert payload["default_bot_id"] == "b1234567890a"
    assert payload["max_pending_events"] == 9
    by_id = {source["id"]: source for source in payload["sources"]}
    assert by_id["daily-check"]["type"] == "cron"
    assert by_id["daily-check"]["implemented"] is True
    assert by_id["daily-check"]["read_only"] is True
    assert by_id["docs-watch"]["type"] == "fs"
    assert by_id["docs-watch"]["paths"] == ["docs"]
    assert by_id["future-ci"]["implemented"] is False
    assert by_id["future-ci"]["enabled"] is False
    assert payload["rules"][0]["thread_id"] == "t1234567890a"


def test_cli_triggers_run_once_disabled_reports_error_before_llm(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = _write_config(tmp_path, supervisor_enabled=True, triggers_enabled=False)
    result = runner.invoke(
        app,
        [
            "supervisor",
            "triggers",
            "run-once",
            "--workspace",
            str(tmp_path),
            "--config",
            cfg,
        ],
    )
    assert result.exit_code != 0
    assert "triggers is disabled" in result.output


def test_cli_triggers_run_once_supervisor_disabled_reports_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = _write_config(tmp_path, supervisor_enabled=False, triggers_enabled=True)
    result = runner.invoke(
        app,
        [
            "supervisor",
            "triggers",
            "run-once",
            "--workspace",
            str(tmp_path),
            "--config",
            cfg,
        ],
    )
    assert result.exit_code != 0
    assert "supervisor is disabled" in result.output


def test_cli_triggers_run_once_invalid_now_reports_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = _write_config(tmp_path, supervisor_enabled=True, triggers_enabled=True)
    result = runner.invoke(
        app,
        [
            "supervisor",
            "triggers",
            "run-once",
            "--now",
            "not-a-timestamp",
            "--workspace",
            str(tmp_path),
            "--config",
            cfg,
        ],
    )
    assert result.exit_code != 0
    assert "invalid trigger timestamp" in result.output


def test_web_server_does_not_import_triggers_at_module_load():
    repo_root = Path(__file__).resolve().parents[2]
    code = (
        "import sys, web.server; "
        "assert 'agent.triggers.runtime' not in sys.modules, "
        "sorted(k for k in sys.modules if k.startswith('agent.triggers'))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr


def test_cli_triggers_run_once_unknown_source_exits_nonzero(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = _write_config(tmp_path, supervisor_enabled=True, triggers_enabled=True)
    result = runner.invoke(
        app,
        [
            "supervisor",
            "triggers",
            "run-once",
            "--source",
            "does-not-exist",
            "--workspace",
            str(tmp_path),
            "--config",
            cfg,
        ],
    )
    assert result.exit_code != 0
    assert "unknown trigger source" in result.output
