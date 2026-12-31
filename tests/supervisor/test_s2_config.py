"""S2 supervisor config parsing and rollback defaults."""
from __future__ import annotations

import pytest

from agent.config import AsterwyndConfig, ConfigError, SupervisorConfig, load_config


def _write(tmp_path, body: str) -> str:
    path = tmp_path / "asterwynd.yaml"
    path.write_text(body, encoding="utf-8")
    return str(path)


def test_supervisor_config_defaults_disabled(tmp_path):
    config = AsterwyndConfig()
    assert isinstance(config.supervisor, SupervisorConfig)
    assert config.supervisor.enabled is False
    assert config.supervisor.router_model == ""
    assert config.supervisor.router_max_iterations == 8
    assert config.supervisor.summary_chars == 100
    assert config.supervisor.max_inbox_items == 20


def test_supervisor_config_parsed(tmp_path):
    path = _write(
        tmp_path,
        """
supervisor:
  enabled: true
  router_model: gpt-4o-mini
  router_max_iterations: 4
  summary_chars: 80
  max_inbox_items: 10
""",
    )
    config = load_config(path)
    assert config.supervisor.enabled is True
    assert config.supervisor.router_model == "gpt-4o-mini"
    assert config.supervisor.router_max_iterations == 4
    assert config.supervisor.summary_chars == 80
    assert config.supervisor.max_inbox_items == 10


@pytest.mark.parametrize(
    "body",
    [
        "supervisor: null\n",
        "supervisor:\n  enabled: 'yes'\n",
        "supervisor:\n  router_model: 123\n",
        "supervisor:\n  router_max_iterations: 0\n",
        "supervisor:\n  summary_chars: true\n",
        "supervisor:\n  max_inbox_items: -1\n",
    ],
)
def test_supervisor_config_rejects_invalid_values(tmp_path, body):
    path = _write(tmp_path, body)
    with pytest.raises(ConfigError):
        load_config(path)
