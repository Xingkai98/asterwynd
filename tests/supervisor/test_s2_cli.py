"""S2 minimal CLI entry: Bot identity + Thread inspection."""
from __future__ import annotations

import json

from typer.testing import CliRunner

from agent.main import app

runner = CliRunner()


def _write_config(tmp_path, enabled: bool) -> str:
    cfg = tmp_path / "asterwynd.yaml"
    cfg.write_text(
        f"supervisor:\n  enabled: {'true' if enabled else 'false'}\n",
        encoding="utf-8",
    )
    return str(cfg)


def test_cli_bot_create_and_list_persist(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = _write_config(tmp_path, True)
    created = runner.invoke(
        app,
        [
            "supervisor",
            "create-bot",
            "--name",
            "Aster",
            "--persona",
            "assistant",
            "--system-prompt",
            "be concise",
            "--workspace",
            str(tmp_path),
            "--config",
            cfg,
        ],
    )
    assert created.exit_code == 0, created.output
    payload = json.loads(created.output)
    bot_id = payload["bot"]["id"]
    assert payload["bot"]["name"] == "Aster"
    assert payload["session_id"] == f"bot-{bot_id}"

    listed = runner.invoke(
        app,
        [
            "supervisor",
            "bots",
            "--workspace",
            str(tmp_path),
            "--config",
            cfg,
        ],
    )
    assert listed.exit_code == 0, listed.output
    data = json.loads(listed.output)
    assert [b["id"] for b in data["bots"]] == [bot_id]
    assert data["bots"][0]["persona"] == "assistant"

    threads = runner.invoke(
        app,
        [
            "supervisor",
            "threads",
            "--workspace",
            str(tmp_path),
            "--config",
            cfg,
        ],
    )
    assert threads.exit_code == 0, threads.output
    assert json.loads(threads.output)["threads"] == []


def test_cli_supervisor_disabled_reports_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = _write_config(tmp_path, False)
    result = runner.invoke(
        app,
        [
            "supervisor",
            "bots",
            "--workspace",
            str(tmp_path),
            "--config",
            cfg,
        ],
    )
    assert result.exit_code != 0
    assert "supervisor is disabled" in result.output
