from pathlib import Path

import pytest

from agent.config import ConfigError, ConfigOverrides, load_config
from agent.run_config import AgentMode
from agent.tool_permissions import ToolCapability, ToolRiskLevel


def test_load_config_uses_defaults_when_yaml_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    monkeypatch.delenv("ASTERWYND_BENCHMARK_PARALLEL", raising=False)

    config = load_config(start_dir=tmp_path)

    assert config.agent.default_mode is AgentMode.BUILD
    assert config.tools.ignore_patterns == ()
    assert config.tools.command_denylist == ()
    assert config.tools.code_intelligence.tree_sitter_max_file_bytes == 262144
    assert config.tools.web_search.providers == ()
    assert config.tools.display.max_result_chars == 4000
    assert config.tools.display.max_result_lines == 80
    assert config.tools.display.preview_chars == 1200
    assert config.tools.read.max_lines == 2000
    assert config.tools.read.max_bytes == 128 * 1024
    assert config.skills.roots == (tmp_path / "skills",)
    assert config.benchmark.parallel == 1
    assert config.benchmark.timeout_seconds == 600


def test_load_config_reads_yaml(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
agent:
  default_mode: plan
modes:
  build:
    permission_profile: strict_build
    deny_tools:
      - Bash
permissions:
  profiles:
    strict_build:
      allowed_capabilities:
        - workspace_read
        - workspace_write
      auto_approve_max_risk: low
      approval_required_max_risk: medium
      denied_tools:
        - WebFetch
tools:
  ignore_patterns:
    - .cache
  command_denylist:
    - dangerous-cmd
  code_intelligence:
    tree_sitter_max_file_bytes: 1234
  web_search:
    providers:
      - tavily
      - name: brave
        enabled: false
      - duckduckgo-html
  display:
    max_result_chars: 2000
    max_result_lines: 40
    preview_chars: 600
  read:
    max_lines: 123
    max_bytes: 4567
skills:
  roots:
    - ./team-skills
    - $ASTERWYND_TEST_SKILLS
benchmark:
  parallel: 3
  timeout_seconds: 42
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ASTERWYND_TEST_SKILLS", str(tmp_path / "env-skills"))

    config = load_config(start_dir=tmp_path)

    assert config.agent.default_mode is AgentMode.PLAN
    assert config.mode_config(AgentMode.BUILD).deny_tools == ("Bash",)
    assert config.mode_config(AgentMode.BUILD).permission_profile == "strict_build"
    strict_profile = config.permissions.profiles["strict_build"]
    assert strict_profile.allowed_capabilities == frozenset({
        ToolCapability.WORKSPACE_READ,
        ToolCapability.WORKSPACE_WRITE,
    })
    assert strict_profile.auto_approve_max_risk is ToolRiskLevel.LOW
    assert strict_profile.approval_required_max_risk is ToolRiskLevel.MEDIUM
    assert strict_profile.denied_tools == frozenset({"WebFetch"})
    assert config.permission_profiles_by_mode()[AgentMode.BUILD] == strict_profile
    assert config.tools.ignore_patterns == (".cache",)
    assert config.tools.command_denylist == ("dangerous-cmd",)
    assert config.tools.code_intelligence.tree_sitter_max_file_bytes == 1234
    assert config.tools.web_search.providers[0].name == "tavily"
    assert config.tools.web_search.providers[0].enabled is True
    assert config.tools.web_search.providers[1].name == "brave"
    assert config.tools.web_search.providers[1].enabled is False
    assert config.tools.web_search.providers[2].name == "duckduckgo-html"
    assert config.tools.web_search.providers[2].enabled is True
    assert config.tools.display.max_result_chars == 2000
    assert config.tools.display.max_result_lines == 40
    assert config.tools.display.preview_chars == 600
    assert config.tools.read.max_lines == 123
    assert config.tools.read.max_bytes == 4567
    assert config.skills.roots == (
        tmp_path / "skills",
        tmp_path / "team-skills",
        tmp_path / "env-skills",
    )
    assert config.benchmark.parallel == 3
    assert config.benchmark.timeout_seconds == 42


def test_load_config_parses_subagents_section(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
subagents:
  max_concurrent_runs: 6
  max_depth: 2
  budget:
    max_tokens: 12000
    max_time_s: 45.5
""",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)
    # 旧键 max_concurrent_runs 迁到 max_active（兼容别名仍可读）
    assert config.subagents.max_active == 6
    assert config.subagents.max_concurrent_runs == 6
    assert config.subagents.max_depth == 2
    assert config.subagents.default_max_tokens == 12000
    assert config.subagents.default_max_time_s == 45.5


def test_load_config_parses_subagents_queue_section(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
subagents:
  max_active: 7
  max_queued_runs: 3
  max_spawns: 42
""",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)
    assert config.subagents.max_active == 7
    assert config.subagents.max_queued_runs == 3
    assert config.subagents.max_spawns == 42


def test_load_config_max_active_wins_over_legacy_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "subagents:\n  max_active: 7\n  max_concurrent_runs: 2\n", encoding="utf-8"
    )
    config = load_config(start_dir=tmp_path)
    assert config.subagents.max_active == 7


def test_load_config_subagents_defaults_when_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "agent:\n  default_mode: plan\n", encoding="utf-8"
    )
    config = load_config(start_dir=tmp_path)
    assert config.subagents.max_active == 5
    assert config.subagents.max_concurrent_runs == 5
    assert config.subagents.max_queued_runs == 20
    assert config.subagents.max_spawns == 200
    assert config.subagents.max_depth == 3
    assert config.subagents.default_max_tokens is None


def test_invalid_subagents_config_fails_fast(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "subagents:\n  max_depth: 0\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="max_depth"):
        load_config(start_dir=tmp_path)


def test_invalid_skill_roots_config_fails_fast(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
skills:
  roots: ./skills
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="skills.roots"):
        load_config(start_dir=tmp_path)


def test_invalid_read_output_config_fails_fast(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "tools:\n  read:\n    max_lines: 0\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="tools.read.max_lines"):
        load_config(start_dir=tmp_path)


def test_environment_overrides_yaml_for_supported_fields(tmp_path, monkeypatch):
    (tmp_path / "asterwynd.yaml").write_text(
        """
agent:
  default_mode: plan
benchmark:
  parallel: 2
  timeout_seconds: 30
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ASTERWYND_MODE", "read_only")
    monkeypatch.setenv("ASTERWYND_BENCHMARK_PARALLEL", "4")
    monkeypatch.setenv("ASTERWYND_BENCHMARK_TIMEOUT", "90")

    config = load_config(start_dir=tmp_path)

    assert config.agent.default_mode is AgentMode.READ_ONLY
    assert config.benchmark.parallel == 4
    assert config.benchmark.timeout_seconds == 90


def test_cli_overrides_environment_and_yaml(tmp_path, monkeypatch):
    (tmp_path / "asterwynd.yaml").write_text(
        """
agent:
  default_mode: plan
benchmark:
  parallel: 2
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ASTERWYND_MODE", "read_only")
    monkeypatch.setenv("ASTERWYND_BENCHMARK_PARALLEL", "4")

    config = load_config(
        start_dir=tmp_path,
        cli_overrides=ConfigOverrides(
            default_mode="build",
            benchmark_parallel=5,
        ),
    )

    assert config.agent.default_mode is AgentMode.BUILD
    assert config.benchmark.parallel == 5


def test_explicit_config_path_must_exist(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(config_path=tmp_path / "missing.yaml")


def test_invalid_yaml_fails_fast(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text("agent: [", encoding="utf-8")

    with pytest.raises(ConfigError, match="Invalid YAML"):
        load_config(start_dir=tmp_path)


def test_discovers_yaml_from_child_until_git_root(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "asterwynd.yaml").write_text(
        "agent:\n  default_mode: plan\n",
        encoding="utf-8",
    )
    child = tmp_path / "src" / "pkg"
    child.mkdir(parents=True)

    config = load_config(start_dir=child)

    assert config.path == tmp_path / "asterwynd.yaml"
    assert config.agent.default_mode is AgentMode.PLAN


def test_discovery_stops_at_git_root(tmp_path):
    parent = tmp_path / "parent"
    repo = parent / "repo"
    child = repo / "src"
    child.mkdir(parents=True)
    (parent / "asterwynd.yaml").write_text(
        "agent:\n  default_mode: plan\n",
        encoding="utf-8",
    )
    (repo / ".git").mkdir()

    config = load_config(start_dir=child)

    assert config.path is None
    assert config.agent.default_mode is AgentMode.BUILD


def test_tool_strategy_environment_variables_are_not_config_inputs(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTERWYND_IGNORE_PATTERNS", "env_cache")
    monkeypatch.setenv("ASTERWYND_COMMAND_DENYLIST", "env-danger")

    config = load_config(start_dir=tmp_path)

    assert config.tools.ignore_patterns == ()
    assert config.tools.command_denylist == ()


def test_invalid_tool_display_config_fails_fast(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  display:
    max_result_chars: 0
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="tools.display.max_result_chars"):
        load_config(start_dir=tmp_path)


def test_unknown_permission_profile_fails_fast(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
modes:
  build:
    permission_profile: missing
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="Unknown permission_profile"):
        load_config(start_dir=tmp_path)


def test_unknown_permission_capability_fails_fast(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
permissions:
  profiles:
    strict:
      allowed_capabilities:
        - unknown_capability
      auto_approve_max_risk: low
      approval_required_max_risk: medium
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="unsupported capability"):
        load_config(start_dir=tmp_path)


def test_unknown_permission_risk_level_fails_fast(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
permissions:
  profiles:
    strict:
      allowed_capabilities:
        - workspace_read
      auto_approve_max_risk: critical
      approval_required_max_risk: medium
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="unsupported risk level"):
        load_config(start_dir=tmp_path)


def test_permission_profile_rejects_conflicting_risk_thresholds(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
permissions:
  profiles:
    strict:
      allowed_capabilities:
        - workspace_read
      auto_approve_max_risk: high
      approval_required_max_risk: medium
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="approval_required_max_risk"):
        load_config(start_dir=tmp_path)


def test_invalid_code_intelligence_config_fails_fast(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  code_intelligence:
    tree_sitter_max_file_bytes: 0
""",
        encoding="utf-8",
    )

    with pytest.raises(
        ConfigError,
        match="tools.code_intelligence.tree_sitter_max_file_bytes",
    ):
        load_config(start_dir=tmp_path)


def test_invalid_web_search_provider_config_fails_fast(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  web_search:
    providers:
      - name: brave
        enabled: "yes"
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"tools\.web_search\.providers\[0\]\.enabled"):
        load_config(start_dir=tmp_path)


def test_unknown_web_search_provider_fails_fast(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  web_search:
    providers:
      - name: brve
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="unsupported search provider"):
        load_config(start_dir=tmp_path)


def test_lsp_config_defaults_when_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    config = load_config(start_dir=tmp_path)

    assert config.tools.code_intelligence.lsp.servers == ()
    assert config.tools.code_intelligence.lsp.default_request_timeout_ms == 3000
    assert config.tools.code_intelligence.lsp.max_diagnostics_per_file == 50


def test_lsp_config_parses_servers(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  code_intelligence:
    lsp:
      servers:
        - language: python
          command: ["pylsp"]
          root_markers: ["pyproject.toml", "setup.py"]
          initialize_timeout_ms: 6000
          request_timeout_ms: 2500
        - language: typescript
          command: "typescript-language-server"
          args: ["--stdio"]
          enabled: false
      max_diagnostics_per_file: 30
      max_references: 80
""",
        encoding="utf-8",
    )

    config = load_config(start_dir=tmp_path)
    lsp = config.tools.code_intelligence.lsp

    assert len(lsp.servers) == 2
    py = lsp.servers[0]
    assert py.language == "python"
    assert py.command == ("pylsp",)
    assert py.root_markers == ("pyproject.toml", "setup.py")
    assert py.initialize_timeout_ms == 6000
    assert py.request_timeout_ms == 2500
    assert py.enabled is True

    ts = lsp.servers[1]
    assert ts.language == "typescript"
    assert ts.command == ("typescript-language-server",)
    assert ts.args == ("--stdio",)
    assert ts.enabled is False

    assert lsp.max_diagnostics_per_file == 30
    assert lsp.max_references == 80

    assert lsp.server_for("python") is py
    assert lsp.server_for("Python") is py
    assert lsp.server_for("typescript") is None  # disabled
    assert lsp.server_for("rust") is None


def test_lsp_server_command_required(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  code_intelligence:
    lsp:
      servers:
        - language: python
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"servers\[0\]\.command"):
        load_config(start_dir=tmp_path)


def test_lsp_server_language_required(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  code_intelligence:
    lsp:
      servers:
        - command: ["pylsp"]
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"servers\[0\]\.language"):
        load_config(start_dir=tmp_path)


def test_lsp_server_invalid_initialize_timeout(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  code_intelligence:
    lsp:
      servers:
        - language: python
          command: ["pylsp"]
          initialize_timeout_ms: 0
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="initialize_timeout_ms"):
        load_config(start_dir=tmp_path)


def test_lsp_invalid_max_diagnostics(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  code_intelligence:
    lsp:
      max_diagnostics_per_file: 0
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="max_diagnostics_per_file"):
        load_config(start_dir=tmp_path)


def test_lsp_servers_must_be_list(tmp_path):
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  code_intelligence:
    lsp:
      servers: "not a list"
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="servers must be a list"):
        load_config(start_dir=tmp_path)


def test_tools_selection_and_quality_parsed(tmp_path, monkeypatch):
    """回归：tools.selection / tools.quality 配置段应从 YAML 解析（审阅发现未接入）。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
tools:
  selection:
    enabled: true
    top_k: 8
    latency_budget_ms: 75.0
    dedup_threshold: 0.65
  quality:
    enabled: true
    window_size: 30
    degrade_threshold: 0.5
    min_samples: 3
""",
        encoding="utf-8",
    )

    config = load_config(start_dir=tmp_path)

    assert config.tools.selection.enabled is True
    assert config.tools.selection.top_k == 8
    assert config.tools.selection.latency_budget_ms == 75.0
    assert config.tools.selection.dedup_threshold == 0.65
    assert config.tools.quality.enabled is True
    assert config.tools.quality.window_size == 30
    assert config.tools.quality.degrade_threshold == 0.5
    assert config.tools.quality.min_samples == 3


def test_mcp_health_parsed(tmp_path, monkeypatch):
    """回归：mcp.health 配置段应从 YAML 解析（审阅发现未接入）。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
mcp:
  health:
    enabled: true
    health_check_interval_s: 15.0
    degrade_failure_threshold: 0.6
""",
        encoding="utf-8",
    )

    config = load_config(start_dir=tmp_path)

    assert config.mcp.health.enabled is True
    assert config.mcp.health.health_check_interval_s == 15.0
    assert config.mcp.health.degrade_failure_threshold == 0.6


def test_load_config_parses_sandbox_section(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
sandbox:
  backend: docker
  image: python:3.10-slim
  memory_mb: 512
  cpus: 1.5
  timeout_seconds: 45
""",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)

    assert config.sandbox.backend == "docker"
    assert config.sandbox.image == "python:3.10-slim"
    assert config.sandbox.memory_mb == 512
    assert config.sandbox.cpus == 1.5
    assert config.sandbox.timeout_seconds == 45


def test_sandbox_defaults_when_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "agent:\n  default_mode: build\n", encoding="utf-8"
    )
    config = load_config(start_dir=tmp_path)

    assert config.sandbox.backend == "process"
    assert config.sandbox.image == "alpine:latest"
    assert config.sandbox.memory_mb is None
    assert config.sandbox.cpus is None
    assert config.sandbox.timeout_seconds == 30.0


def test_invalid_sandbox_memory_fails_fast(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "sandbox:\n  memory_mb: 0\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError):
        load_config(start_dir=tmp_path)


def test_invalid_sandbox_cpus_fails_fast(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "sandbox:\n  cpus: -2\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError):
        load_config(start_dir=tmp_path)


def test_load_config_parses_memory_section(tmp_path, monkeypatch):
    """Regression (grill): memory config exposes the decay-threshold and
    decay-interval knobs, not just the original six."""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
memory:
  archive_after_days: 45
  recency_halflife_days: 20
  importance_default: 4
  recall_top_k: 3
  summary_tokens: 60
  dedup_recall_threshold: 0.6
  decay_threshold: 2.0
  decay_interval_seconds: 7200
""",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)

    assert config.memory.archive_after_days == 45
    assert config.memory.recency_halflife_days == 20
    assert config.memory.importance_default == 4
    assert config.memory.recall_top_k == 3
    assert config.memory.summary_tokens == 60
    assert config.memory.dedup_recall_threshold == 0.6
    assert config.memory.decay_threshold == 2.0
    assert config.memory.decay_interval_seconds == 7200


def test_memory_defaults_when_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "agent:\n  default_mode: build\n", encoding="utf-8"
    )
    config = load_config(start_dir=tmp_path)

    assert config.memory.decay_threshold == 1.5
    assert config.memory.decay_interval_seconds == 3600
    assert config.memory.archive_after_days == 30


def test_memory_decay_threshold_null_disables_gate(tmp_path, monkeypatch):
    """decay_threshold: null must parse to None (pure time-based archival)."""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "memory:\n  decay_threshold: null\n", encoding="utf-8"
    )
    config = load_config(start_dir=tmp_path)
    assert config.memory.decay_threshold is None


def test_invalid_memory_decay_threshold_fails_fast(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "memory:\n  decay_threshold: not-a-number\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError):
        load_config(start_dir=tmp_path)


def test_memory_decay_threshold_bool_rejected(tmp_path, monkeypatch):
    """Regression (review Round 3): `decay_threshold: false` must not silently
    parse to 0.0 (which would effectively never archive); a bool is a config
    mistake and should fail fast."""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "memory:\n  decay_threshold: false\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError):
        load_config(start_dir=tmp_path)


def test_parse_web_pending_interaction_timeouts_default(tmp_path, monkeypatch):
    """change web-reconnect-pending-interaction tasks 1.4：WebConfig 两项超时缺省值。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    monkeypatch.delenv("ASTERWYND_BENCHMARK_PARALLEL", raising=False)

    config = load_config(start_dir=tmp_path)

    assert config.web.question_timeout_seconds == 300
    assert config.web.approval_timeout_seconds == 600


def test_parse_web_pending_interaction_timeouts_override(tmp_path, monkeypatch):
    """tasks 1.4：两项超时可配置（Q1 要求必须是可配置参数）。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
web:
  question_timeout_seconds: 42
  approval_timeout_seconds: 99
""",
        encoding="utf-8",
    )

    config = load_config(start_dir=tmp_path)

    assert config.web.question_timeout_seconds == 42
    assert config.web.approval_timeout_seconds == 99


@pytest.mark.parametrize(
    "field,value",
    [
        ("question_timeout_seconds", 0),
        ("approval_timeout_seconds", 0),
        ("question_timeout_seconds", -5),
        ("approval_timeout_seconds", -5),
    ],
)
def test_parse_web_pending_interaction_timeouts_reject_non_positive(
    tmp_path, monkeypatch, field, value
):
    """tasks 1.4/M15：0 或负数会退化成「立即超时」，必须结构化拒绝。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        f"""
web:
  {field}: {value}
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(start_dir=tmp_path)

    assert f"web.{field}" in str(excinfo.value)


def test_parse_web_pending_interaction_timeouts_reject_non_integer(tmp_path, monkeypatch):
    """tasks 1.4：非整数同样拒绝。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
web:
  approval_timeout_seconds: "soon"
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(start_dir=tmp_path)

    assert "web.approval_timeout_seconds" in str(excinfo.value)


def test_parse_web_pending_interaction_timeouts_reject_bool(tmp_path, monkeypatch):
    """review Issue 4 回归：YAML 的 ``true`` 不能当正整数接受。

    ``isinstance(True, int)`` 为真，bool 一旦漏过去，``asyncio.wait_for(timeout=True)``
    等价于 **1 秒**超时——配置「看起来生效」而审批几乎必然 unavailable。
    """
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
web:
  approval_timeout_seconds: true
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(start_dir=tmp_path)

    assert "web.approval_timeout_seconds" in str(excinfo.value)


def test_team_section_defaults_when_absent(tmp_path, monkeypatch):
    """群聊板块的运行参数缺省值（change web-agent-group-chat，Q4 拍板上限 50）。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    config = load_config(start_dir=tmp_path)
    assert config.team.max_sessions == 50
    assert config.team.turn_timeout_seconds == 240.0
    assert config.team.extra_turns == 4 and config.team.admin_extra_turns == 4
    assert config.team.turns_each == 2 and config.team.admin_turns_each == 4


def test_team_section_parses_overrides(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
team:
  max_sessions: 3
  turn_timeout_seconds: 30
  extra_turns: 0
""",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)
    assert config.team.max_sessions == 3
    assert config.team.turn_timeout_seconds == 30.0
    assert config.team.extra_turns == 0


def test_team_max_sessions_rejects_bool_and_zero(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "team:\n  max_sessions: true\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(start_dir=tmp_path)
    assert "team.max_sessions" in str(excinfo.value)


def test_memory_review_defaults_and_overrides(tmp_path, monkeypatch):
    """记忆 review 的开关与阈值（Decision 17）；阈值缺省 30（与参照同值）。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    defaults = load_config(start_dir=tmp_path)
    assert defaults.memory.review_enabled is True
    assert defaults.memory.review_group_lag == 30
    assert defaults.memory.review_read_limit == 24
    assert defaults.memory.review_model is None

    (tmp_path / "asterwynd.yaml").write_text(
        """
memory:
  review_enabled: false
  review_group_lag: 5
  review_model: small-model
""",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)
    assert config.memory.review_enabled is False
    assert config.memory.review_group_lag == 5
    assert config.memory.review_model == "small-model"


# --- tools.allowed_write_paths（change: guard-write-allowlist） ---------------


def test_allowed_write_paths_defaults_to_empty(tmp_path, monkeypatch):
    """缺省为空 tuple ⇒ deny 默认不变（U4/U2）。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    config = load_config(start_dir=tmp_path)
    assert config.tools.allowed_write_paths == ()


def test_allowed_write_paths_parsed_from_yaml(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "tools:\n  allowed_write_paths:\n    - .env\n    - config/.env\n",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)
    assert config.tools.allowed_write_paths == (".env", "config/.env")


@pytest.mark.parametrize(
    "entry",
    [
        "**/*",  # 匹配一切（会连 .git/config 一起打开）
        "*.env",  # glob 元字符
        "config/*.env",
        ".env?",
        "[.]env",
        "/etc/.env",  # 绝对路径
        "../outside.env",  # `..` 段
        "config/../.env",
        "config/",  # 目录形式（尾 `/`）
    ],
)
def test_allowed_write_paths_rejects_invalid_entries(tmp_path, monkeypatch, entry):
    """U2：非法条目在**解析期** fail fast，报可读错误（不是运行时静默失效）。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        f"tools:\n  allowed_write_paths:\n    - '{entry}'\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="tools.allowed_write_paths"):
        load_config(start_dir=tmp_path)


def test_allowed_write_paths_rejects_non_list(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        "tools:\n  allowed_write_paths: .env\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="tools.allowed_write_paths"):
        load_config(start_dir=tmp_path)


@pytest.mark.parametrize(
    "entry",
    [
        "./.env",  # 前导 `./`
        "a//b",  # 重复斜杠
        "a/./b",  # 含 `.` 段
        "a\\b",  # 反斜杠分隔
        ".",  # 落成空路径
    ],
)
def test_allowed_write_paths_rejects_non_canonical_spelling(tmp_path, monkeypatch, entry):
    """非规范拼写 fail fast（U2 + Decision 3 的实现期收紧，building-review N-1）。

    这类条目**永远匹配不上** `WorkspacePolicy.relative_path()` 的返回值 ⇒ 接受
    它就等于给一份安全白名单制造**静默 no-op**（用户以为开了、实际没开）。故与
    U2 的四类并列，在解析期 fail fast。
    """
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        f"tools:\n  allowed_write_paths:\n    - '{entry}'\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="tools.allowed_write_paths"):
        load_config(start_dir=tmp_path)


@pytest.mark.parametrize("entry", [" .env", ".env ", "  config/.env  "])
def test_allowed_write_paths_strips_surrounding_whitespace(tmp_path, monkeypatch, entry):
    """条目两端空白由既有 `_parse_string_list` 的 `strip()` 兜住，不算非规范拼写。"""
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        f"tools:\n  allowed_write_paths:\n    - '{entry}'\n", encoding="utf-8"
    )
    config = load_config(start_dir=tmp_path)
    assert config.tools.allowed_write_paths == (entry.strip(),)


def test_parse_web_followup_queue_config_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    config = load_config(start_dir=tmp_path)
    assert config.web.followup_queue_enabled is True
    assert config.web.followup_queue_max_size == 20


def test_parse_web_followup_queue_config_override(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
web:
  followup_queue_enabled: false
  followup_queue_max_size: 7
""",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)
    assert config.web.followup_queue_enabled is False
    assert config.web.followup_queue_max_size == 7


@pytest.mark.parametrize(
    "field,value",
    [
        ("followup_queue_enabled", "yes"),
        ("followup_queue_enabled", 1),
        ("followup_queue_max_size", 0),
        ("followup_queue_max_size", -1),
        ("followup_queue_max_size", "2"),
        ("followup_queue_max_size", True),
        ("followup_queue_max_size", False),
    ],
)
def test_parse_web_followup_queue_rejects_invalid(tmp_path, monkeypatch, field, value):
    import json as _json

    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    yaml_value = _json.dumps(value)
    (tmp_path / "asterwynd.yaml").write_text(
        f"web:\n  {field}: {yaml_value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(start_dir=tmp_path)
    assert f"web.{field}" in str(excinfo.value)


def test_parse_cost_budget_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    config = load_config(start_dir=tmp_path)
    assert config.cost_budget.daily_usd == 0.0
    assert config.cost_budget.reserve_usd_per_call == 0.0


def test_parse_cost_budget_override(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
cost_budget:
  daily_usd: 2.5
  reserve_usd_per_call: 0.05
""",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)
    assert config.cost_budget.daily_usd == 2.5
    assert config.cost_budget.reserve_usd_per_call == 0.05


@pytest.mark.parametrize(
    "yaml_text",
    [
        "cost_budget:\n  daily_usd: -1\n",
        "cost_budget:\n  daily_usd: true\n",
        "cost_budget:\n  daily_usd: '1.0'\n",
        "cost_budget:\n  daily_usd: null\n",
        "cost_budget:\n  reserve_usd_per_call: -0.1\n",
        "cost_budget:\n  reserve_usd_per_call: false\n",
        "cost_budget: null\n",
        "cost_budget: 1.0\n",
    ],
)
def test_parse_cost_budget_rejects_invalid(tmp_path, monkeypatch, yaml_text):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(yaml_text, encoding="utf-8")
    with pytest.raises(ConfigError, match="cost_budget"):
        load_config(start_dir=tmp_path)


@pytest.mark.parametrize(
    "yaml_text",
    [
        "cost_budget:\n  daily_usd: .nan\n",
        "cost_budget:\n  daily_usd: .inf\n",
        "cost_budget:\n  daily_usd: -.inf\n",
        "cost_budget:\n  reserve_usd_per_call: .nan\n",
        "cost_budget:\n  reserve_usd_per_call: .inf\n",
        "subagents:\n  budget:\n    max_tokens: 10\n  workflow:\n    budget:\n      max_total_cost_usd: .inf\n",
        "subagents:\n  workflow:\n    budget:\n      max_wall_time_s: .nan\n",
    ],
)
def test_parse_budget_rejects_non_finite_values(tmp_path, monkeypatch, yaml_text):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(yaml_text, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(start_dir=tmp_path)


def test_rsi_config_defaults_and_null(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    config = load_config(start_dir=tmp_path)
    assert config.rsi.enabled is False
    assert config.rsi.store_dir is None
    assert config.rsi.max_entries == 40
    assert config.rsi.max_entry_chars == 400
    assert config.rsi.max_total_chars == 6000
    assert config.rsi.default_generations == 3
    assert config.rsi.gate_require_significance is False

    (tmp_path / "asterwynd.yaml").write_text("rsi: null\n", encoding="utf-8")
    config = load_config(start_dir=tmp_path)
    assert config.rsi.enabled is False
    assert config.rsi.store_dir is None


def test_rsi_config_parses_valid_section_and_store_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(
        """
rsi:
  enabled: true
  store_dir: ./rsi-store
  max_entries: 20
  max_entry_chars: 300
  max_total_chars: 5000
  default_generations: 7
  gate_require_significance: true
""",
        encoding="utf-8",
    )
    config = load_config(start_dir=tmp_path)
    assert config.rsi.enabled is True
    assert config.rsi.store_dir == (tmp_path / "rsi-store").resolve()
    assert config.rsi.max_entries == 20
    assert config.rsi.max_entry_chars == 300
    assert config.rsi.max_total_chars == 5000
    assert config.rsi.default_generations == 7
    assert config.rsi.gate_require_significance is True


@pytest.mark.parametrize(
    "yaml_text",
    [
        "rsi:\n  max_entries: 0\n",
        "rsi:\n  max_entries: 1\n",
        "rsi:\n  max_entries: true\n",
        "rsi:\n  max_entry_chars: 50\n",
        "rsi:\n  max_total_chars: 100\n",
        "rsi:\n  max_total_chars: 20001\n",
        "rsi:\n  max_entry_chars: 700\n  max_total_chars: 600\n",
        "rsi:\n  default_generations: 0\n",
        "rsi:\n  enabled: maybe\n",
        "rsi:\n  enabled: 'true'\n",
        "rsi:\n  gate_require_significance: 'false'\n",
        "rsi:\n  store_dir: 123\n",
        "rsi: []\n",
    ],
)
def test_invalid_rsi_config_fails_fast(tmp_path, monkeypatch, yaml_text):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    (tmp_path / "asterwynd.yaml").write_text(yaml_text, encoding="utf-8")
    with pytest.raises(ConfigError, match="rsi"):
        load_config(start_dir=tmp_path)


def test_rsi_store_dir_supports_env_expansion(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTERWYND_MODE", raising=False)
    monkeypatch.setenv("ASTERWYND_RSI_TEST_STORE", str(tmp_path / "env-store"))
    (tmp_path / "asterwynd.yaml").write_text(
        "rsi:\n  store_dir: $ASTERWYND_RSI_TEST_STORE\n", encoding="utf-8"
    )
    config = load_config(start_dir=tmp_path)
    assert config.rsi.store_dir == (tmp_path / "env-store").resolve()
