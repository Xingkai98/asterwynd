"""S3 read-only Trigger config parsing / rollback defaults."""
from __future__ import annotations

import pytest

from agent.config import (
    AsterwyndConfig,
    ConfigError,
    TriggerSourceConfig,
    TriggersConfig,
    load_config,
)


def _write(tmp_path, body: str) -> str:
    path = tmp_path / "asterwynd.yaml"
    path.write_text(body, encoding="utf-8")
    return str(path)


def test_triggers_config_defaults_disabled():
    config = AsterwyndConfig()
    assert isinstance(config.triggers, TriggersConfig)
    assert config.triggers.enabled is False
    assert config.triggers.default_bot_id == ""
    assert config.triggers.max_pending_events == 100
    assert config.triggers.sources == ()
    assert config.triggers.rules == ()


def test_triggers_config_parsed(tmp_path):
    path = _write(
        tmp_path,
        """
supervisor:
  enabled: true
triggers:
  enabled: true
  default_bot_id: b1234567890a
  max_pending_events: 7
  sources:
    - id: daily-check
      type: cron
      bot_id: b1234567890a
      schedule: "*/5 * * * *"
      prompt: "check {source}"
      thread_id: t1234567890a
    - id: docs-watch
      type: fs
      enabled: true
      paths: ["docs", "src/app.py"]
      ignore_patterns: ["*.tmp"]
      prompt: "changed {op}: {path}"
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
    )
    config = load_config(path)
    triggers = config.triggers
    assert triggers.enabled is True
    assert triggers.default_bot_id == "b1234567890a"
    assert triggers.max_pending_events == 7
    assert [s.id for s in triggers.sources] == ["daily-check", "docs-watch", "future-ci"]
    cron, fs, reserved = triggers.sources
    assert isinstance(cron, TriggerSourceConfig)
    assert cron.schedule == "*/5 * * * *"
    assert cron.prompt == "check {source}"
    assert cron.thread_id == "t1234567890a"
    assert fs.paths == ("docs", "src/app.py")
    assert fs.ignore_patterns == ("*.tmp",)
    assert fs.bot_id == ""
    assert reserved.type == "ci" and reserved.enabled is False
    assert len(triggers.rules) == 1
    rule = triggers.rules[0]
    assert rule.id == "docs-thread"
    assert rule.path_prefix == "docs/"
    assert rule.thread_id == "t1234567890a"


def test_cron_every_seconds_parsed(tmp_path):
    path = _write(
        tmp_path,
        """
triggers:
  enabled: true
  sources:
    - id: interval
      type: cron
      every_seconds: 60
      bot_id: b1
""",
    )
    config = load_config(path)
    assert config.triggers.sources[0].every_seconds == 60
    assert config.triggers.sources[0].schedule == ""


@pytest.mark.parametrize(
    "body",
    [
        "triggers: null\n",
        "triggers: []\n",
        "triggers:\n  enabled: 'yes'\n",
        "triggers:\n  max_pending_events: 0\n",
        "triggers:\n  max_pending_events: true\n",
        "triggers:\n  max_pending_events: -1\n",
        "triggers:\n  sources: {}\n",
        "triggers:\n  rules: {}\n",
        "triggers:\n  sources:\n    - id: a\n      type: cron\n      schedule: '* * * * *'\n    - id: a\n      type: cron\n      schedule: '* * * * *'\n",
        "triggers:\n  sources:\n    - id: bad/id\n      type: cron\n      schedule: '* * * * *'\n",
        "triggers:\n  sources:\n    - id: x\n      type: nope\n",
        "triggers:\n  sources:\n    - id: x\n      type: ci\n      enabled: true\n",
        "triggers:\n  sources:\n    - id: x\n      type: benchmark\n      enabled: true\n",
        "triggers:\n  sources:\n    - id: x\n      type: im\n      enabled: true\n",
        "triggers:\n  sources:\n    - id: x\n      type: cron\n",
        "triggers:\n  sources:\n    - id: x\n      type: cron\n      schedule: '* * * * *'\n      every_seconds: 60\n",
        "triggers:\n  sources:\n    - id: x\n      type: cron\n      schedule: '61 * * * *'\n",
        "triggers:\n  sources:\n    - id: x\n      type: cron\n      schedule: '* * * *'\n",
        "triggers:\n  sources:\n    - id: x\n      type: cron\n      every_seconds: 0\n",
        "triggers:\n  sources:\n    - id: x\n      type: cron\n      every_seconds: true\n",
        "triggers:\n  sources:\n    - id: x\n      type: cron\n      every_seconds: -2\n",
        "triggers:\n  sources:\n    - id: x\n      type: cron\n      every_seconds: 60\n      paths: ['docs']\n",
        "triggers:\n  sources:\n    - id: x\n      type: fs\n",
        "triggers:\n  sources:\n    - id: x\n      type: fs\n      paths: ['/tmp/x']\n",
        "triggers:\n  sources:\n    - id: x\n      type: fs\n      paths: ['../outside']\n",
        "triggers:\n  sources:\n    - id: x\n      type: fs\n      paths: ['~/docs']\n",
        "triggers:\n  sources:\n    - id: x\n      type: fs\n      paths: ['docs\\\\a']\n",
        "triggers:\n  sources:\n    - id: x\n      type: fs\n      paths: ['docs']\n      schedule: '* * * * *'\n",
        "triggers:\n  sources:\n    - id: x\n      type: ci\n      enabled: false\n      paths: ['docs']\n",
        "triggers:\n  rules:\n    - id: r1\n      source: fs\n",
        "triggers:\n  rules:\n    - id: r1\n      source: nope\n      thread_id: t1\n",
        "triggers:\n  rules:\n    - id: r1\n      thread_id: t1\n    - id: r1\n      thread_id: t2\n",
        "triggers:\n  rules:\n    - id: r1\n      path_prefix: '../docs'\n      thread_id: t1\n",
        "triggers:\n  rules:\n    - id: r1\n      source_id: bad/id\n      thread_id: t1\n",
        "triggers:\n  sources:\n    - id: x\n      type: fs\n      paths: ['docs']\n      enabled: 'no'\n",
    ],
)
def test_triggers_config_rejects_invalid_values(tmp_path, body):
    path = _write(tmp_path, body)
    with pytest.raises(ConfigError):
        load_config(path)


def test_example_yaml_triggers_section_parses_once():
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "asterwynd.example.yaml"
    config = load_config(path)
    assert config.triggers.enabled is False
    assert config.triggers.sources == ()
    assert config.triggers.rules == ()
    text = path.read_text(encoding="utf-8")
    triggers_block = text[text.index("triggers:") :]
    assert triggers_block.count("\n  sources:") == 1
    assert triggers_block.count("\n  rules:") == 1
