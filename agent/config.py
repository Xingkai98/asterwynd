from __future__ import annotations

import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

import yaml

from agent.code_intelligence.config import (
    DEFAULT_LSP_INITIALIZE_TIMEOUT_MS,
    DEFAULT_LSP_REQUEST_TIMEOUT_MS,
    CodeIntelligenceConfig,
    LspConfig,
    LspServerConfig,
)
from agent.run_config import AgentMode, parse_agent_mode
from agent.tool_permissions import (
    BUILTIN_PERMISSION_PROFILES,
    PermissionProfile,
    ToolCapability,
    ToolPermission,
    ToolOrigin,
    ToolRiskLevel,
)
from agent.tool_result_display import ToolResultDisplayConfig


CONFIG_FILENAME = "asterwynd.yaml"
# Web hub 新增 workspace 的侧车目录/文件名（与 <workspace>/.asterwynd/sessions 同族）。
SIDECAR_DIRNAME = ".asterwynd"
SIDECAR_WORKSPACES_FILENAME = "workspaces.yaml"
SUPPORTED_SEARCH_PROVIDER_NAMES = frozenset(
    {"duckduckgo-html", "searxng", "brave", "tavily"}
)

logger = logging.getLogger("asterwynd.config")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AgentConfig:
    default_mode: AgentMode = AgentMode.BUILD


@dataclass(frozen=True)
class ReasoningConfig:
    """思维链（reasoning/thinking）相关配置（issue #256）。

    ``context_management``：开启后发 ``context-management-2025-06-27`` beta 头，
    在 keep-all 模型上按需回收历史 thinking 占用的上下文窗口（保留则缓存命中、
    清掉则该点缓存失效）。默认关（保持既有请求头不变）。

    ``thinking_binding_controls``：开启后发 ``thinking-binding-controls-2026-08-01``
    beta 头并启用 ``drop_block`` 退路，避免历史被改写（如 compaction）后签名
    前缀失配导致硬 400。默认关。
    """
    context_management: bool = False
    thinking_binding_controls: bool = False


@dataclass(frozen=True)
class ModeConfig:
    deny_tools: tuple[str, ...] = ()
    permission_profile: str | None = None


@dataclass(frozen=True)
class PermissionsConfig:
    profiles: dict[str, PermissionProfile] = field(default_factory=dict)


@dataclass(frozen=True)
class SearchProviderConfig:
    name: str
    enabled: bool = True


@dataclass(frozen=True)
class WebSearchConfig:
    providers: tuple[SearchProviderConfig, ...] = ()


@dataclass(frozen=True)
class BrowserConfig:
    """浏览器工具配置。

    默认 enabled=False，所有浏览器工具不注册。
    启用后可通过 url_allowlist 控制可访问的域名。
    """

    enabled: bool = False
    url_allowlist: tuple[str, ...] = ()
    idle_timeout: int = 300
    navigation_timeout: int = 30
    read_timeout: int = 15
    screenshot_timeout: int = 10


@dataclass(frozen=True)
class ToolSelectionConfig:
    """Tool governance selection knobs (design Q2/Q4/Q5).

    Thresholds are calibrated to the embedding backend; n-gram defaults are
    measured (semantic-equivalent ≈0.86, completely different ≈0.11).
    """
    enabled: bool = False
    top_k: int = 5
    latency_budget_ms: float = 50.0
    dedup_threshold: float = 0.7


@dataclass(frozen=True)
class QualityConfig:
    """Per-tool quality scoring knobs (design Decision 3, batch 2).

    Scores are a weighted blend of success rate, average duration factor and
    user approval rate; tools below ``degrade_threshold`` soft-degrade out of
    the variable-layer selection candidates. ``store_path`` enables lightweight
    JSON persistence across runs; ``None`` keeps the store in-memory only.
    """
    enabled: bool = False
    window_size: int = 50
    success_weight: float = 0.5
    duration_weight: float = 0.3
    approval_weight: float = 0.2
    duration_ceiling_ms: float = 30_000.0
    degrade_threshold: float = 0.4
    min_samples: int = 5
    store_path: str | None = None


@dataclass(frozen=True)
class ReadOutputConfig:
    """Read 工具默认输出上界（change: read-output-bound，Q4）。

    无显式正 ``limit`` 时，Read 返回至多 ``max_lines`` 行或 ``max_bytes`` 字节
    （先到者截）。默认值须与 ``agent.tools.builtin.read`` 的模块常量一致
    （由测试 ``test_read_output_bound`` 绑定）。
    """
    max_lines: int = 2000
    max_bytes: int = 128 * 1024


@dataclass(frozen=True)
class ToolsConfig:
    ignore_patterns: tuple[str, ...] = ()
    command_denylist: tuple[str, ...] = ()
    #: Explicit write-only exemptions ("deny by default + exact allow
    #: override"). Empty by default, so the path deny judgement is unchanged
    #: unless a project opts in. Entries are workspace-relative literals; the
    #: parser rejects globs / absolute paths / `..` / directory forms.
    allowed_write_paths: tuple[str, ...] = ()
    code_intelligence: CodeIntelligenceConfig = field(default_factory=CodeIntelligenceConfig)
    web_search: WebSearchConfig = field(default_factory=WebSearchConfig)
    display: ToolResultDisplayConfig = field(default_factory=ToolResultDisplayConfig)
    browser: BrowserConfig | None = None
    selection: ToolSelectionConfig = field(default_factory=ToolSelectionConfig)
    quality: QualityConfig = field(default_factory=QualityConfig)
    read: ReadOutputConfig = field(default_factory=ReadOutputConfig)


@dataclass(frozen=True)
class McpHeaderValueConfig:
    value: str | None = None
    env: str | None = None


@dataclass(frozen=True)
class McpActionPermissionConfig:
    capabilities: tuple[ToolCapability, ...]
    risk_level: ToolRiskLevel

    def to_permission(self) -> ToolPermission:
        return ToolPermission(
            capabilities=frozenset(self.capabilities),
            risk_level=self.risk_level,
            origin=ToolOrigin.MCP,
        )


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    type: Literal["stdio", "streamable_http"]
    enabled: bool = True
    required: bool = False
    command: str | None = None
    args: tuple[str, ...] = ()
    cwd: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, McpHeaderValueConfig] = field(default_factory=dict)
    startup_timeout_seconds: int = 10
    tool_timeout_seconds: int = 30
    default_permission: McpActionPermissionConfig | None = None
    tools: dict[str, McpActionPermissionConfig] = field(default_factory=dict)
    prompts: dict[str, McpActionPermissionConfig] = field(default_factory=dict)
    resources: dict[str, McpActionPermissionConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class McpHealthConfig:
    """MCP runtime health monitoring (design Decision 5, batch 2).

    ``enabled`` turns on the background liveness-ping task started by
    ``build_mcp_manager``; failure-rate windows are always tracked from real
    ``call_tool`` outcomes. A server is ``degraded`` when its health ping fails
    or its recent failure rate crosses ``degrade_failure_threshold``; it
    auto-recovers once the window slides below the threshold.
    """
    enabled: bool = False
    health_check_interval_s: float = 30.0
    ping_timeout_s: float = 5.0
    failure_window_size: int = 20
    degrade_failure_threshold: float = 0.5
    degrade_min_calls: int = 5


@dataclass(frozen=True)
class McpConfig:
    default_timeout_seconds: int = 30
    servers: dict[str, McpServerConfig] = field(default_factory=dict)
    health: McpHealthConfig = field(default_factory=McpHealthConfig)


@dataclass(frozen=True)
class BenchmarkConfig:
    parallel: int = 1
    timeout_seconds: int = 600
    # Whether ``parallel`` came from an explicit config/env/CLI source rather
    # than the default. Lets the CLI distinguish "user configured 1" from
    # "unset" so the dynamic resource guardrail only applies when unset.
    parallel_explicit: bool = False


@dataclass(frozen=True)
class MemoryConfig:
    """Long-term memory knobs (#75).

    ``archive_after_days`` triggers auto-archival of memories not retrieved
    within the window; ``recency_halflife_days`` is the half-life of the
    importance × recency decay score; ``decay_threshold`` is the score floor
    (None disables the gate, pure time-based archival); ``decay_interval_seconds``
    throttles how often read paths scan for archival; ``dedup_recall_threshold``
    is the minimum similarity for write-dedup candidates to reach the LLM judge.
    """
    archive_after_days: int = 30
    recency_halflife_days: int = 30
    importance_default: int = 3
    recall_top_k: int = 5
    summary_tokens: int = 50
    dedup_recall_threshold: float = 0.5
    decay_threshold: float | None = 1.5
    decay_interval_seconds: int = 3600
    git_backend_enabled: bool = True
    # 记忆 review（change ``web-agent-group-chat`` Decision 17）：总开关缺省开；
    # ``review_group_lag`` 是「静默成员落后补齐」的阈值，**以 review 游标**为基准
    # （单位 = 房间日志条目数，与参照 ``REVIEW_GROUP_LAG`` 同值 30）；
    # ``review_read_limit`` 是单次 review 读入的新增内容上限（超出留待下一次）；
    # ``review_model`` 可指定 review 用的小模型（None → 用该人设会话的模型）。
    review_enabled: bool = True
    review_group_lag: int = 30
    review_read_limit: int = 24
    review_model: str | None = None


@dataclass(frozen=True)
class TeamConfig:
    """长期 agent 人设与群聊编排的运行参数（change ``web-agent-group-chat``）。

    ``max_sessions`` 是**内部会话**（人设单聊 + (人设, 群) 群内会话）的并发上限，
    缺省 50（用户 Q4 拍板）；达到上限时新建**排队**等待执行槽释放，SHALL NOT
    拒绝创建。每个内部会话的构造成本含 MCP 子进程 + 独立 subagent 并发额度 + 完整
    工具注册表，故必须懒构造 + 有上限（grill Q4 的代码级依据）。

    ``turn_timeout_seconds`` 是群聊单轮成员 run 的超时（与参照
    ``ROOM_REPLY_TIMEOUT_MS = 240_000`` 同量级）；轮次上限的额度参数与参照
    ``groups.js:24-27`` 同值。
    """
    max_sessions: int = 50
    turn_timeout_seconds: float = 240.0
    extra_turns: int = 4
    admin_extra_turns: int = 4
    turns_each: int = 2
    admin_turns_each: int = 4


@dataclass(frozen=True)
class SandboxConfig:
    """Sandbox execution backend configuration.

    ``backend`` selects the ExecutionBackend: ``process`` (subprocess, default)
    or ``docker`` (container isolation). ``image`` is the Docker image for the
    docker backend. ``memory_mb``/``cpus`` are optional resource limits (require
    cgroup v2 domain controllers; omitted by default because some hosts do not
    configure them).
    """
    backend: str = "process"
    image: str = "alpine:latest"
    memory_mb: int | None = None
    cpus: float | None = None
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class SkillsConfig:
    roots: tuple[Path, ...] = ()


@dataclass(frozen=True)
class AggregationThresholdsConfig:
    """自动兜底阈值（change ``workflow-result-aggregation``，D6/Q4）。

    ``max_fan_in`` 是单个 aggregate 能直接消费的上游上限；超过（``>``，恰好等于
    不触发）时调度器自动插入分层 aggregate。
    """
    max_fan_in: int = 10


@dataclass(frozen=True)
class AggregationTokenBudgetsConfig:
    """四档分层 token 预算（D2/G4 决议，Q4/Q7）。

    语义（Q7 明确）：这是「每 run / 每层」的 **token 总量**口径（不是输出预算、也
    不是字符数）。档位按「距 leaf 层数」判：leaf 300 / 第 1 层 shard 800 / 再上
    domain 1500 / 根 root 3000。校验**非递减（允许相等）**，拒绝严格递减（Q8）。
    """
    leaf: int = 300
    shard: int = 800
    domain: int = 1500
    root: int = 3000


@dataclass(frozen=True)
class AggregationConfig:
    """分层汇聚配置（D6/Q8）：阈值 + 四档 token 预算，嵌套挂在 ``workflow`` 下。"""
    thresholds: AggregationThresholdsConfig = field(
        default_factory=AggregationThresholdsConfig
    )
    token_budgets: AggregationTokenBudgetsConfig = field(
        default_factory=AggregationTokenBudgetsConfig
    )


@dataclass(frozen=True)
class WorkflowBudgetConfig:
    """workflow run 的四维度总预算（change ``workflow-budget-attribution``，D1/D6；
    默认值语义见 change ``workflow-budget-unbounded-default``，D1）。

    四维度：tokens / cost_usd / runs / wall_time_s。**四个字段均 ``0 = 不限``**
    （Q11）——注意这与 C2 的结构闸不同：``max_total_runs=0`` 只解除本层运行期
    预算，``WorkflowLimitsConfig.max_runs`` 仍是声明期结构闸（Q14）。

    **默认值全为 0（不限）**（issue #196，参照 #192 的「默认无上限、显式才设限」
    口径）：未显式配置时不给任何上限，只有用户显式写下数值才设闸。旧的
    200000 / 5.0 / 300 / 1800 默认对 token 消耗大的任务偏紧（12 文件 foreach
    体检实测约 18 万 token 即被 ``budget_exceeded`` 腰斩）。

    四个字段的解析走 workflow-budget 专用的非负解析函数：显式 ``null`` 被拒
    （缺值不得意外关闭安全闸——段落级 null 同样拒绝，见 D7）。
    """
    max_total_tokens: int = 0
    max_total_cost_usd: float = 0.0
    max_total_runs: int = 0
    max_wall_time_s: float = 0.0


@dataclass(frozen=True)
class CostBudgetConfig:
    """全局 USD 日预算（change ``supervisor-s1-cost-gates``）。

    - ``daily_usd``：跨 run / workflow 的全局日上限（按 ledger entry ``ts`` 的 UTC
      日期归集）；默认 ``0 = 不限``（issue #196 口径，显式配置才设闸；置 0 也即
      回退开关，恢复既有行为）。
    - ``reserve_usd_per_call``：每次 LLM 调用在按 prompt 估算的成本之外额外预扣的
      USD 金额；默认 ``0``（只按 prompt 估算预扣并检查剩余额度）。

    两项都走既有的非负解析：显式 ``null`` / 负数 / bool / 非数字被拒绝。
    """
    daily_usd: float = 0.0
    reserve_usd_per_call: float = 0.0


@dataclass(frozen=True)
class SupervisorConfig:
    """Supervisor / Bot / Thread / Router / Worker configuration (S2, #339/#353).

    ``enabled`` defaults to ``False`` (rollback switch): when off, the lazy
    supervisor modules are not constructed and all existing paths behave as
    before. ``router_model`` binds the Slow-Path Router to a lightweight model
    (empty = reuse the base model); ``router_max_iterations`` bounds one-shot
    Router loop turns; ``summary_chars`` caps the <=100-char Worker result
    summary written back to Thread (it does NOT change the fixed
    ``THREAD_LOG_TEXT_LIMIT=240`` bound for Thread log user/system excerpts);
    ``max_inbox_items`` bounds a busy Worker's inbox (default 20, aligned with
    ``subagents.max_queued_runs``).
    """
    enabled: bool = False
    router_model: str = ""
    router_max_iterations: int = 8
    summary_chars: int = 100
    max_inbox_items: int = 20


@dataclass(frozen=True)
class TriggerRuleConfig:
    """One Fast Path mapping for read-only trigger events (S3, #339/#354)."""
    id: str = ""
    source: str = ""
    source_id: str = ""
    event_type: str = ""
    path_prefix: str = ""
    bot_id: str = ""
    thread_id: str = ""


@dataclass(frozen=True)
class TriggerSourceConfig:
    """One read-only trigger source declaration (cron/fs; reserved kinds exist)."""
    id: str
    type: str
    enabled: bool = True
    bot_id: str = ""
    thread_id: str = ""
    prompt: str = ""
    schedule: str = ""
    every_seconds: int = 0
    paths: tuple[str, ...] = ()
    ignore_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class TriggersConfig:
    """Read-only Trigger configuration (S3, #339/#354).

    ``enabled`` defaults to ``False`` (rollback switch): when off no trigger
    source is constructed, polled or dispatched. Sources are strictly
    read-only; benchmark/ci/im are reserved interfaces and cannot be enabled.
    """
    enabled: bool = False
    default_bot_id: str = ""
    max_pending_events: int = 100
    sources: tuple[TriggerSourceConfig, ...] = ()
    rules: tuple[TriggerRuleConfig, ...] = ()


@dataclass(frozen=True)
class WorkflowLimitsConfig:
    """Workflow DSL 的三闸默认值（change ``workflow-dsl-scheduler``，D6/Q5）。

    三者量纲不同、必须一起校准：``recursion_limit`` 数**图级 superstep**，
    ``max_nodes`` 数节点（含 foreach 展开），``max_runs`` 数实际 run 总数。
    spec 可以逐项覆盖，缺省时用这里的值（``parse_workflow_spec`` 的默认参数）。

    ``aggregation`` 是分层汇聚配置（change ``workflow-result-aggregation``，D6/Q8）；
    ``budget`` 是运行期四维度总预算（change ``workflow-budget-attribution``，D6）。

    ``recursion_limit`` 默认值由 change ``workflow-recursion-limit-default`` 从 25 调
    到 100：它是图级 superstep 的结构后盾（不是成本软闸），#196 把四维预算默认改为
    不限后它与 ``max_runs`` 成为仅剩的结构闸，25 只够 peer-review 拓扑约 9 轮。
    """
    recursion_limit: int = 100
    max_nodes: int = 200
    max_runs: int = 300
    aggregation: AggregationConfig = field(default_factory=AggregationConfig)
    budget: WorkflowBudgetConfig = field(default_factory=WorkflowBudgetConfig)


@dataclass(frozen=True)
class SubagentsConfig:
    """Subagent collaboration guardrails and budget defaults (issue 79).

    Concurrency is decoupled from declaration (change
    ``subagent-concurrency-queue``, decision D2): ``max_active`` bounds the
    instantaneous number of *executing* runs, ``max_queued_runs`` bounds the
    pending queue (overflow returns a ``queue_full`` signal) and ``max_spawns``
    is the cumulative per-orchestration spawn budget — ``create_subagent`` and
    every run launch each count once, so empty session creation cannot bypass
    counting (reference: Codex max_threads queueing; Claude Code #68110 /
    #69206 unbounded burn). ``max_depth`` bounds nesting depth.

    ``max_concurrent_runs`` is a legacy alias kept readable for older config
    files; it reports the effective ``max_active``.

    ``default_max_tokens`` / ``default_max_time_s`` are per-run budget defaults
    applied when a run does not override them; the manager hard-kills a run that
    exceeds either limit.
    """
    max_active: int = 5
    max_queued_runs: int = 20
    max_spawns: int = 200
    max_depth: int = 3
    default_max_tokens: int | None = None
    default_max_time_s: float | None = None
    workflow: WorkflowLimitsConfig = field(default_factory=WorkflowLimitsConfig)

    @property
    def max_concurrent_runs(self) -> int:
        """Legacy alias for ``max_active`` (pre-queue config key)."""
        return self.max_active


#: pending 交互超时缺省（change web-reconnect-pending-interaction Q1/D6）。
#: 单一来源：``WebConfig`` 字段缺省与 ``web/session.py`` 的 handler 缺省都引用这里，
#: 避免两处 600/300 各自漂移。
DEFAULT_QUESTION_TIMEOUT_SECONDS = 300
DEFAULT_APPROVAL_TIMEOUT_SECONDS = 600

#: 会话级 follow-up 消息队列缺省容量（change supervisor-s0-seams）。
#: 与 ``SubagentsConfig.max_queued_runs=20`` 的仓内先例对齐；队列总长度硬上界为
#: ``max_size + 1``（多出的 1 个槽位用于锁空闲 run_session 的本次调用消息）。
DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE = 20


@dataclass(frozen=True)
class WebConfig:
    """Web 多 session 入口的 workspace allowlist（issue #117）与 pending 交互超时。

    ``workspaces`` 是允许 Web 会话操作的工作区路径（绝对路径，``~`` 可展开）。
    allowlist 为空时有效集合退化为 {主 workspace}（CLI ``--workspace`` 或 cwd），
    不改变现有默认行为。有效集合在 ``create_app`` 启动时解析一次，并叠加
    hub 页面新增路径写入的侧车文件（见 ``workspaces_sidecar_path``）。

    ``question_timeout_seconds`` / ``approval_timeout_seconds`` 是 pending 交互的
    **总等待时长**（change web-reconnect-pending-interaction, Q1）：从 pending 建立
    时开始计时，WebSocket 断开与保持都不影响计时。审批此前无超时，本 change 起
    缺省 600 秒并按 fail-closed 收尾。
    """
    workspaces: tuple[Path, ...] = ()
    question_timeout_seconds: int = DEFAULT_QUESTION_TIMEOUT_SECONDS
    approval_timeout_seconds: int = DEFAULT_APPROVAL_TIMEOUT_SECONDS
    #: 运行中到达的后续用户消息是否进入 session 级 FIFO 队列（默认开启）。
    #: 关闭后恢复旧行为：并发 run 回 ``run_in_progress``，同连接 chat 帧被忽略。
    followup_queue_enabled: bool = True
    #: 等待中的 follow-up 队列上限（普通 follow-up 最多 max_size 条；
    #: 锁空闲 run_session 的本次调用消息可占用硬上界 max_size + 1 的第 +1 槽位）。
    followup_queue_max_size: int = DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE


def workspaces_sidecar_path(base_dir: str | Path) -> Path:
    """Hub 新增 workspace 的侧车文件路径（``<base_dir>/.asterwynd/workspaces.yaml``）。

    ``base_dir`` 取配置文件所在目录（``AsterwyndConfig.path.parent``）；无配置文件
    时取启动目录。侧车是机器独占写入的运行期产物（与 ``.asterwynd/sessions`` 同族），
    页面新增只改它、不改用户手写的 ``asterwynd.yaml``。
    """
    return Path(base_dir) / SIDECAR_DIRNAME / SIDECAR_WORKSPACES_FILENAME


def load_sidecar_workspaces(path: str | Path) -> list[Path]:
    """读取侧车 workspace 列表（去重、保序）。

    文件缺失 → 空列表；文件损坏 / 结构非法 / 单条非法 → 跳过该部分并打 warning。
    侧车由程序写入，损坏通常来自人工编辑或写盘中断，按尽力恢复处理，不让整个
    Web 入口起不来。
    """
    target = Path(path)
    if not target.is_file():
        return []
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError) as exc:
        logger.warning("workspace 侧车文件不可解析，已忽略: %s (%s)", target, exc)
        return []
    if raw is None:
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("workspaces"), list):
        logger.warning("workspace 侧车文件结构非法，已忽略: %s", target)
        return []
    items: list[Path] = []
    for item in raw["workspaces"]:
        if not isinstance(item, str) or not item.strip():
            logger.warning("workspace 侧车条目非法，已跳过: %r (%s)", item, target)
            continue
        candidate = Path(item).expanduser()
        if not candidate.is_absolute():
            logger.warning("workspace 侧车条目必须是绝对路径，已跳过: %s", item)
            continue
        resolved = candidate.resolve()
        if resolved not in items:
            items.append(resolved)
    return items


def append_sidecar_workspace(path: str | Path, workspace: Path) -> bool:
    """把 workspace 追加进侧车列表并落盘；已存在 → 返回 False（幂等）。

    只负责写，不校验路径存在性/类型（调用方 ``SessionManager.register_workspace``
    已完成校验）。侧车文件由本程序独占，整文件重写即可，不需要保留注释；写入走
    同目录临时文件 + ``os.replace``，避免中断留下截断文件。
    """
    target = Path(path)
    resolved = Path(workspace).expanduser().resolve()
    items = load_sidecar_workspaces(target)
    if resolved in items:
        return False
    items.append(resolved)
    text = yaml.safe_dump(
        {"workspaces": [str(item) for item in items]},
        allow_unicode=True,
        sort_keys=False,
    )
    _atomic_write_text(target, text)
    return True


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class DeliberationToolsConfig:
    """Agent-tool entry switch for deliberation (default off)."""
    enabled: bool = False
    require_owner_enable: bool = True
    owner_enable_env: str = "ASTERWYND_DELIBERATION_OWNER_ENABLED"


@dataclass(frozen=True)
class DeliberationWebConfig:
    """Web entry switch and safety bounds for deliberation (default off)."""
    enabled: bool = False
    host: str = "127.0.0.1"
    auth_required_on_non_loopback: bool = True
    per_workspace_concurrency: int = 1
    rate_limit_per_min: int = 6
    auth_token_env: str = "ASTERWYND_DELIBERATION_TOKEN"


@dataclass(frozen=True)
class DeliberationModelConfig:
    """One deployment allow-list model key for deliberation."""
    key: str
    provider: str
    model: str
    family: str = "unknown"
    context_window: int = 128000
    price_source: str = "table_v1"


@dataclass(frozen=True)
class DeliberationLimitsConfig:
    """Deployment-side independent upper bounds for deliberation."""
    max_participants: int = 8
    max_total_cost_usd: float | None = None
    max_total_runs: int = 8
    max_wall_time_s: float = 7200.0
    max_concurrent_deliberations: int = 2
    max_total_tokens: int | None = None


@dataclass(frozen=True)
class DeliberationConfig:
    """Deployment/session-fixed deliberation scope configuration."""
    tools: DeliberationToolsConfig = field(default_factory=DeliberationToolsConfig)
    web: DeliberationWebConfig = field(default_factory=DeliberationWebConfig)
    input_roots: tuple[Path, ...] = ()
    state_root: Path | None = None
    profile_dir: Path | None = None
    models: tuple[DeliberationModelConfig, ...] = ()
    limits: DeliberationLimitsConfig = field(default_factory=DeliberationLimitsConfig)


@dataclass(frozen=True)
class AsterwyndConfig:
    path: Path | None = None
    agent: AgentConfig = field(default_factory=AgentConfig)
    reasoning: ReasoningConfig = field(default_factory=ReasoningConfig)
    modes: dict[AgentMode, ModeConfig] = field(default_factory=dict)
    permissions: PermissionsConfig = field(default_factory=PermissionsConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    benchmark: BenchmarkConfig = field(default_factory=BenchmarkConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    subagents: SubagentsConfig = field(default_factory=SubagentsConfig)
    web: WebConfig = field(default_factory=WebConfig)
    team: TeamConfig = field(default_factory=TeamConfig)
    cost_budget: CostBudgetConfig = field(default_factory=CostBudgetConfig)
    supervisor: SupervisorConfig = field(default_factory=SupervisorConfig)
    triggers: TriggersConfig = field(default_factory=TriggersConfig)
    deliberation: DeliberationConfig = field(default_factory=DeliberationConfig)

    def __post_init__(self) -> None:
        if not self.modes:
            object.__setattr__(self, "modes", _default_modes())
        if not self.skills.roots:
            base = self.path.parent if self.path else Path.cwd()
            object.__setattr__(self, "skills", SkillsConfig(roots=(base / "skills",)))
        self.permission_profiles_by_mode()

    def mode_config(self, mode: AgentMode) -> ModeConfig:
        return self.modes.get(mode, ModeConfig())

    def deny_tools_by_mode(self) -> dict[AgentMode, tuple[str, ...]]:
        return {
            mode: mode_config.deny_tools
            for mode, mode_config in self.modes.items()
            if mode_config.deny_tools
        }

    def permission_profiles_by_mode(self) -> dict[AgentMode, PermissionProfile]:
        profiles = {**BUILTIN_PERMISSION_PROFILES, **self.permissions.profiles}
        resolved: dict[AgentMode, PermissionProfile] = {}
        defaults = {
            AgentMode.BUILD: "build_default",
            AgentMode.READ_ONLY: "read_only_default",
            AgentMode.PLAN: "plan_default",
            AgentMode.BYPASS: "bypass_default",
        }
        for mode in AgentMode:
            profile_name = self.mode_config(mode).permission_profile or defaults[mode]
            try:
                resolved[mode] = profiles[profile_name]
            except KeyError as exc:
                raise ConfigError(
                    f"Unknown permission_profile {profile_name!r} for mode {mode.value}"
                ) from exc
        return resolved


@dataclass(frozen=True)
class ConfigOverrides:
    default_mode: str | AgentMode | None = None
    benchmark_parallel: int | None = None
    benchmark_timeout_seconds: int | None = None


def load_config(
    config_path: str | Path | None = None,
    *,
    start_dir: str | Path | None = None,
    cli_overrides: ConfigOverrides | None = None,
) -> AsterwyndConfig:
    path = _resolve_config_path(config_path, start_dir)
    config = _load_yaml_config(path, start_dir=start_dir)
    config = _apply_environment(config)
    if cli_overrides:
        config = _apply_cli_overrides(config, cli_overrides)
    return config


def _resolve_config_path(
    config_path: str | Path | None,
    start_dir: str | Path | None,
) -> Path | None:
    if config_path is not None:
        path = Path(config_path).expanduser().resolve()
        if not path.exists():
            raise ConfigError(f"Config file not found: {path}")
        if not path.is_file():
            raise ConfigError(f"Config path is not a file: {path}")
        return path
    return find_config_path(start_dir=start_dir)


def find_config_path(start_dir: str | Path | None = None) -> Path | None:
    current = Path(start_dir or Path.cwd()).resolve()
    if current.is_file():
        current = current.parent
    boundary = _find_git_root(current) or current

    while True:
        candidate = current / CONFIG_FILENAME
        if candidate.is_file():
            return candidate
        if current == boundary or current.parent == current:
            return None
        current = current.parent


def _find_git_root(start: Path) -> Path | None:
    current = start
    while True:
        if (current / ".git").exists():
            return current
        if current.parent == current:
            return None
        current = current.parent


def _load_yaml_config(
    path: Path | None,
    *,
    start_dir: str | Path | None = None,
) -> AsterwyndConfig:
    if path is None:
        base = Path(start_dir or Path.cwd()).resolve()
        if base.is_file():
            base = base.parent
        return AsterwyndConfig(skills=SkillsConfig(roots=(base / "skills",)))

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc

    if raw is None:
        return AsterwyndConfig(path=path)
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top-level YAML value must be a mapping")

    return AsterwyndConfig(
        path=path,
        agent=_parse_agent_config(raw.get("agent", {}), path),
        reasoning=_parse_reasoning_config(raw.get("reasoning", {}), path),
        modes=_parse_modes_config(raw.get("modes", {}), path),
        permissions=_parse_permissions_config(raw.get("permissions", {}), path),
        tools=_parse_tools_config(raw.get("tools", {}), path),
        mcp=_parse_mcp_config(raw.get("mcp", {}), path),
        skills=_parse_skills_config(raw.get("skills", {}), path),
        benchmark=_parse_benchmark_config(raw.get("benchmark", {}), path),
        memory=_parse_memory_config(raw.get("memory", {}), path),
        sandbox=_parse_sandbox_config(raw.get("sandbox", {}), path),
        subagents=_parse_subagents_config(
            _require_section(raw, "subagents", path, "subagents"), path
        ),
        web=_parse_web_config(raw.get("web", {}), path),
        team=_parse_team_config(raw.get("team", {}), path),
        cost_budget=_parse_cost_budget_config(
            _require_section(raw, "cost_budget", path, "cost_budget"), path
        ),
        supervisor=_parse_supervisor_config(
            _require_section(raw, "supervisor", path, "supervisor"), path
        ),
        triggers=_parse_triggers_config(
            _require_section(raw, "triggers", path, "triggers"), path
        ),
        deliberation=_parse_deliberation_config(
            _require_section(raw, "deliberation", path, "deliberation"), path
        ),
    )


def _apply_environment(config: AsterwyndConfig) -> AsterwyndConfig:
    agent = config.agent
    if mode := os.environ.get("ASTERWYND_MODE"):
        try:
            agent = replace(agent, default_mode=parse_agent_mode(mode))
        except ValueError as exc:
            raise ConfigError(f"ASTERWYND_MODE: {exc}") from exc

    benchmark = config.benchmark
    if parallel := os.environ.get("ASTERWYND_BENCHMARK_PARALLEL"):
        benchmark = replace(
            benchmark,
            parallel=_parse_positive_int(parallel, "ASTERWYND_BENCHMARK_PARALLEL"),
            parallel_explicit=True,
        )
    if timeout := os.environ.get("ASTERWYND_BENCHMARK_TIMEOUT"):
        benchmark = replace(
            benchmark,
            timeout_seconds=_parse_positive_int(timeout, "ASTERWYND_BENCHMARK_TIMEOUT"),
        )

    return replace(config, agent=agent, benchmark=benchmark)


def _apply_cli_overrides(config: AsterwyndConfig, overrides: ConfigOverrides) -> AsterwyndConfig:
    agent = config.agent
    if overrides.default_mode is not None:
        mode = overrides.default_mode
        if not isinstance(mode, AgentMode):
            try:
                mode = parse_agent_mode(mode)
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
        agent = replace(agent, default_mode=mode)

    benchmark = config.benchmark
    if overrides.benchmark_parallel is not None:
        benchmark = replace(
            benchmark,
            parallel=_validate_positive_int(
                overrides.benchmark_parallel,
                "benchmark_parallel",
            ),
            parallel_explicit=True,
        )
    if overrides.benchmark_timeout_seconds is not None:
        benchmark = replace(
            benchmark,
            timeout_seconds=_validate_positive_int(
                overrides.benchmark_timeout_seconds,
                "benchmark_timeout_seconds",
            ),
        )

    return replace(config, agent=agent, benchmark=benchmark)


_BOOL_TRUE = {"true", "yes", "on", "1"}
_BOOL_FALSE = {"false", "no", "off", "0"}


def _parse_optional_bool(value: Any, field: str, path: Path) -> bool:
    """把 YAML 值解析为 bool；显式拒绝字符串数字以外的非法值。

    注意：Python 的 ``bool`` 是 ``int`` 的子类，且 YAML ``true`` 会解析成
    ``bool``。这里只接受真正的 bool 或常见真假字符串，避免静默误判。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _BOOL_TRUE:
            return True
        if lowered in _BOOL_FALSE:
            return False
    raise ConfigError(
        f"{path}: reasoning.{field} must be a boolean, got {value!r}"
    )


def _parse_reasoning_config(raw: Any, path: Path) -> ReasoningConfig:
    if raw is None:
        return ReasoningConfig()
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: `reasoning` must be a mapping")
    return ReasoningConfig(
        context_management=_parse_optional_bool(
            raw.get("context_management", False), "context_management", path
        ),
        thinking_binding_controls=_parse_optional_bool(
            raw.get("thinking_binding_controls", False), "thinking_binding_controls", path
        ),
    )


def _parse_agent_config(raw: Any, path: Path) -> AgentConfig:
    mapping = _expect_mapping(raw, path, "agent")
    raw_mode = mapping.get("default_mode", AgentMode.BUILD.value)
    if not isinstance(raw_mode, str):
        raise ConfigError(f"{path}: agent.default_mode must be a string")
    try:
        mode = parse_agent_mode(raw_mode)
    except ValueError as exc:
        raise ConfigError(f"{path}: agent.default_mode: {exc}") from exc
    return AgentConfig(default_mode=mode)


def _parse_modes_config(raw: Any, path: Path) -> dict[AgentMode, ModeConfig]:
    mapping = _expect_mapping(raw, path, "modes")
    modes = _default_modes()
    for raw_mode, raw_config in mapping.items():
        if not isinstance(raw_mode, str):
            raise ConfigError(f"{path}: modes keys must be strings")
        try:
            mode = parse_agent_mode(raw_mode)
        except ValueError as exc:
            raise ConfigError(f"{path}: modes.{raw_mode}: {exc}") from exc
        mode_mapping = _expect_mapping(raw_config, path, f"modes.{raw_mode}")
        modes[mode] = ModeConfig(
            deny_tools=_parse_string_list(
                mode_mapping.get("deny_tools", []),
                path,
                f"modes.{raw_mode}.deny_tools",
            ),
            permission_profile=_parse_optional_string(
                mode_mapping.get("permission_profile"),
                path,
                f"modes.{raw_mode}.permission_profile",
            ),
        )
    return modes


def _parse_permissions_config(raw: Any, path: Path) -> PermissionsConfig:
    mapping = _expect_mapping(raw, path, "permissions")
    profiles_mapping = _expect_mapping(
        mapping.get("profiles", {}),
        path,
        "permissions.profiles",
    )
    profiles: dict[str, PermissionProfile] = {}
    for profile_name, raw_profile in profiles_mapping.items():
        if not isinstance(profile_name, str) or not profile_name.strip():
            raise ConfigError(f"{path}: permissions.profiles keys must be non-empty strings")
        profile_name = profile_name.strip()
        if profile_name in BUILTIN_PERMISSION_PROFILES:
            raise ConfigError(
                f"{path}: permissions.profiles.{profile_name} cannot override a built-in profile"
            )
        profile_mapping = _expect_mapping(
            raw_profile,
            path,
            f"permissions.profiles.{profile_name}",
        )
        try:
            profiles[profile_name] = PermissionProfile(
                name=profile_name,
                allowed_capabilities=frozenset(
                    _parse_capabilities(
                        profile_mapping.get("allowed_capabilities", []),
                        path,
                        f"permissions.profiles.{profile_name}.allowed_capabilities",
                    )
                ),
                auto_approve_max_risk=_parse_risk_level(
                    profile_mapping.get("auto_approve_max_risk"),
                    path,
                    f"permissions.profiles.{profile_name}.auto_approve_max_risk",
                ),
                approval_required_max_risk=_parse_risk_level(
                    profile_mapping.get("approval_required_max_risk"),
                    path,
                    f"permissions.profiles.{profile_name}.approval_required_max_risk",
                ),
                denied_tools=frozenset(
                    _parse_string_list(
                        profile_mapping.get("denied_tools", []),
                        path,
                        f"permissions.profiles.{profile_name}.denied_tools",
                    )
                ),
            )
        except ValueError as exc:
            raise ConfigError(f"{path}: permissions.profiles.{profile_name}: {exc}") from exc
    return PermissionsConfig(profiles=profiles)


def _parse_tools_config(raw: Any, path: Path) -> ToolsConfig:
    mapping = _expect_mapping(raw, path, "tools")
    if "mcp" in mapping:
        raise ConfigError(f"{path}: tools.mcp is unsupported; use top-level mcp.servers")
    return ToolsConfig(
        ignore_patterns=_parse_string_list(
            mapping.get("ignore_patterns", []),
            path,
            "tools.ignore_patterns",
        ),
        command_denylist=_parse_string_list(
            mapping.get("command_denylist", []),
            path,
            "tools.command_denylist",
        ),
        allowed_write_paths=_parse_allowed_write_paths(
            mapping.get("allowed_write_paths", []),
            path,
            "tools.allowed_write_paths",
        ),
        code_intelligence=_parse_code_intelligence_config(
            mapping.get("code_intelligence", {}),
            path,
        ),
        web_search=_parse_web_search_config(mapping.get("web_search", {}), path),
        display=_parse_tool_display_config(mapping.get("display", {}), path),
        browser=_parse_browser_config(mapping.get("browser"), path),
        selection=_parse_selection_config(mapping.get("selection", {}), path),
        quality=_parse_quality_config(mapping.get("quality", {}), path),
        read=_parse_read_output_config(mapping.get("read", {}), path),
    )


def _parse_read_output_config(raw: Any, path: Path) -> ReadOutputConfig:
    """解析 tools.read 配置段（Read 默认输出上界）。"""
    mapping = _expect_mapping(raw, path, "tools.read")
    defaults = ReadOutputConfig()
    return ReadOutputConfig(
        max_lines=_validate_positive_int(
            mapping.get("max_lines", defaults.max_lines),
            "tools.read.max_lines",
            path=path,
        ),
        max_bytes=_validate_positive_int(
            mapping.get("max_bytes", defaults.max_bytes),
            "tools.read.max_bytes",
            path=path,
        ),
    )


def _parse_selection_config(raw: Any, path: Path) -> ToolSelectionConfig:
    """解析 tools.selection 配置段（语义去重 + Top-K 动态选择）。"""
    mapping = _expect_mapping(raw, path, "tools.selection")
    return ToolSelectionConfig(
        enabled=_parse_bool(mapping.get("enabled", False), path, "tools.selection.enabled"),
        top_k=_validate_positive_int(
            mapping.get("top_k", 5),
            "tools.selection.top_k",
            path=path,
        ),
        latency_budget_ms=_parse_positive_float(
            mapping.get("latency_budget_ms", 50.0),
            "tools.selection.latency_budget_ms",
            path=path,
        ),
        dedup_threshold=_parse_positive_float(
            mapping.get("dedup_threshold", 0.7),
            "tools.selection.dedup_threshold",
            path=path,
        ),
    )


def _parse_quality_config(raw: Any, path: Path) -> QualityConfig:
    """解析 tools.quality 配置段（质量评分 + 软降级）。"""
    mapping = _expect_mapping(raw, path, "tools.quality")
    store_path_raw = mapping.get("store_path")
    store_path: str | None = None
    if store_path_raw is not None:
        if not isinstance(store_path_raw, str) or not store_path_raw.strip():
            raise ConfigError(f"{path}: tools.quality.store_path must be a non-empty string")
        store_path = os.path.expandvars(store_path_raw.strip())
    return QualityConfig(
        enabled=_parse_bool(mapping.get("enabled", False), path, "tools.quality.enabled"),
        window_size=_validate_positive_int(
            mapping.get("window_size", 50),
            "tools.quality.window_size",
            path=path,
        ),
        success_weight=_parse_positive_float(
            mapping.get("success_weight", 0.5),
            "tools.quality.success_weight",
            path=path,
        ),
        duration_weight=_parse_positive_float(
            mapping.get("duration_weight", 0.3),
            "tools.quality.duration_weight",
            path=path,
        ),
        approval_weight=_parse_positive_float(
            mapping.get("approval_weight", 0.2),
            "tools.quality.approval_weight",
            path=path,
        ),
        duration_ceiling_ms=_parse_positive_float(
            mapping.get("duration_ceiling_ms", 30_000.0),
            "tools.quality.duration_ceiling_ms",
            path=path,
        ),
        degrade_threshold=_parse_positive_float(
            mapping.get("degrade_threshold", 0.4),
            "tools.quality.degrade_threshold",
            path=path,
        ),
        min_samples=_validate_positive_int(
            mapping.get("min_samples", 5),
            "tools.quality.min_samples",
            path=path,
        ),
        store_path=store_path,
    )


def _parse_browser_config(raw: Any, path: Path) -> BrowserConfig | None:
    """解析 tools.browser 配置节，返回 BrowserConfig 或 None（未配置时）。"""
    if raw is None:
        return None
    mapping = _expect_mapping(raw, path, "tools.browser")
    return BrowserConfig(
        enabled=bool(mapping.get("enabled", False)),
        url_allowlist=_parse_string_list(
            mapping.get("url_allowlist", []),
            path,
            "tools.browser.url_allowlist",
        ),
        idle_timeout=_validate_positive_int(
            mapping.get("idle_timeout", 300),
            "tools.browser.idle_timeout",
            path=path,
        ),
        navigation_timeout=_validate_positive_int(
            mapping.get("navigation_timeout", 30),
            "tools.browser.navigation_timeout",
            path=path,
        ),
        read_timeout=_validate_positive_int(
            mapping.get("read_timeout", 15),
            "tools.browser.read_timeout",
            path=path,
        ),
        screenshot_timeout=_validate_positive_int(
            mapping.get("screenshot_timeout", 10),
            "tools.browser.screenshot_timeout",
            path=path,
        ),
    )


def _parse_mcp_config(raw: Any, path: Path) -> McpConfig:
    mapping = _expect_mapping(raw, path, "mcp")
    default_timeout_seconds = _validate_positive_int(
        mapping.get("default_timeout_seconds", 30),
        "mcp.default_timeout_seconds",
        path=path,
    )
    servers_mapping = _expect_mapping(mapping.get("servers", {}), path, "mcp.servers")
    servers: dict[str, McpServerConfig] = {}
    base_dir = path.parent
    for server_name, raw_server in servers_mapping.items():
        if not isinstance(server_name, str) or not server_name.strip():
            raise ConfigError(f"{path}: mcp.servers keys must be non-empty strings")
        server_name = server_name.strip()
        field_name = f"mcp.servers.{server_name}"
        server_mapping = _expect_mapping(raw_server, path, field_name)
        server_type = server_mapping.get("type")
        if server_type not in {"stdio", "streamable_http"}:
            raise ConfigError(
                f"{path}: {field_name}.type must be 'stdio' or 'streamable_http'"
            )
        enabled = _parse_bool(server_mapping.get("enabled", True), path, f"{field_name}.enabled")
        required = _parse_bool(server_mapping.get("required", False), path, f"{field_name}.required")
        startup_timeout = _validate_positive_int(
            server_mapping.get("startup_timeout_seconds", default_timeout_seconds),
            f"{field_name}.startup_timeout_seconds",
            path=path,
        )
        tool_timeout = _validate_positive_int(
            server_mapping.get("tool_timeout_seconds", default_timeout_seconds),
            f"{field_name}.tool_timeout_seconds",
            path=path,
        )
        common = {
            "name": server_name,
            "type": server_type,
            "enabled": enabled,
            "required": required,
            "startup_timeout_seconds": startup_timeout,
            "tool_timeout_seconds": tool_timeout,
            "default_permission": _parse_optional_mcp_permission(
                server_mapping.get("default_permission"),
                path,
                f"{field_name}.default_permission",
            ),
            "tools": _parse_mcp_permission_map(
                server_mapping.get("tools", {}),
                path,
                f"{field_name}.tools",
            ),
            "prompts": _parse_mcp_permission_map(
                server_mapping.get("prompts", {}),
                path,
                f"{field_name}.prompts",
            ),
            "resources": _parse_mcp_permission_map(
                server_mapping.get("resources", {}),
                path,
                f"{field_name}.resources",
            ),
        }
        if server_type == "stdio":
            command = _parse_optional_string(
                server_mapping.get("command"),
                path,
                f"{field_name}.command",
            )
            if command is None:
                raise ConfigError(f"{path}: {field_name}.command is required for stdio")
            cwd = _parse_optional_path(server_mapping.get("cwd"), path, f"{field_name}.cwd")
            if cwd is not None and not cwd.is_absolute():
                cwd = base_dir / cwd
            servers[server_name] = McpServerConfig(
                **common,
                command=command,
                args=_parse_string_list(
                    server_mapping.get("args", []),
                    path,
                    f"{field_name}.args",
                ),
                cwd=cwd,
                env=_parse_string_mapping(server_mapping.get("env", {}), path, f"{field_name}.env"),
            )
        else:
            url = _parse_optional_string(server_mapping.get("url"), path, f"{field_name}.url")
            if url is None:
                raise ConfigError(f"{path}: {field_name}.url is required for streamable_http")
            servers[server_name] = McpServerConfig(
                **common,
                url=url,
                headers=_parse_mcp_headers(
                    server_mapping.get("headers", {}),
                    path,
                    f"{field_name}.headers",
                ),
            )
    return McpConfig(
        default_timeout_seconds=default_timeout_seconds,
        servers=servers,
        health=_parse_mcp_health_config(mapping.get("health", {}), path),
    )


def _parse_mcp_health_config(raw: Any, path: Path) -> McpHealthConfig:
    """解析 mcp.health 配置段（运行期健康检查）。"""
    mapping = _expect_mapping(raw, path, "mcp.health")
    return McpHealthConfig(
        enabled=_parse_bool(mapping.get("enabled", False), path, "mcp.health.enabled"),
        health_check_interval_s=_parse_positive_float(
            mapping.get("health_check_interval_s", 30.0),
            "mcp.health.health_check_interval_s",
            path=path,
        ),
        ping_timeout_s=_parse_positive_float(
            mapping.get("ping_timeout_s", 5.0),
            "mcp.health.ping_timeout_s",
            path=path,
        ),
        failure_window_size=_validate_positive_int(
            mapping.get("failure_window_size", 20),
            "mcp.health.failure_window_size",
            path=path,
        ),
        degrade_failure_threshold=_parse_positive_float(
            mapping.get("degrade_failure_threshold", 0.5),
            "mcp.health.degrade_failure_threshold",
            path=path,
        ),
        degrade_min_calls=_validate_positive_int(
            mapping.get("degrade_min_calls", 5),
            "mcp.health.degrade_min_calls",
            path=path,
        ),
    )


def _parse_optional_path(raw: Any, path: Path, field_name: str) -> Path | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{path}: {field_name} must be a non-empty string")
    return Path(os.path.expandvars(raw.strip())).expanduser()


def _parse_string_mapping(raw: Any, path: Path, field_name: str) -> dict[str, str]:
    mapping = _expect_mapping(raw, path, field_name)
    parsed: dict[str, str] = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError(f"{path}: {field_name} keys must be non-empty strings")
        if not isinstance(value, str):
            raise ConfigError(f"{path}: {field_name}.{key} must be a string")
        parsed[key.strip()] = os.path.expandvars(value)
    return parsed


def _parse_mcp_headers(raw: Any, path: Path, field_name: str) -> dict[str, McpHeaderValueConfig]:
    mapping = _expect_mapping(raw, path, field_name)
    parsed: dict[str, McpHeaderValueConfig] = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError(f"{path}: {field_name} keys must be non-empty strings")
        header_name = key.strip()
        if isinstance(value, str):
            parsed[header_name] = McpHeaderValueConfig(value=os.path.expandvars(value))
            continue
        value_mapping = _expect_mapping(value, path, f"{field_name}.{header_name}")
        direct_value = value_mapping.get("value")
        env_value = value_mapping.get("env")
        if direct_value is not None and env_value is not None:
            raise ConfigError(
                f"{path}: {field_name}.{header_name} must use either value or env"
            )
        if direct_value is None and env_value is None:
            raise ConfigError(
                f"{path}: {field_name}.{header_name} must define value or env"
            )
        parsed[header_name] = McpHeaderValueConfig(
            value=_parse_optional_string(direct_value, path, f"{field_name}.{header_name}.value"),
            env=_parse_optional_string(env_value, path, f"{field_name}.{header_name}.env"),
        )
    return parsed


def _parse_optional_mcp_permission(
    raw: Any, path: Path, field_name: str
) -> McpActionPermissionConfig | None:
    if raw is None:
        return None
    return _parse_mcp_permission(raw, path, field_name)


def _parse_mcp_permission_map(
    raw: Any, path: Path, field_name: str
) -> dict[str, McpActionPermissionConfig]:
    mapping = _expect_mapping(raw, path, field_name)
    parsed: dict[str, McpActionPermissionConfig] = {}
    for action_name, raw_permission in mapping.items():
        if not isinstance(action_name, str) or not action_name.strip():
            raise ConfigError(f"{path}: {field_name} keys must be non-empty strings")
        parsed[action_name.strip()] = _parse_mcp_permission(
            raw_permission,
            path,
            f"{field_name}.{action_name}",
        )
    return parsed


def _parse_mcp_permission(
    raw: Any, path: Path, field_name: str
) -> McpActionPermissionConfig:
    mapping = _expect_mapping(raw, path, field_name)
    return McpActionPermissionConfig(
        capabilities=_parse_capabilities(
            mapping.get("capabilities", []),
            path,
            f"{field_name}.capabilities",
        ),
        risk_level=_parse_risk_level(
            mapping.get("risk_level"),
            path,
            f"{field_name}.risk_level",
        ),
    )


def _parse_code_intelligence_config(raw: Any, path: Path) -> CodeIntelligenceConfig:
    mapping = _expect_mapping(raw, path, "tools.code_intelligence")
    defaults = CodeIntelligenceConfig()
    return CodeIntelligenceConfig(
        tree_sitter_max_file_bytes=_validate_positive_int(
            mapping.get(
                "tree_sitter_max_file_bytes",
                defaults.tree_sitter_max_file_bytes,
            ),
            "tools.code_intelligence.tree_sitter_max_file_bytes",
            path=path,
        ),
        lsp=_parse_lsp_config(mapping.get("lsp", {}), path),
    )


def _parse_lsp_config(raw: Any, path: Path) -> LspConfig:
    mapping = _expect_mapping(raw, path, "tools.code_intelligence.lsp")
    defaults = LspConfig()

    servers_raw = mapping.get("servers", [])
    if servers_raw is None:
        servers: tuple[LspServerConfig, ...] = ()
    else:
        if not isinstance(servers_raw, list):
            raise ConfigError(
                f"{path}: tools.code_intelligence.lsp.servers must be a list"
            )
        parsed_servers: list[LspServerConfig] = []
        for index, raw_server in enumerate(servers_raw):
            field_name = f"tools.code_intelligence.lsp.servers[{index}]"
            parsed_servers.append(
                _parse_lsp_server_config(raw_server, path, field_name)
            )
        servers = tuple(parsed_servers)

    return LspConfig(
        servers=servers,
        default_request_timeout_ms=_validate_positive_int(
            mapping.get(
                "default_request_timeout_ms",
                defaults.default_request_timeout_ms,
            ),
            "tools.code_intelligence.lsp.default_request_timeout_ms",
            path=path,
        ),
        max_diagnostics_per_file=_validate_positive_int(
            mapping.get(
                "max_diagnostics_per_file",
                defaults.max_diagnostics_per_file,
            ),
            "tools.code_intelligence.lsp.max_diagnostics_per_file",
            path=path,
        ),
        max_references=_validate_positive_int(
            mapping.get("max_references", defaults.max_references),
            "tools.code_intelligence.lsp.max_references",
            path=path,
        ),
        max_workspace_symbols=_validate_positive_int(
            mapping.get(
                "max_workspace_symbols",
                defaults.max_workspace_symbols,
            ),
            "tools.code_intelligence.lsp.max_workspace_symbols",
            path=path,
        ),
        diagnostic_message_max_chars=_validate_positive_int(
            mapping.get(
                "diagnostic_message_max_chars",
                defaults.diagnostic_message_max_chars,
            ),
            "tools.code_intelligence.lsp.diagnostic_message_max_chars",
            path=path,
        ),
    )


def _parse_lsp_server_config(
    raw: Any, path: Path, field_name: str
) -> LspServerConfig:
    mapping = _expect_mapping(raw, path, field_name)

    language = mapping.get("language")
    if not isinstance(language, str) or not language.strip():
        raise ConfigError(
            f"{path}: {field_name}.language must be a non-empty string"
        )

    command_raw = mapping.get("command")
    if isinstance(command_raw, str):
        command = (command_raw,)
    elif isinstance(command_raw, list):
        command = tuple(
            _validate_string_item(item, path, f"{field_name}.command")
            for item in command_raw
        )
    else:
        raise ConfigError(
            f"{path}: {field_name}.command must be a string or list of strings"
        )
    if not command:
        raise ConfigError(f"{path}: {field_name}.command must not be empty")

    args_raw = mapping.get("args", [])
    if isinstance(args_raw, str):
        args = (args_raw,)
    elif isinstance(args_raw, list):
        args = tuple(
            _validate_string_item(item, path, f"{field_name}.args")
            for item in args_raw
        )
    else:
        raise ConfigError(
            f"{path}: {field_name}.args must be a string or list of strings"
        )

    root_markers_raw = mapping.get("root_markers", ["pyproject.toml"])
    if not isinstance(root_markers_raw, list):
        raise ConfigError(
            f"{path}: {field_name}.root_markers must be a list of strings"
        )
    root_markers = tuple(
        _validate_string_item(item, path, f"{field_name}.root_markers")
        for item in root_markers_raw
    )
    if not root_markers:
        raise ConfigError(
            f"{path}: {field_name}.root_markers must not be empty"
        )

    return LspServerConfig(
        language=language.strip(),
        command=command,
        args=args,
        root_markers=root_markers,
        initialize_timeout_ms=_validate_positive_int(
            mapping.get("initialize_timeout_ms", DEFAULT_LSP_INITIALIZE_TIMEOUT_MS),
            f"{field_name}.initialize_timeout_ms",
            path=path,
        ),
        request_timeout_ms=_validate_positive_int(
            mapping.get("request_timeout_ms", DEFAULT_LSP_REQUEST_TIMEOUT_MS),
            f"{field_name}.request_timeout_ms",
            path=path,
        ),
        enabled=bool(mapping.get("enabled", True)),
    )


def _validate_string_item(item: Any, path: Path, field_name: str) -> str:
    if not isinstance(item, str) or not item:
        raise ConfigError(
            f"{path}: {field_name} must contain only non-empty strings"
        )
    return item


def _parse_optional_string(raw: Any, path: Path, field_name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{path}: {field_name} must be a non-empty string")
    return raw.strip()


def _parse_capabilities(raw: Any, path: Path, field_name: str) -> tuple[ToolCapability, ...]:
    values = _parse_string_list(raw, path, field_name)
    if not values:
        raise ConfigError(f"{path}: {field_name} must not be empty")
    parsed = []
    for value in values:
        try:
            parsed.append(ToolCapability(value))
        except ValueError as exc:
            supported = ", ".join(capability.value for capability in ToolCapability)
            raise ConfigError(
                f"{path}: {field_name} unsupported capability {value!r}; "
                f"expected one of: {supported}"
            ) from exc
    return tuple(parsed)


def _parse_risk_level(raw: Any, path: Path, field_name: str) -> ToolRiskLevel:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{path}: {field_name} must be a non-empty string")
    try:
        return ToolRiskLevel(raw.strip())
    except ValueError as exc:
        supported = ", ".join(level.value for level in ToolRiskLevel)
        raise ConfigError(
            f"{path}: {field_name} unsupported risk level {raw!r}; "
            f"expected one of: {supported}"
        ) from exc


def _parse_web_search_config(raw: Any, path: Path) -> WebSearchConfig:
    mapping = _expect_mapping(raw, path, "tools.web_search")
    providers_raw = mapping.get("providers", [])
    if providers_raw is None:
        return WebSearchConfig()
    if not isinstance(providers_raw, list):
        raise ConfigError(f"{path}: tools.web_search.providers must be a list")

    providers = []
    for index, raw_provider in enumerate(providers_raw):
        field_name = f"tools.web_search.providers[{index}]"
        if isinstance(raw_provider, str):
            name = raw_provider.strip()
            enabled = True
        else:
            provider_mapping = _expect_mapping(raw_provider, path, field_name)
            raw_name = provider_mapping.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ConfigError(f"{path}: {field_name}.name must be a non-empty string")
            name = raw_name.strip()
            raw_enabled = provider_mapping.get("enabled", True)
            if not isinstance(raw_enabled, bool):
                raise ConfigError(f"{path}: {field_name}.enabled must be a boolean")
            enabled = raw_enabled
        if name not in SUPPORTED_SEARCH_PROVIDER_NAMES:
            supported = ", ".join(sorted(SUPPORTED_SEARCH_PROVIDER_NAMES))
            raise ConfigError(
                f"{path}: {field_name}.name unsupported search provider "
                f"{name!r}; expected one of: {supported}"
            )
        providers.append(SearchProviderConfig(name=name, enabled=enabled))
    return WebSearchConfig(providers=tuple(providers))


def _parse_tool_display_config(raw: Any, path: Path) -> ToolResultDisplayConfig:
    mapping = _expect_mapping(raw, path, "tools.display")
    defaults = ToolResultDisplayConfig()
    return ToolResultDisplayConfig(
        max_result_chars=_validate_positive_int(
            mapping.get("max_result_chars", defaults.max_result_chars),
            "tools.display.max_result_chars",
            path=path,
        ),
        max_result_lines=_validate_positive_int(
            mapping.get("max_result_lines", defaults.max_result_lines),
            "tools.display.max_result_lines",
            path=path,
        ),
        preview_chars=_validate_positive_int(
            mapping.get("preview_chars", defaults.preview_chars),
            "tools.display.preview_chars",
            path=path,
        ),
    )


def _parse_skills_config(raw: Any, path: Path) -> SkillsConfig:
    mapping = _expect_mapping(raw, path, "skills")
    base = path.parent
    roots = [base / "skills"]
    for item in _parse_string_list(mapping.get("roots", []), path, "skills.roots"):
        expanded = os.path.expandvars(item)
        candidate = Path(expanded).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        roots.append(candidate.resolve())
    normalized = []
    seen = set()
    for root in roots:
        resolved = root.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        normalized.append(resolved)
    return SkillsConfig(roots=tuple(normalized))


def _parse_web_config(raw: Any, path: Path) -> WebConfig:
    mapping = _expect_mapping(raw, path, "web")
    base = path.parent
    workspaces: list[Path] = []
    for item in _parse_string_list(mapping.get("workspaces", []), path, "web.workspaces"):
        expanded = os.path.expandvars(item)
        candidate = Path(expanded).expanduser()
        if not candidate.is_absolute():
            raise ConfigError(
                f"{path}: web.workspaces 必须是绝对路径: {item}"
            )
        workspaces.append(candidate.resolve())
    normalized = []
    seen = set()
    for ws in workspaces:
        if ws in seen:
            continue
        seen.add(ws)
        normalized.append(ws)
    return WebConfig(
        workspaces=tuple(normalized),
        question_timeout_seconds=_parse_timeout_seconds(
            mapping.get("question_timeout_seconds", DEFAULT_QUESTION_TIMEOUT_SECONDS),
            "web.question_timeout_seconds",
            path=path,
        ),
        approval_timeout_seconds=_parse_timeout_seconds(
            mapping.get("approval_timeout_seconds", DEFAULT_APPROVAL_TIMEOUT_SECONDS),
            "web.approval_timeout_seconds",
            path=path,
        ),
        followup_queue_enabled=_parse_bool(
            mapping.get("followup_queue_enabled", True),
            path,
            "web.followup_queue_enabled",
        ),
        followup_queue_max_size=_parse_positive_int_field(
            mapping.get("followup_queue_max_size", DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE),
            "web.followup_queue_max_size",
            path=path,
        ),
    )


def _parse_positive_int_field(raw: Any, field_name: str, *, path: Path) -> int:
    """Strict positive-int parsing for web config fields (reject bool)."""
    if isinstance(raw, bool):
        raise ConfigError(f"{path}: {field_name} must be a positive integer")
    return _validate_positive_int(raw, field_name, path=path)


def _parse_timeout_seconds(raw: Any, field_name: str, *, path: Path) -> int:
    """pending 交互超时的配置校验：必须是正整数秒。

    ``_validate_positive_int`` 不能直接用：``isinstance(True, int)`` 为真，YAML 的
    ``true`` 会被静默接受，随后 ``asyncio.wait_for(timeout=True)`` 等价于 **1 秒**
    超时——配置「看起来生效」而审批几乎必然 unavailable。bool 在这里一定是用户写错，
    按「非整数」结构化拒绝（与 ``_parse_non_negative_int`` 的既有约定一致）。
    """
    if isinstance(raw, bool):
        raise ConfigError(f"{path}: {field_name} must be a positive integer")
    return _validate_positive_int(raw, field_name, path=path)


def _parse_supervisor_config(raw: Any, path: Path) -> SupervisorConfig:
    """Parse ``supervisor`` (S2 rollback switch + router/worker knobs)."""
    mapping = _expect_mapping(raw, path, "supervisor")
    router_model_raw = mapping.get("router_model", "")
    if not isinstance(router_model_raw, str):
        raise ConfigError(f"{path}: supervisor.router_model must be a string")
    return SupervisorConfig(
        enabled=_parse_bool(
            mapping.get("enabled", False), path, "supervisor.enabled"
        ),
        router_model=router_model_raw.strip(),
        router_max_iterations=_parse_positive_int_field(
            mapping.get("router_max_iterations", 8),
            "supervisor.router_max_iterations",
            path=path,
        ),
        summary_chars=_parse_positive_int_field(
            mapping.get("summary_chars", 100),
            "supervisor.summary_chars",
            path=path,
        ),
        max_inbox_items=_parse_positive_int_field(
            mapping.get("max_inbox_items", 20),
            "supervisor.max_inbox_items",
            path=path,
        ),
    )


_TRIGGER_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_TRIGGER_SOURCE_TYPES = ("cron", "fs", "benchmark", "ci", "im")
_TRIGGER_RESERVED_TYPES = ("benchmark", "ci", "im")


def _trigger_optional_str(
    mapping: dict[str, Any], key: str, path: Path, field_name: str
) -> str:
    if key not in mapping:
        return ""
    raw = mapping[key]
    if not isinstance(raw, str):
        raise ConfigError(f"{path}: {field_name} must be a string")
    return raw.strip()


def _validate_trigger_id(value: str, path: Path, field_name: str, *, required: bool) -> str:
    if not value:
        if required:
            raise ConfigError(f"{path}: {field_name} must be non-empty")
        return ""
    if not _TRIGGER_SOURCE_ID_RE.fullmatch(value):
        raise ConfigError(
            f"{path}: {field_name} must match [A-Za-z0-9_-]+ (got {value!r})"
        )
    return value


def _validate_trigger_watch_path(raw: str, path: Path, field_name: str) -> str:
    candidate = raw.strip()
    if not candidate:
        raise ConfigError(f"{path}: {field_name} must not be empty")
    if candidate.startswith("~"):
        raise ConfigError(f"{path}: {field_name} must be workspace-relative: {raw!r}")
    if candidate.startswith("/") or (len(candidate) > 1 and candidate[1] == ":"):
        raise ConfigError(f"{path}: {field_name} must be workspace-relative: {raw!r}")
    if "\\" in candidate:
        raise ConfigError(f"{path}: {field_name} must use POSIX separators: {raw!r}")
    parts = [part for part in candidate.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ConfigError(f"{path}: {field_name} must not contain '..': {raw!r}")
    return "/".join(parts) if parts else "."


def _parse_trigger_source_config(
    raw: Any, index: int, path: Path
) -> TriggerSourceConfig:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: triggers.sources[{index}] must be a mapping")
    prefix = f"triggers.sources[{index}]"
    source_id = _trigger_optional_str(raw, "id", path, f"{prefix}.id")
    source_id = _validate_trigger_id(source_id, path, f"{prefix}.id", required=True)
    source_type = _trigger_optional_str(raw, "type", path, f"{prefix}.type")
    if source_type not in _TRIGGER_SOURCE_TYPES:
        raise ConfigError(
            f"{path}: {prefix}.type must be one of {', '.join(_TRIGGER_SOURCE_TYPES)}"
        )
    enabled = (
        _parse_bool(raw["enabled"], path, f"{prefix}.enabled")
        if "enabled" in raw
        else True
    )
    if source_type in _TRIGGER_RESERVED_TYPES and enabled:
        raise ConfigError(
            f"{path}: {prefix}.type={source_type!r} is a reserved, not-implemented "
            "read-only source; disable it or omit it"
        )
    bot_id = _validate_trigger_id(
        _trigger_optional_str(raw, "bot_id", path, f"{prefix}.bot_id"),
        path,
        f"{prefix}.bot_id",
        required=False,
    )
    thread_id = _validate_trigger_id(
        _trigger_optional_str(raw, "thread_id", path, f"{prefix}.thread_id"),
        path,
        f"{prefix}.thread_id",
        required=False,
    )
    prompt = _trigger_optional_str(raw, "prompt", path, f"{prefix}.prompt")
    schedule = _trigger_optional_str(raw, "schedule", path, f"{prefix}.schedule")
    every_raw = raw.get("every_seconds")
    every_seconds = 0
    if "every_seconds" in raw:
        every_seconds = _parse_positive_int_field(
            every_raw, f"{prefix}.every_seconds", path=path
        )
    paths_raw = raw.get("paths", [])
    paths = _parse_string_list(paths_raw, path, f"{prefix}.paths")
    ignore_patterns = _parse_string_list(
        raw.get("ignore_patterns", []), path, f"{prefix}.ignore_patterns"
    )
    if source_type == "cron":
        if bool(schedule) == bool(every_seconds):
            raise ConfigError(
                f"{path}: {prefix} cron source requires exactly one of "
                "schedule or every_seconds"
            )
        if paths or ignore_patterns:
            raise ConfigError(
                f"{path}: {prefix} paths/ignore_patterns are only valid for fs sources"
            )
        if schedule:
            from agent.triggers.cron_expr import parse_cron

            try:
                parse_cron(schedule)
            except ValueError as exc:
                raise ConfigError(f"{path}: {prefix}.schedule invalid: {exc}") from exc
        every_seconds = int(every_seconds or 0)
    elif source_type == "fs":
        if schedule or every_seconds:
            raise ConfigError(
                f"{path}: {prefix} schedule/every_seconds are only valid for cron sources"
            )
        if not paths:
            raise ConfigError(f"{path}: {prefix}.paths must list at least one path")
        paths = tuple(
            _validate_trigger_watch_path(item, path, f"{prefix}.paths")
            for item in paths
        )
    else:
        if schedule or every_seconds or paths or ignore_patterns:
            raise ConfigError(
                f"{path}: {prefix} reserved source accepts no source-specific fields"
            )
    return TriggerSourceConfig(
        id=source_id,
        type=source_type,
        enabled=enabled,
        bot_id=bot_id,
        thread_id=thread_id,
        prompt=prompt,
        schedule=schedule,
        every_seconds=every_seconds,
        paths=paths,
        ignore_patterns=ignore_patterns,
    )


def _parse_trigger_rule_config(raw: Any, index: int, path: Path) -> TriggerRuleConfig:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: triggers.rules[{index}] must be a mapping")
    prefix = f"triggers.rules[{index}]"
    rule_id = _trigger_optional_str(raw, "id", path, f"{prefix}.id") or f"rule-{index}"
    rule_id = _validate_trigger_id(rule_id, path, f"{prefix}.id", required=True)
    source = _trigger_optional_str(raw, "source", path, f"{prefix}.source")
    if source and source not in _TRIGGER_SOURCE_TYPES:
        raise ConfigError(
            f"{path}: {prefix}.source must be one of {', '.join(_TRIGGER_SOURCE_TYPES)}"
        )
    source_id = _validate_trigger_id(
        _trigger_optional_str(raw, "source_id", path, f"{prefix}.source_id"),
        path,
        f"{prefix}.source_id",
        required=False,
    )
    event_type = _trigger_optional_str(raw, "event_type", path, f"{prefix}.event_type")
    path_prefix = _trigger_optional_str(raw, "path_prefix", path, f"{prefix}.path_prefix")
    if path_prefix:
        if path_prefix.startswith("/") or ".." in path_prefix.split("/"):
            raise ConfigError(
                f"{path}: {prefix}.path_prefix must be workspace-relative without '..'"
            )
    bot_id = _validate_trigger_id(
        _trigger_optional_str(raw, "bot_id", path, f"{prefix}.bot_id"),
        path,
        f"{prefix}.bot_id",
        required=False,
    )
    thread_id = _validate_trigger_id(
        _trigger_optional_str(raw, "thread_id", path, f"{prefix}.thread_id"),
        path,
        f"{prefix}.thread_id",
        required=True,
    )
    return TriggerRuleConfig(
        id=rule_id,
        source=source,
        source_id=source_id,
        event_type=event_type,
        path_prefix=path_prefix,
        bot_id=bot_id,
        thread_id=thread_id,
    )


def _parse_triggers_config(raw: Any, path: Path) -> TriggersConfig:
    """Parse ``triggers`` (S3 read-only trigger sources/rules + rollback switch)."""
    mapping = _expect_mapping(raw, path, "triggers")
    enabled = (
        _parse_bool(mapping["enabled"], path, "triggers.enabled")
        if "enabled" in mapping
        else False
    )
    default_bot_id = _validate_trigger_id(
        _trigger_optional_str(mapping, "default_bot_id", path, "triggers.default_bot_id"),
        path,
        "triggers.default_bot_id",
        required=False,
    )
    max_pending_events = _parse_positive_int_field(
        mapping.get("max_pending_events", 100),
        "triggers.max_pending_events",
        path=path,
    )
    sources_raw = mapping.get("sources", [])
    if not isinstance(sources_raw, list):
        raise ConfigError(f"{path}: triggers.sources must be a list")
    sources: list[TriggerSourceConfig] = []
    seen_source_ids: set[str] = set()
    for index, item in enumerate(sources_raw):
        source = _parse_trigger_source_config(item, index, path)
        if source.id in seen_source_ids:
            raise ConfigError(f"{path}: duplicate trigger source id: {source.id!r}")
        seen_source_ids.add(source.id)
        sources.append(source)
    rules_raw = mapping.get("rules", [])
    if not isinstance(rules_raw, list):
        raise ConfigError(f"{path}: triggers.rules must be a list")
    rules: list[TriggerRuleConfig] = []
    seen_rule_ids: set[str] = set()
    for index, item in enumerate(rules_raw):
        rule = _parse_trigger_rule_config(item, index, path)
        if rule.id in seen_rule_ids:
            raise ConfigError(f"{path}: duplicate trigger rule id: {rule.id!r}")
        seen_rule_ids.add(rule.id)
        rules.append(rule)
    return TriggersConfig(
        enabled=enabled,
        default_bot_id=default_bot_id,
        max_pending_events=max_pending_events,
        sources=tuple(sources),
        rules=tuple(rules),
    )


def _parse_cost_budget_config(raw: Any, path: Path) -> CostBudgetConfig:
    """Parse ``cost_budget`` (0 = unlimited; strict non-negative numbers)."""
    mapping = _expect_mapping(raw, path, "cost_budget")
    return CostBudgetConfig(
        daily_usd=_parse_non_negative_float(
            mapping.get("daily_usd", 0.0),
            "cost_budget.daily_usd",
            path=path,
        ),
        reserve_usd_per_call=_parse_non_negative_float(
            mapping.get("reserve_usd_per_call", 0.0),
            "cost_budget.reserve_usd_per_call",
            path=path,
        ),
    )


def _parse_benchmark_config(raw: Any, path: Path) -> BenchmarkConfig:
    mapping = _expect_mapping(raw, path, "benchmark")
    return BenchmarkConfig(
        parallel=_validate_positive_int(
            mapping.get("parallel", 1),
            "benchmark.parallel",
            path=path,
        ),
        parallel_explicit="parallel" in mapping,
        timeout_seconds=_validate_positive_int(
            mapping.get("timeout_seconds", 600),
            "benchmark.timeout_seconds",
            path=path,
        ),
    )


def _parse_memory_config(raw: Any, path: Path) -> MemoryConfig:
    mapping = _expect_mapping(raw, path, "memory")
    try:
        threshold = float(mapping.get("dedup_recall_threshold", 0.5))
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            f"{path}: memory.dedup_recall_threshold must be a number"
        ) from exc
    decay_threshold_raw = mapping.get("decay_threshold", 1.5)
    if decay_threshold_raw is None:
        decay_threshold = None
    elif isinstance(decay_threshold_raw, bool):
        raise ConfigError(
            f"{path}: memory.decay_threshold must be a number or null (got bool)"
        )
    else:
        try:
            decay_threshold = float(decay_threshold_raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"{path}: memory.decay_threshold must be a number or null"
            ) from exc
    return MemoryConfig(
        archive_after_days=_validate_positive_int(
            mapping.get("archive_after_days", 30),
            "memory.archive_after_days",
            path=path,
        ),
        recency_halflife_days=_validate_positive_int(
            mapping.get("recency_halflife_days", 30),
            "memory.recency_halflife_days",
            path=path,
        ),
        importance_default=_validate_positive_int(
            mapping.get("importance_default", 3),
            "memory.importance_default",
            path=path,
        ),
        recall_top_k=_validate_positive_int(
            mapping.get("recall_top_k", 5),
            "memory.recall_top_k",
            path=path,
        ),
        summary_tokens=_validate_positive_int(
            mapping.get("summary_tokens", 50),
            "memory.summary_tokens",
            path=path,
        ),
        dedup_recall_threshold=threshold,
        decay_threshold=decay_threshold,
        decay_interval_seconds=_validate_positive_int(
            mapping.get("decay_interval_seconds", 3600),
            "memory.decay_interval_seconds",
            path=path,
        ),
        git_backend_enabled=_parse_bool(
            mapping.get("git_backend_enabled", True),
            path,
            "memory.git_backend_enabled",
        ),
        review_enabled=_parse_bool(
            mapping.get("review_enabled", True), path, "memory.review_enabled"
        ),
        review_group_lag=_parse_timeout_seconds(
            mapping.get("review_group_lag", 30), "memory.review_group_lag", path=path
        ),
        review_read_limit=_parse_timeout_seconds(
            mapping.get("review_read_limit", 24), "memory.review_read_limit", path=path
        ),
        review_model=_parse_optional_string(
            mapping.get("review_model"), path, "memory.review_model"
        ),
    )


def _parse_team_config(raw: Any, path: Path) -> TeamConfig:
    """群聊板块的运行参数（change ``web-agent-group-chat``）。

    ``team.max_sessions`` 是内部会话数上限（Q4 拍板缺省 50，可配置）；达到上限时
    新建**排队**，不拒绝。其余四项与参照 ``groups.js:24-27`` 同值，改动它们只影响
    轮次预算，不影响终止语义（三出口）。
    """
    mapping = _expect_mapping(raw, path, "team")
    timeout_raw = mapping.get("turn_timeout_seconds", 240.0)
    if isinstance(timeout_raw, bool):
        raise ConfigError(f"{path}: team.turn_timeout_seconds must be a number")
    try:
        turn_timeout = float(timeout_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            f"{path}: team.turn_timeout_seconds must be a number"
        ) from exc
    if turn_timeout <= 0:
        raise ConfigError(f"{path}: team.turn_timeout_seconds must be positive")
    return TeamConfig(
        max_sessions=_parse_timeout_seconds(
            mapping.get("max_sessions", 50), "team.max_sessions", path=path
        ),
        turn_timeout_seconds=turn_timeout,
        extra_turns=_parse_non_negative_int(
            mapping.get("extra_turns", 4), "team.extra_turns", path=path
        ),
        admin_extra_turns=_parse_non_negative_int(
            mapping.get("admin_extra_turns", 4), "team.admin_extra_turns", path=path
        ),
        turns_each=_parse_timeout_seconds(
            mapping.get("turns_each", 2), "team.turns_each", path=path
        ),
        admin_turns_each=_parse_timeout_seconds(
            mapping.get("admin_turns_each", 4), "team.admin_turns_each", path=path
        ),
    )


def _parse_sandbox_config(raw: Any, path: Path) -> SandboxConfig:
    mapping = _expect_mapping(raw, path, "sandbox")
    memory_mb = mapping.get("memory_mb")
    cpus = mapping.get("cpus")
    return SandboxConfig(
        backend=_validate_string_item(
            mapping.get("backend", "process"), path, "sandbox.backend"
        ),
        image=_validate_string_item(
            mapping.get("image", "alpine:latest"), path, "sandbox.image"
        ),
        memory_mb=(
            _validate_positive_int(memory_mb, "sandbox.memory_mb", path=path)
            if memory_mb is not None
            else None
        ),
        cpus=(
            _parse_positive_float(cpus, "sandbox.cpus", path=path)
            if cpus is not None
            else None
        ),
        timeout_seconds=_parse_positive_float(
            mapping.get("timeout_seconds", 30.0), "sandbox.timeout_seconds", path=path
        ),
    )


def _parse_subagents_config(raw: Any, path: Path) -> SubagentsConfig:
    mapping = _expect_mapping(raw, path, "subagents")
    budget = _expect_mapping(mapping.get("budget", {}), path, "subagents.budget")
    max_tokens = budget.get("max_tokens")
    max_time_s = budget.get("max_time_s")
    # ``max_active`` supersedes the legacy ``max_concurrent_runs`` key; when
    # both are present the new key wins.
    if "max_active" in mapping:
        max_active = mapping["max_active"]
    else:
        max_active = mapping.get("max_concurrent_runs", 5)
    max_depth = mapping.get("max_depth", 3)
    return SubagentsConfig(
        max_active=_validate_positive_int(
            max_active, "subagents.max_active", path=path
        ),
        max_queued_runs=_validate_positive_int(
            mapping.get("max_queued_runs", 20), "subagents.max_queued_runs", path=path
        ),
        max_spawns=_validate_positive_int(
            mapping.get("max_spawns", 200), "subagents.max_spawns", path=path
        ),
        max_depth=_validate_positive_int(max_depth, "subagents.max_depth", path=path),
        default_max_tokens=(
            _validate_positive_int(max_tokens, "subagents.budget.max_tokens", path=path)
            if max_tokens is not None
            else None
        ),
        default_max_time_s=(
            _parse_positive_float(max_time_s, "subagents.budget.max_time_s", path=path)
            if max_time_s is not None
            else None
        ),
        workflow=_parse_workflow_limits(
            _require_section(mapping, "workflow", path, "subagents.workflow"), path
        ),
    )


def _parse_workflow_limits(raw: Any, path: Path) -> WorkflowLimitsConfig:
    """``_parse_subagents_config`` 是唯一的解析入口且逐字段显式取值——
    只给 dataclass 默认值不会让 yaml 生效（C1 grill 的教训）。"""
    mapping = _expect_mapping(raw, path, "subagents.workflow")
    return WorkflowLimitsConfig(
        recursion_limit=_validate_positive_int(
            mapping.get("recursion_limit", 100),
            "subagents.workflow.recursion_limit",
            path=path,
        ),
        max_nodes=_validate_positive_int(
            mapping.get("max_nodes", 200), "subagents.workflow.max_nodes", path=path
        ),
        max_runs=_validate_positive_int(
            mapping.get("max_runs", 300), "subagents.workflow.max_runs", path=path
        ),
        aggregation=_parse_aggregation(mapping.get("aggregation", {}), path),
        budget=_parse_workflow_budget(
            _require_section(mapping, "budget", path, "subagents.workflow.budget"), path
        ),
    )


def _parse_workflow_budget(raw: Any, path: Path) -> WorkflowBudgetConfig:
    """逐字段显式解析 ``subagents.workflow.budget``（D6，照 ``_parse_aggregation`` 纪律）。

    四字段是**运行期四维度预算**，``0 = 不限``——所以走专用的非负解析函数
    （:func:`_parse_non_negative_int` / :func:`_parse_non_negative_float`），
    不能复用会拒绝 0 的全局 ``_validate_positive_int`` / ``_parse_positive_float``
    （``subagents.budget.*`` 等既有键的正数语义必须保持不变，Q11）。

    **缺省（键不存在）一律落到 0 = 不限**（change ``workflow-budget-unbounded-default``，
    D1）：未配置就不设上限，只有显式写下数值（含显式 0）才设闸。字段级显式 ``null``
    仍拒绝（缺值不能让某个安全维度被静默关掉）；段落级 ``null`` 同样拒绝（D7）。
    """
    mapping = _expect_mapping(raw, path, "subagents.workflow.budget")
    return WorkflowBudgetConfig(
        max_total_tokens=_parse_non_negative_int(
            mapping.get("max_total_tokens", 0),
            "subagents.workflow.budget.max_total_tokens",
            path=path,
        ),
        max_total_cost_usd=_parse_non_negative_float(
            mapping.get("max_total_cost_usd", 0),
            "subagents.workflow.budget.max_total_cost_usd",
            path=path,
        ),
        max_total_runs=_parse_non_negative_int(
            mapping.get("max_total_runs", 0),
            "subagents.workflow.budget.max_total_runs",
            path=path,
        ),
        max_wall_time_s=_parse_non_negative_float(
            mapping.get("max_wall_time_s", 0),
            "subagents.workflow.budget.max_wall_time_s",
            path=path,
        ),
    )


def _parse_aggregation(raw: Any, path: Path) -> AggregationConfig:
    """逐字段显式解析 ``subagents.workflow.aggregation``（grill 决策 7）。

    只给 dataclass 默认值不会让 yaml 生效——每个新字段都必须在这里 ``mapping.get``
    一次，否则模型/用户改了配置也读不到。
    """
    mapping = _expect_mapping(raw, path, "subagents.workflow.aggregation")

    thresholds = _expect_mapping(
        mapping.get("thresholds", {}), path, "subagents.workflow.aggregation.thresholds"
    )
    budgets = _expect_mapping(
        mapping.get("token_budgets", {}), path, "subagents.workflow.aggregation.token_budgets"
    )

    leaf = _validate_positive_int(
        budgets.get("leaf", 300),
        "subagents.workflow.aggregation.token_budgets.leaf",
        path=path,
    )
    shard = _validate_positive_int(
        budgets.get("shard", 800),
        "subagents.workflow.aggregation.token_budgets.shard",
        path=path,
    )
    domain = _validate_positive_int(
        budgets.get("domain", 1500),
        "subagents.workflow.aggregation.token_budgets.domain",
        path=path,
    )
    root = _validate_positive_int(
        budgets.get("root", 3000),
        "subagents.workflow.aggregation.token_budgets.root",
        path=path,
    )
    # Q8：四档预算非递减（允许相等）；严格递减是配置错误。
    tiers = (("leaf", leaf), ("shard", shard), ("domain", domain), ("root", root))
    for (lower_name, lower), (upper_name, upper) in zip(tiers, tiers[1:]):
        if lower > upper:
            raise ConfigError(
                f"{path}: subagents.workflow.aggregation.token_budgets must be "
                f"non-decreasing (leaf <= shard <= domain <= root), got "
                f"{lower_name}={lower} > {upper_name}={upper}"
            )

    return AggregationConfig(
        thresholds=AggregationThresholdsConfig(
            max_fan_in=_validate_positive_int(
                thresholds.get("max_fan_in", 10),
                "subagents.workflow.aggregation.thresholds.max_fan_in",
                path=path,
            )
        ),
        token_budgets=AggregationTokenBudgetsConfig(
            leaf=leaf, shard=shard, domain=domain, root=root
        ),
    )


def _parse_deliberation_config(raw: Any, path: Path) -> DeliberationConfig:
    mapping = _expect_mapping(raw, path, "deliberation")
    allowed = {
        "tools", "web", "input_roots", "state_root", "profile_dir",
        "models", "limits",
    }
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ConfigError(f"{path}: unknown deliberation field(s): {', '.join(unknown)}")
    base = path.parent

    tools_raw = _require_section(mapping, "tools", path, "deliberation.tools")
    tools_unknown = sorted(
        set(tools_raw) - {"enabled", "require_owner_enable", "owner_enable_env"}
    )
    if tools_unknown:
        raise ConfigError(f"{path}: unknown deliberation.tools field(s): {', '.join(tools_unknown)}")
    owner_enable_env = tools_raw.get("owner_enable_env", "ASTERWYND_DELIBERATION_OWNER_ENABLED")
    if not isinstance(owner_enable_env, str) or not owner_enable_env.strip():
        raise ConfigError(
            f"{path}: deliberation.tools.owner_enable_env must be a non-empty string"
        )
    tools = DeliberationToolsConfig(
        enabled=_parse_bool(tools_raw.get("enabled", False), path, "deliberation.tools.enabled"),
        require_owner_enable=_parse_bool(
            tools_raw.get("require_owner_enable", True),
            path,
            "deliberation.tools.require_owner_enable",
        ),
        owner_enable_env=owner_enable_env.strip(),
    )

    web_raw = _require_section(mapping, "web", path, "deliberation.web")
    web_allowed = {
        "enabled", "host", "auth_required_on_non_loopback",
        "per_workspace_concurrency", "rate_limit_per_min", "auth_token_env",
    }
    web_unknown = sorted(set(web_raw) - web_allowed)
    if web_unknown:
        raise ConfigError(f"{path}: unknown deliberation.web field(s): {', '.join(web_unknown)}")
    host = web_raw.get("host", "127.0.0.1")
    if not isinstance(host, str) or not host.strip():
        raise ConfigError(f"{path}: deliberation.web.host must be a non-empty string")
    web_auth_required = _parse_bool(
        web_raw.get("auth_required_on_non_loopback", True),
        path,
        "deliberation.web.auth_required_on_non_loopback",
    )
    normalized_host = host.strip().lower().strip("[]")
    host_is_loopback = normalized_host == "localhost"
    if not host_is_loopback:
        import ipaddress

        try:
            host_is_loopback = ipaddress.ip_address(normalized_host).is_loopback
        except ValueError:
            host_is_loopback = False
    if not host_is_loopback and not web_auth_required:
        raise ConfigError(
            f"{path}: deliberation.web.auth_required_on_non_loopback cannot be false "
            "when deliberation.web.host is non-loopback"
        )
    web = DeliberationWebConfig(
        enabled=_parse_bool(web_raw.get("enabled", False), path, "deliberation.web.enabled"),
        host=host.strip(),
        auth_required_on_non_loopback=web_auth_required,
        per_workspace_concurrency=_parse_positive_int_field(
            web_raw.get("per_workspace_concurrency", 1),
            "deliberation.web.per_workspace_concurrency",
            path=path,
        ),
        rate_limit_per_min=_parse_positive_int_field(
            web_raw.get("rate_limit_per_min", 6),
            "deliberation.web.rate_limit_per_min",
            path=path,
        ),
        auth_token_env=_parse_optional_string(
            web_raw.get("auth_token_env", "ASTERWYND_DELIBERATION_TOKEN"),
            path,
            "deliberation.web.auth_token_env",
        ) or "ASTERWYND_DELIBERATION_TOKEN",
    )

    def _safe_rel_path(raw_value: Any, field: str) -> Path:
        text = _parse_optional_string(raw_value, path, field)
        if text is None:
            raise ConfigError(f"{path}: {field} must be a non-empty path")
        candidate = Path(os.path.expandvars(text)).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        return candidate.resolve()

    input_roots: list[Path] = []
    raw_roots = mapping.get("input_roots", [])
    if raw_roots is None or not isinstance(raw_roots, list):
        raise ConfigError(f"{path}: deliberation.input_roots must be a list of paths")
    for item in raw_roots:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{path}: deliberation.input_roots entries must be non-empty strings")
        candidate = Path(os.path.expandvars(item.strip())).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        resolved = candidate.resolve()
        if resolved not in input_roots:
            input_roots.append(resolved)

    state_root = None
    if mapping.get("state_root") is not None:
        state_root = _safe_rel_path(mapping.get("state_root"), "deliberation.state_root")
    profile_dir = None
    if mapping.get("profile_dir") is not None:
        profile_dir = _safe_rel_path(mapping.get("profile_dir"), "deliberation.profile_dir")

    models: list[DeliberationModelConfig] = []
    raw_models = mapping.get("models", [])
    if raw_models is None or not isinstance(raw_models, list):
        raise ConfigError(f"{path}: deliberation.models must be a list")
    seen_keys: set[str] = set()
    known_providers = {"openai", "anthropic"}
    for index, item in enumerate(raw_models):
        item_path = f"deliberation.models[{index}]"
        model_map = _expect_mapping(item, path, item_path)
        allowed_model = {
            "key", "provider", "model", "family", "context_window", "price_source",
        }
        unknown_model = sorted(set(model_map) - allowed_model)
        if unknown_model:
            raise ConfigError(
                f"{path}: unknown {item_path} field(s): {', '.join(unknown_model)}"
            )
        key = _parse_optional_string(model_map.get("key"), path, f"{item_path}.key")
        provider = _parse_optional_string(model_map.get("provider"), path, f"{item_path}.provider")
        model_name = _parse_optional_string(model_map.get("model"), path, f"{item_path}.model")
        if not key or not provider or not model_name:
            raise ConfigError(f"{path}: {item_path} requires key, provider and model")
        if key in seen_keys:
            raise ConfigError(f"{path}: duplicate deliberation model key {key!r}")
        seen_keys.add(key)
        if provider not in known_providers:
            raise ConfigError(
                f"{path}: unknown provider {provider!r} for model key {key!r}"
            )
        family = model_map.get("family", "unknown")
        if not isinstance(family, str) or not family.strip():
            raise ConfigError(f"{path}: {item_path}.family must be a non-empty string")
        context_window = _validate_positive_int(
            model_map.get("context_window", 128000),
            f"{item_path}.context_window",
            path=path,
        )
        price_source = _parse_optional_string(
            model_map.get("price_source", "table_v1"), path, f"{item_path}.price_source"
        ) or "table_v1"
        models.append(
            DeliberationModelConfig(
                key=key,
                provider=provider,
                model=model_name,
                family=family.strip() or "unknown",
                context_window=context_window,
                price_source=price_source,
            )
        )

    limits_raw = _require_section(mapping, "limits", path, "deliberation.limits")
    limits_allowed = {
        "max_participants", "max_total_cost_usd", "max_total_runs",
        "max_wall_time_s", "max_concurrent_deliberations", "max_total_tokens",
    }
    limits_unknown = sorted(set(limits_raw) - limits_allowed)
    if limits_unknown:
        raise ConfigError(
            f"{path}: unknown deliberation.limits field(s): {', '.join(limits_unknown)}"
        )
    max_cost_raw = limits_raw.get("max_total_cost_usd")
    max_cost = None
    if max_cost_raw is not None:
        max_cost = _parse_positive_float(
            max_cost_raw, "deliberation.limits.max_total_cost_usd", path=path
        )
    max_tokens_raw = limits_raw.get("max_total_tokens")
    max_tokens = None
    if max_tokens_raw is not None:
        max_tokens = _validate_positive_int(
            max_tokens_raw, "deliberation.limits.max_total_tokens", path=path
        )
    limits = DeliberationLimitsConfig(
        max_participants=_parse_positive_int_field(
            limits_raw.get("max_participants", 8),
            "deliberation.limits.max_participants",
            path=path,
        ),
        max_total_cost_usd=max_cost,
        max_total_runs=_parse_positive_int_field(
            limits_raw.get("max_total_runs", 8),
            "deliberation.limits.max_total_runs",
            path=path,
        ),
        max_wall_time_s=_parse_positive_float(
            limits_raw.get("max_wall_time_s", 600.0),
            "deliberation.limits.max_wall_time_s",
            path=path,
        ),
        max_concurrent_deliberations=_parse_positive_int_field(
            limits_raw.get("max_concurrent_deliberations", 2),
            "deliberation.limits.max_concurrent_deliberations",
            path=path,
        ),
        max_total_tokens=max_tokens,
    )
    return DeliberationConfig(
        tools=tools,
        web=web,
        input_roots=tuple(input_roots),
        state_root=state_root,
        profile_dir=profile_dir,
        models=tuple(models),
        limits=limits,
    )


def _expect_mapping(raw: Any, path: Path, field_name: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: {field_name} must be a mapping")
    return raw


def _require_section(
    mapping: dict[str, Any], key: str, path: Path, field_name: str
) -> dict[str, Any]:
    """取一个子段：**键缺失 → 空段（走默认）**；**键存在但值为 ``null`` → 报错**。

    change ``workflow-budget-unbounded-default`` D7（grill Q2 用户确认）：段落级
    显式 ``null`` 不得静默当成「未配置」。未配置的后果在预算链上是「四维全部不限」，
    与字段级 ``null`` 的明确拒绝口径必须一致——否则用户写个空段准备稍后填，会
    静默把整条安全闸关掉。用户原则：不写该字段 = 没有上限；写了且有值 = 设上限；
    写了但不给值 = 配置错误。
    """
    if key not in mapping:
        return {}
    value = mapping[key]
    if value is None:
        raise ConfigError(f"{path}: {field_name} must not be null")
    if not isinstance(value, dict):
        raise ConfigError(f"{path}: {field_name} must be a mapping")
    return value


def _parse_string_list(raw: Any, path: Path, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{path}: {field_name} must be a list of strings")
    values = []
    for item in raw:
        if not isinstance(item, str):
            raise ConfigError(f"{path}: {field_name} must be a list of strings")
        stripped = item.strip()
        if stripped:
            values.append(stripped)
    return tuple(values)


#: Characters that make a `tools.allowed_write_paths` entry a *pattern* rather
#: than a literal path. Globs are rejected outright: a "match everything" entry
#: would re-open `.git/config` along with the rest of the workspace, and codex's
#: precedent is to allow globs for deny-read only, granting writes through exact
#: paths (change: guard-write-allowlist, U2).
_ALLOWED_WRITE_PATH_GLOB_CHARS = ("*", "?", "[", "]")


def _parse_allowed_write_paths(raw: Any, path: Path, field_name: str) -> tuple[str, ...]:
    """Parse and validate `tools.allowed_write_paths` (fail fast, U2).

    Every entry must be a **canonical** workspace-relative literal path. Entries
    that could never match a `WorkspacePolicy.relative_path()` result are
    rejected loudly rather than accepted as silent no-ops.
    """
    values = _parse_string_list(raw, path, field_name)
    for entry in values:
        if any(char in entry for char in _ALLOWED_WRITE_PATH_GLOB_CHARS):
            raise ConfigError(
                f"{path}: {field_name} entry {entry!r} contains a glob metacharacter; "
                "write exemptions are exact paths (a 'match everything' entry would "
                "re-open .git/config as well)"
            )
        if entry.startswith("/"):
            raise ConfigError(
                f"{path}: {field_name} entry {entry!r} must be workspace-relative, not absolute"
            )
        if entry.endswith("/"):
            raise ConfigError(
                f"{path}: {field_name} entry {entry!r} is a directory form; "
                "list the exact files to exempt instead"
            )
        parts = [part for part in entry.split("/") if part not in ("", ".")]
        if ".." in parts:
            raise ConfigError(
                f"{path}: {field_name} entry {entry!r} contains a `..` segment"
            )
        if entry != "/".join(parts):
            raise ConfigError(
                f"{path}: {field_name} entry {entry!r} is not a canonical workspace-relative "
                "path (drop the leading `./`, `//` or backslashes)"
            )
        if "\\" in entry:
            raise ConfigError(
                f"{path}: {field_name} entry {entry!r} must use `/` as the separator"
            )
    return values


def _parse_bool(raw: Any, path: Path, field_name: str) -> bool:
    if not isinstance(raw, bool):
        raise ConfigError(f"{path}: {field_name} must be a boolean")
    return raw


def _parse_positive_int(raw: str, field_name: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{field_name} must be a positive integer") from exc
    return _validate_positive_int(value, field_name)


def _validate_positive_int(
    raw: Any,
    field_name: str,
    *,
    path: Path | None = None,
) -> int:
    if not isinstance(raw, int) or raw < 1:
        prefix = f"{path}: " if path else ""
        raise ConfigError(f"{prefix}{field_name} must be a positive integer")
    return raw


def _parse_non_negative_int(
    raw: Any,
    field_name: str,
    *,
    path: Path | None = None,
) -> int:
    """workflow 预算专用的非负整数解析（``0 = 不限``，Q11）。

    与 :func:`_validate_positive_int` 分开：后者服务 ``subagents.budget.*`` 等既有
    键，语义是「必须为正」；把 0 放行到那里会让「关掉某个安全闸」成为全局默认行为。
    """
    prefix = f"{path}: " if path else ""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ConfigError(
            f"{prefix}{field_name} must be a non-negative integer (0 = unlimited)"
        )
    return raw


def _parse_non_negative_float(
    raw: Any,
    field_name: str,
    *,
    path: Path | None = None,
) -> float:
    """workflow 预算专用的非负浮点解析（``0 = 不限``，Q11；int 可被拓宽）。"""
    prefix = f"{path}: " if path else ""
    if isinstance(raw, bool):
        raise ConfigError(
            f"{prefix}{field_name} must be a non-negative number (0 = unlimited)"
        )
    if isinstance(raw, int):
        value = float(raw)
    elif isinstance(raw, float):
        value = raw
    else:
        raise ConfigError(
            f"{prefix}{field_name} must be a non-negative number (0 = unlimited)"
        )
    if not math.isfinite(value) or value < 0:
        raise ConfigError(
            f"{prefix}{field_name} must be a finite non-negative number (0 = unlimited)"
        )
    return value


def _parse_positive_float(
    raw: Any,
    field_name: str,
    *,
    path: Path | None = None,
) -> float:
    """Parse a strictly-positive float (int accepted and widened)."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        value = float(raw)
    elif isinstance(raw, float):
        value = raw
    else:
        prefix = f"{path}: " if path else ""
        raise ConfigError(f"{prefix}{field_name} must be a positive number")
    if not math.isfinite(value) or value <= 0:
        prefix = f"{path}: " if path else ""
        raise ConfigError(f"{prefix}{field_name} must be a finite positive number")
    return value


def _default_modes() -> dict[AgentMode, ModeConfig]:
    return {mode: ModeConfig() for mode in AgentMode}
