from __future__ import annotations

import logging

from agent.code_intelligence.config import CodeIntelligenceConfig
from agent.config import BrowserConfig, MemoryConfig, QualityConfig, ReadOutputConfig, ToolSelectionConfig, WebSearchConfig
from agent.lsp.client import LspClientManager
from agent.run_config import ModePolicy
from agent.mcp.manager import McpManager
from agent.mcp.tools import McpTool
from agent.tools.base import Tool
from agent.tools.builtin.bash import BashTool
from agent.tools.builtin.code_intelligence import RepoMapTool, SymbolSearchTool
from agent.tools.builtin.edit import EditTool
from agent.tools.builtin.find import FindTool
from agent.tools.builtin.grep import GrepTool
from agent.tools.builtin.inspect_git_diff import InspectGitDiffTool
from agent.tools.builtin.list_files import ListFilesTool
from agent.tools.builtin.lsp import (
    LspDefinitionTool,
    LspDocumentSymbolsTool,
    LspDiagnosticsTool,
    LspHoverTool,
    LspReferencesTool,
    LspWorkspaceSymbolsTool,
)
from agent.tools.builtin.read import ReadTool
from agent.tools.builtin.read_doc import ReadDocTool
from agent.tools.builtin.web_fetch import WebFetchTool
from agent.tools.builtin.web_search import WebSearchTool
from agent.memory.persistent import PersistentMemory
from agent.tools.builtin.memory import (
    MemoryGitBackendTool,
    RecallMemoryTool,
    ResolveMemoryConflictTool,
    SaveMemoryTool,
    SearchMemoryTool,
)
from agent.tools.builtin.write import WriteTool
from agent.tools.builtin.worktree import EnterWorktreeTool, ExitWorktreeTool
from agent.tools.builtin.browser_tools import BROWSER_TOOL_CLASSES
from agent.tools.registry import ToolRegistry
from agent.tools.sandbox import ExecutionBackend, build_execution_backend
from agent.workspace_policy import WorkspacePolicy

logger = logging.getLogger("asterwynd.tools.factory")


def build_sandbox_from_config(config) -> "ExecutionBackend":
    """Build the backend selected by ``config.sandbox``, failing fast.

    Raises RuntimeError when the configured backend is unavailable. A silent
    fallback to ProcessBackend would quietly drop the isolation the user asked
    for, so every entrypoint (CLI, web, benchmark) gates on this.
    """
    sandbox = build_execution_backend(
        config.sandbox.backend,
        image=config.sandbox.image,
        memory_mb=config.sandbox.memory_mb,
        cpus=config.sandbox.cpus,
        timeout=config.sandbox.timeout_seconds,
    )
    if not sandbox.is_available():
        raise RuntimeError(
            f"sandbox backend {config.sandbox.backend!r} is unavailable"
            f" (for 'docker': is the Docker daemon running and the user in the"
            f" docker group?)"
        )
    return sandbox


KNOWN_BUILTIN_TOOL_NAMES = {
    "AskUserQuestion",
    "Bash",
    "Edit",
    "Find",
    "Grep",
    "InspectGitDiff",
    "ListFiles",
    "ExitPlanMode",
    "UpdatePlan",
    "RepoMap",
    "Read",
    "ReadDoc",
    "SymbolSearch",
    "LspDefinition",
    "LspReferences",
    "LspHover",
    "LspDocumentSymbols",
    "LspWorkspaceSymbols",
    "LspDiagnostics",
    "WebFetch",
    "WebSearch",
    "Write",
    "TaskOutput",
    "TaskStop",
    "TodoWrite",
    "SaveMemory",
    "RecallMemory",
    "SearchMemory",
    "ResolveMemoryConflict",
    "MemoryGitBackend",
    "ActivateSkill",
    "BrowserNavigate",
    "BrowserGetContent",
    "BrowserScreenshot",
    "BrowserScroll",
    "BrowserListTabs",
    "BrowserSwitchTab",
    "BrowserCloseTab",
    "EnterWorktree",
    "ExitWorktree",
}


def _wire_governance(
    registry: ToolRegistry,
    selection_config: ToolSelectionConfig | None,
    quality_config: QualityConfig | None,
) -> None:
    """Enable registry-level governance when configured.

    Design Q2/Q4/Q5: zero-dependency NGramEmbedding default, configurable
    latency budget and dedup threshold. Stable-layer tools are the core
    coding tools, always injected (design Q3). Batch-2 quality store feeds
    soft degradation out of the variable-layer selection candidates.
    """
    if selection_config is not None and selection_config.enabled:
        from agent.embedding import NGramEmbedding
        from agent.embedding.provider import DEFAULT_EMBEDDING_DIM
        from agent.tools.governance import SemanticDeduper, ToolLifecycle, ToolSelector

        embedder = NGramEmbedding(dim=DEFAULT_EMBEDDING_DIM)
        selector = ToolSelector(
            embedder=embedder,
            top_k=selection_config.top_k,
            latency_budget_ms=selection_config.latency_budget_ms,
        )
        deduper = SemanticDeduper(
            embedder=embedder, threshold=selection_config.dedup_threshold
        )
        lifecycle = ToolLifecycle()
        registry.set_selector(selector)
        registry.set_deduper(deduper)
        registry.set_lifecycle(lifecycle)
        registry._sync_governance_indexes()
    if quality_config is not None and quality_config.enabled:
        from agent.tools.governance import ToolQualityStore

        store = ToolQualityStore(
            window_size=quality_config.window_size,
            success_weight=quality_config.success_weight,
            duration_weight=quality_config.duration_weight,
            approval_weight=quality_config.approval_weight,
            duration_ceiling_ms=quality_config.duration_ceiling_ms,
            degrade_threshold=quality_config.degrade_threshold,
            min_samples=quality_config.min_samples,
            store_path=quality_config.store_path,
        )
        registry.set_quality(store)


def _build_memory_dedup_judge(llm, memory_config=None, cost_ledger=None):
    """Build the write-time memory dedup judge, or None when no LLM is wired."""
    if llm is None:
        return None
    from agent.memory.dedup import MemoryDedupJudge

    config = memory_config or MemoryConfig()
    return MemoryDedupJudge(
        llm=llm,
        recall_threshold=config.dedup_recall_threshold,
        cost_ledger=cost_ledger,
    )


def _apply_sandbox_to_tools(
    tools: list[Tool], sandbox: "ExecutionBackend | None"
) -> None:
    """Backfill a sandbox into pre-built BashTool instances.

    When a caller passes a pre-built ``tools`` list, ``get_default_tools`` is
    bypassed and its ``sandbox`` param would otherwise be silently ignored; the
    config knob must still reach the Bash tool.
    """
    if sandbox is None:
        return
    for tool in tools:
        if isinstance(tool, BashTool):
            tool.sandbox = sandbox


def build_default_tool_registry(
    *,
    policy: WorkspacePolicy | None = None,
    mode_policy: ModePolicy | None = None,
    ignore_patterns: tuple[str, ...] = (),
    code_intelligence_config: CodeIntelligenceConfig | None = None,
    web_search_config: WebSearchConfig | None = None,
    browser_config: BrowserConfig | None = None,
    mcp_manager: McpManager | None = None,
    tools: list[Tool] | None = None,
    persistent_memory: PersistentMemory | None = None,
    selection_config: ToolSelectionConfig | None = None,
    quality_config: QualityConfig | None = None,
    memory_config: MemoryConfig | None = None,
    read_output_config: ReadOutputConfig | None = None,
    llm=None,
    sandbox: "ExecutionBackend | None" = None,
    cost_ledger=None,
) -> ToolRegistry:
    registry = ToolRegistry(mode_policy=mode_policy)
    default_tools = tools or get_default_tools(
        policy=policy,
        ignore_patterns=ignore_patterns,
        code_intelligence_config=code_intelligence_config,
        web_search_config=web_search_config,
        browser_config=browser_config,
        persistent_memory=persistent_memory,
        memory_config=memory_config,
        read_output_config=read_output_config,
        llm=llm,
        sandbox=sandbox,
        cost_ledger=cost_ledger,
    )
    if tools is not None:
        _apply_sandbox_to_tools(tools, sandbox)
    for tool in [*default_tools, *_build_mcp_tools(mcp_manager)]:
        registry.register(tool)
    registry.workspace_policy = policy
    if mcp_manager is not None:
        # Degraded MCP servers drop their tools from both schema surfaces.
        registry.set_visibility_filter(mcp_manager.is_tool_degraded)
    _wire_governance(registry, selection_config, quality_config)
    registry.mode_policy.validate_known_tools(_known_tool_names(registry))
    return registry


def _build_mcp_tools(mcp_manager: McpManager | None) -> list[Tool]:
    if mcp_manager is None:
        return []
    return [McpTool(metadata, mcp_manager) for metadata in mcp_manager.tools]


def build_coding_tool_registry(
    *,
    policy: WorkspacePolicy | None = None,
    mode_policy: ModePolicy | None = None,
    ignore_patterns: tuple[str, ...] = (),
    code_intelligence_config: CodeIntelligenceConfig | None = None,
    browser_config: BrowserConfig | None = None,
    mcp_manager: McpManager | None = None,
    persistent_memory: PersistentMemory | None = None,
    memory_config: MemoryConfig | None = None,
    read_output_config: ReadOutputConfig | None = None,
    llm=None,
    sandbox: "ExecutionBackend | None" = None,
    cost_ledger=None,
) -> ToolRegistry:
    registry = ToolRegistry(mode_policy=mode_policy)
    for tool in [
        *get_coding_tools(
        policy=policy,
        ignore_patterns=ignore_patterns,
        code_intelligence_config=code_intelligence_config,
        browser_config=browser_config,
        persistent_memory=persistent_memory,
        memory_config=memory_config,
        read_output_config=read_output_config,
        llm=llm,
        sandbox=sandbox,
        cost_ledger=cost_ledger,
        ),
        *_build_mcp_tools(mcp_manager),
    ]:
        registry.register(tool)
    registry.workspace_policy = policy
    registry.mode_policy.validate_known_tools(_known_tool_names(registry))
    return registry


def _known_tool_names(registry: ToolRegistry) -> tuple[str, ...]:
    return tuple(sorted(KNOWN_BUILTIN_TOOL_NAMES | set(registry._tools)))


def _build_lsp_manager(
    policy: WorkspacePolicy,
    code_intelligence_config: CodeIntelligenceConfig | None,
) -> LspClientManager:
    config = (code_intelligence_config or CodeIntelligenceConfig()).lsp
    return LspClientManager(config=config, workspace_root=policy.workspace_root)


def _build_lsp_tools(
    policy: WorkspacePolicy,
    lsp_manager: LspClientManager,
) -> list[Tool]:
    return [
        LspDefinitionTool(policy=policy, lsp_manager=lsp_manager),
        LspReferencesTool(policy=policy, lsp_manager=lsp_manager),
        LspHoverTool(policy=policy, lsp_manager=lsp_manager),
        LspDocumentSymbolsTool(policy=policy, lsp_manager=lsp_manager),
        LspWorkspaceSymbolsTool(policy=policy, lsp_manager=lsp_manager),
        LspDiagnosticsTool(policy=policy, lsp_manager=lsp_manager),
    ]


def get_default_tools(
    policy: WorkspacePolicy | None = None,
    *,
    ignore_patterns: tuple[str, ...] = (),
    code_intelligence_config: CodeIntelligenceConfig | None = None,
    web_search_config: WebSearchConfig | None = None,
    browser_config: BrowserConfig | None = None,
    persistent_memory: PersistentMemory | None = None,
    memory_config: MemoryConfig | None = None,
    read_output_config: ReadOutputConfig | None = None,
    llm=None,
    sandbox: ExecutionBackend | None = None,
    cost_ledger=None,
) -> list[Tool]:
    policy = policy or WorkspacePolicy()
    config = memory_config or MemoryConfig()
    read_output = read_output_config or ReadOutputConfig()
    pmem = persistent_memory or PersistentMemory(
        policy.workspace_root,
        archive_after_days=config.archive_after_days,
        recency_halflife_days=config.recency_halflife_days,
        importance_default=config.importance_default,
        summary_tokens=config.summary_tokens,
        decay_interval_seconds=config.decay_interval_seconds,
        decay_threshold=config.decay_threshold,
    )
    lsp_manager = _build_lsp_manager(policy, code_intelligence_config)
    judge = _build_memory_dedup_judge(llm, memory_config, cost_ledger)
    tools: list[Tool] = [
        ReadTool(policy=policy, max_lines=read_output.max_lines, max_bytes=read_output.max_bytes),
        ReadDocTool(policy=policy),
        WriteTool(policy=policy, lsp_manager=lsp_manager),
        EditTool(policy=policy, lsp_manager=lsp_manager),
        BashTool(policy=policy, sandbox=sandbox),
        WebSearchTool(provider_configs=(web_search_config or WebSearchConfig()).providers),
        WebFetchTool(),
        GrepTool(policy=policy),
        InspectGitDiffTool(policy=policy),
        EnterWorktreeTool(policy=policy),
        ExitWorktreeTool(policy=policy),
        RepoMapTool(
            policy=policy,
            ignore_patterns=ignore_patterns,
            code_intelligence_config=code_intelligence_config,
        ),
        SymbolSearchTool(
            policy=policy,
            ignore_patterns=ignore_patterns,
            code_intelligence_config=code_intelligence_config,
        ),
        *_build_lsp_tools(policy, lsp_manager),
        SaveMemoryTool(
            memory=pmem,
            judge=judge,
            recall_top_k=(memory_config or MemoryConfig()).recall_top_k,
        ),
        RecallMemoryTool(memory=pmem),
        SearchMemoryTool(memory=pmem),
        ResolveMemoryConflictTool(memory=pmem),
        *(
            [MemoryGitBackendTool(memory=pmem)]
            if (memory_config or MemoryConfig()).git_backend_enabled
            else []
        ),
    ]

    # 浏览器工具：仅在 BrowserConfig 启用时注册
    if browser_config is not None and browser_config.enabled:
        try:
            browser_tools = _build_browser_tools(browser_config, policy)
            tools.extend(browser_tools)
        except Exception as exc:
            logger.warning("Failed to initialize browser tools: %s", exc)

    return tools


def _build_browser_tools(
    browser_config: BrowserConfig,
    policy: WorkspacePolicy,
) -> list[Tool]:
    """构建浏览器工具列表。

    如果 playwright 未安装，记录警告并返回空列表。
    """
    from agent.browser.policy import BrowserPolicy
    from agent.browser.service import BrowserService, BrowserNotAvailableError

    browser_policy = BrowserPolicy(browser_config, workspace_policy=policy)
    browser_service = BrowserService(browser_policy, browser_config)

    # 预检查 playwright 可用性（通过惰性导入检测）
    try:
        import importlib
        importlib.import_module("playwright")
    except ImportError:
        logger.warning(
            "Browser tools enabled but playwright is not installed. "
            "Install with: pip install playwright && playwright install chromium"
        )
        return []

    return [
        tool_cls(browser_service=browser_service)
        for tool_cls in BROWSER_TOOL_CLASSES
    ]


def get_coding_tools(
    policy: WorkspacePolicy | None = None,
    *,
    ignore_patterns: tuple[str, ...] = (),
    code_intelligence_config: CodeIntelligenceConfig | None = None,
    browser_config: BrowserConfig | None = None,
    persistent_memory: PersistentMemory | None = None,
    memory_config: MemoryConfig | None = None,
    read_output_config: ReadOutputConfig | None = None,
    llm=None,
    sandbox: ExecutionBackend | None = None,
    cost_ledger=None,
) -> list[Tool]:
    policy = policy or WorkspacePolicy()
    config = memory_config or MemoryConfig()
    read_output = read_output_config or ReadOutputConfig()
    pmem = persistent_memory or PersistentMemory(
        policy.workspace_root,
        archive_after_days=config.archive_after_days,
        recency_halflife_days=config.recency_halflife_days,
        importance_default=config.importance_default,
        summary_tokens=config.summary_tokens,
        decay_interval_seconds=config.decay_interval_seconds,
        decay_threshold=config.decay_threshold,
    )
    lsp_manager = _build_lsp_manager(policy, code_intelligence_config)
    judge = _build_memory_dedup_judge(llm, memory_config, cost_ledger)
    tools: list[Tool] = [
        ReadTool(policy=policy, max_lines=read_output.max_lines, max_bytes=read_output.max_bytes),
        ReadDocTool(policy=policy),
        WriteTool(policy=policy, lsp_manager=lsp_manager),
        EditTool(policy=policy, lsp_manager=lsp_manager),
        InspectGitDiffTool(policy=policy),
        ListFilesTool(policy=policy, ignore_patterns=ignore_patterns),
        FindTool(policy=policy, ignore_patterns=ignore_patterns),
        RepoMapTool(
            policy=policy,
            ignore_patterns=ignore_patterns,
            code_intelligence_config=code_intelligence_config,
        ),
        SymbolSearchTool(
            policy=policy,
            ignore_patterns=ignore_patterns,
            code_intelligence_config=code_intelligence_config,
        ),
        GrepTool(policy=policy),
        EnterWorktreeTool(policy=policy),
        ExitWorktreeTool(policy=policy),
        BashTool(policy=policy, sandbox=sandbox),
        *_build_lsp_tools(policy, lsp_manager),
        SaveMemoryTool(
            memory=pmem,
            judge=judge,
            recall_top_k=(memory_config or MemoryConfig()).recall_top_k,
        ),
        RecallMemoryTool(memory=pmem),
        SearchMemoryTool(memory=pmem),
        ResolveMemoryConflictTool(memory=pmem),
        *(
            [MemoryGitBackendTool(memory=pmem)]
            if (memory_config or MemoryConfig()).git_backend_enabled
            else []
        ),
    ]

    # 浏览器工具：仅在 BrowserConfig 启用时注册
    if browser_config is not None and browser_config.enabled:
        try:
            browser_tools = _build_browser_tools(browser_config, policy)
            tools.extend(browser_tools)
        except Exception as exc:
            logger.warning("Failed to initialize browser tools: %s", exc)

    return tools
