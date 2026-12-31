from __future__ import annotations

from pathlib import Path

import pytest

import agent.main as cli
from agent.config import AsterwyndConfig, RsiConfig, load_config
from agent.rsi.store import EvolutionStore
from tests.support.llm_harness import ScriptedLLM


def test_build_agent_core_injects_active_playbook_only_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "build_llm", lambda provider, model=None, config=None: ScriptedLLM())
    store_dir = tmp_path / "rsi-store"
    EvolutionStore(store_dir).ensure_root()
    workspace = tmp_path / "ws"
    workspace.mkdir()

    enabled_config = AsterwyndConfig(
        rsi=RsiConfig(enabled=True, store_dir=store_dir, max_total_chars=1000)
    )
    agent = cli._build_agent_core(
        provider="openai",
        config=enabled_config,
        workspace_root=workspace,
    )
    assert agent._playbook is not None
    assert agent._playbook_max_chars == 1000
    source_names = [source.name for source in agent.context_builder._sources]
    assert "Playbook" in source_names

    # Disabled: loader must not be called and no source is added.
    import agent.rsi.context as rsi_context

    called = {"n": 0}

    def fail_if_called(*args, **kwargs):
        called["n"] += 1
        raise AssertionError("load_active_playbook must not be called when disabled")

    monkeypatch.setattr(rsi_context, "load_active_playbook", fail_if_called)
    disabled_config = AsterwyndConfig(
        rsi=RsiConfig(enabled=False, store_dir=store_dir)
    )
    agent2 = cli._build_agent_core(
        provider="openai",
        config=disabled_config,
        workspace_root=workspace,
    )
    assert called["n"] == 0
    assert agent2._playbook is None
    assert "Playbook" not in [
        source.name for source in agent2.context_builder._sources
    ]


def test_benchmark_cli_does_not_auto_load_active_playbook(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "build_llm", lambda provider, model=None, config=None: ScriptedLLM())
    store_dir = tmp_path / "rsi-store"
    EvolutionStore(store_dir).ensure_root()
    config_path = tmp_path / "asterwynd.yaml"
    config_path.write_text(
        f"rsi:\n  enabled: true\n  store_dir: {store_dir.as_posix()}\n",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = cli._build_benchmark_runner(
        agent="asterwynd",
        source_repo=repo,
        runs_dir=tmp_path / "runs",
        config_path=config_path,
        mode=None,
        parallel=1,
        timeout_seconds=None,
        provider="openai",
        model=None,
        max_iterations=None,
        shell_command=None,
        fake_edit_file=None,
        fake_old_string=None,
        fake_new_string=None,
        keep_worktrees=False,
        clone_cache_dir=None,
    )
    assert runner.agent_runner.playbook is None


def test_build_agent_core_enabled_without_store_does_not_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "build_llm", lambda provider, model=None, config=None: ScriptedLLM())
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = AsterwyndConfig(
        rsi=RsiConfig(enabled=True, store_dir=tmp_path / "missing-store")
    )
    agent = cli._build_agent_core(
        provider="openai",
        config=config,
        workspace_root=workspace,
    )
    assert agent._playbook is None


def test_web_session_manager_injects_playbook_when_enabled(tmp_path):
    from web.session import SessionManager

    store_dir = tmp_path / "rsi-store"
    EvolutionStore(store_dir).ensure_root()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = AsterwyndConfig(
        rsi=RsiConfig(enabled=True, store_dir=store_dir, max_total_chars=1000)
    )
    manager = SessionManager(config=config, workspace_root=workspace)
    session = manager.create_session(ScriptedLLM())
    assert session.agent._playbook is not None
    assert "Playbook" in [
        source.name for source in session.agent.context_builder._sources
    ]

    disabled = AsterwyndConfig(rsi=RsiConfig(enabled=False, store_dir=store_dir))
    manager2 = SessionManager(config=disabled, workspace_root=workspace)
    session2 = manager2.create_session(ScriptedLLM())
    assert session2.agent._playbook is None
