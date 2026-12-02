"""``subagents.workflow.serving.*`` 配置解析（change agentic-serving-schedule）。

覆盖 tasks 5.3：默认关闭、合法值解析、越界/非法值 fail fast、
``critical_bonus + depth_cap <= 9``、段落级显式 null 被拒。
"""
from __future__ import annotations

import pytest

from agent.config import (
    AsterwyndConfig,
    ConfigError,
    SubagentsConfig,
    WorkflowLimitsConfig,
    WorkflowServingConfig,
    load_config,
)


def _write(tmp_path, data: str):
    path = tmp_path / "asterwynd.yaml"
    path.write_text(data, encoding="utf-8")
    return path


def test_serving_config_defaults_off_and_does_not_change_existing_defaults():
    config = AsterwyndConfig()
    assert config.subagents.workflow.serving == WorkflowServingConfig(
        enabled=False,
        workflow_deadline_s=None,
        base_priority=0,
        critical_bonus=3,
        depth_cap=6,
    )
    assert WorkflowLimitsConfig(serving=config.subagents.workflow.serving)


def test_serving_config_parses_full_block(tmp_path):
    path = _write(
        tmp_path,
        "subagents:\n"
        "  workflow:\n"
        "    serving:\n"
        "      enabled: true\n"
        "      workflow_deadline_s: 10.0\n"
        "      base_priority: 1\n"
        "      critical_bonus: 3\n"
        "      depth_cap: 6\n",
    )
    config = load_config(config_path=path)
    assert config.subagents.workflow.serving == WorkflowServingConfig(
        enabled=True,
        workflow_deadline_s=10.0,
        base_priority=1,
        critical_bonus=3,
        depth_cap=6,
    )


def test_serving_config_accepts_integer_deadline_and_explicit_null(tmp_path):
    path = _write(
        tmp_path,
        "subagents:\n"
        "  workflow:\n"
        "    serving:\n"
        "      enabled: true\n"
        "      workflow_deadline_s: null\n",
    )
    config = load_config(config_path=path)
    assert config.subagents.workflow.serving.enabled is True
    assert config.subagents.workflow.serving.workflow_deadline_s is None

    path = _write(
        tmp_path,
        "subagents:\n"
        "  workflow:\n"
        "    serving:\n"
        "      workflow_deadline_s: 5\n",
    )
    assert load_config(config_path=path).subagents.workflow.serving.workflow_deadline_s == 5.0


@pytest.mark.parametrize(
    "snippet",
    [
        # 段落级显式 null：不得静默当成未配置
        "subagents:\n  workflow:\n    serving: null\n",
        # enabled 必须是 bool
        "subagents:\n  workflow:\n    serving:\n      enabled: 'yes'\n",
        "subagents:\n  workflow:\n    serving:\n      enabled: 1\n",
        # deadline 必须为正数或 null
        "subagents:\n  workflow:\n    serving:\n      workflow_deadline_s: 0\n",
        "subagents:\n  workflow:\n    serving:\n      workflow_deadline_s: -1\n",
        "subagents:\n  workflow:\n    serving:\n      workflow_deadline_s: '10'\n",
        # priority/bonus/cap 必须为 0–9
        "subagents:\n  workflow:\n    serving:\n      base_priority: 10\n",
        "subagents:\n  workflow:\n    serving:\n      base_priority: -1\n",
        "subagents:\n  workflow:\n    serving:\n      critical_bonus: 10\n",
        "subagents:\n  workflow:\n    serving:\n      depth_cap: 10\n",
        "subagents:\n  workflow:\n    serving:\n      critical_bonus: true\n",
        # critical_bonus + depth_cap <= 9
        "subagents:\n  workflow:\n    serving:\n      critical_bonus: 8\n      depth_cap: 2\n",
        # 未知键
        "subagents:\n  workflow:\n    serving:\n      unknown_key: 1\n",
    ],
)
def test_serving_config_rejects_invalid_values(tmp_path, snippet):
    path = _write(tmp_path, snippet)
    with pytest.raises(ConfigError):
        load_config(config_path=path)


def test_serving_config_absent_section_keeps_defaults(tmp_path):
    path = _write(tmp_path, "subagents:\n  max_active: 2\n")
    config = load_config(config_path=path)
    assert config.subagents.workflow.serving == WorkflowServingConfig()
    # 既有字段解析不受影响。
    assert config.subagents.max_active == 2
    assert isinstance(config.subagents, SubagentsConfig)
