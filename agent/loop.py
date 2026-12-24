# agent/loop.py
import asyncio
import logging
import os
import time
from itertools import count
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, Callable, Awaitable, TYPE_CHECKING

from agent.approval import (
    ApprovalDecisionStatus,
    ApprovalHandler,
    ApprovalResponse,
    FailClosedApprovalHandler,
    build_approval_request,
    redact_value,
)
from agent.question import QuestionHandler
from agent.message import (
    SYNTHETIC_TOOL_RESULT_PREFIX,
    Message,
    RepairReport,
    extract_text,
    repair_tool_call_pairing,
    system_message,
    tool_result_message,
)
from agent.result import RunResult, StopReason, ToolCallMade
from agent.artifact_store import AgentArtifactStore, new_key
from agent.tools.base import ToolCall, ToolResult
from agent.llm import HTTP_BODY_ATTRIBUTE, LLMResponse, ToolCallDelta, CachePlan
from agent.hooks.manager import HookManager
from agent.tools.registry import ToolRegistry
from agent.context import BuildContext, ContextBuilder
from agent.context.workflow_asset_source import WorkflowAssetIndexSource
from agent.context.sources import (
    AsterMdSource,
    MemoryIndexSource,
    PlanModeSource,
    PlanningStateSource,
    SkillActiveSource,
    SkillIndexSource,
    SystemPromptSource,
    TodoSource,
)
from agent.memory.manager import MemoryManager
from agent.memory.persistent import PersistentMemory
from agent.memory.tool_result_policy import (
    MAX_BYTES as MAX_RESULT_BYTES,
    make_preview,
    value_bytes,
)
from agent.observability import ErrorCategory, ErrorClassifier, exception_error_type, resolve_phase
from agent.planning import PlanStatus, PlanningManager
from agent.subagent.context import current_run_id, reset_mode_ceiling, set_mode_ceiling
from agent.subagent.manager import SubAgentManager
from agent.run_config import AgentMode, AgentRunConfig, AgentRuntimeState
from agent.run_identity import new_run_id
from agent.tools.builtin.plan import ExitPlanModeTool, UpdatePlanTool
from agent.tools.builtin.subagents import (
    CancelSubagentRunTool,
    CancelWorkflowTool,
    CreateSubagentTool,
    DeclareWorkflowTool,
    DryRunWorkflowTool,
    GetSubagentRunTool,
    GetWorkflowAssetTool,
    GetWorkflowTool,
    InspectSubagentTranscriptTool,
    ListSubagentsTool,
    ListWorkflowAssetsTool,
    PublishBusMessageTool,
    ReadBusTool,
    ReadWorkflowResultTool,
    ResumeSubagentTool,
    RunSubagentTool,
    RunWorkflowAssetTool,
    RunWorkflowTool,
    SaveWorkflowAssetTool,
    StartWorkflowTool,
)
from agent.tools.builtin.activate_skill import ActivateSkillTool
from agent.tools.builtin.tasks import TaskOutputTool, TaskStopTool
from agent.tools.builtin.todo import TodoWriteTool
from agent.hooks.builtin.retry import RetryHook
from agent.planning import PlanItem
from agent.skills.runtime import SkillRuntime
from agent.tool_result_display import ToolResultDisplayConfig, summarize_tool_result
from agent.background import BackgroundTaskManager, current_tool_call_id
from agent.sandbox_events import reset_sandbox_sink, set_sandbox_sink
from agent.trace_recorder import TraceRecorderSandboxSink
from agent.session import CURRENT_SCHEMA_VERSION, SessionSnapshot, SessionStore

if TYPE_CHECKING:
    from agent.cost_tracker import CostLedger
    from agent.llm import LLM
    from agent.mcp.manager import McpManager
    from agent.trace_recorder import TraceRecorder

logger = logging.getLogger("asterwynd.loop")


def _default_ledger_path() -> str:
    """Default cost ledger path (first batch: hardcoded, configurable later)."""
    base = Path.home() / ".asterwynd"
    return str(base / "ledger.jsonl")

# Core stable tool set for the prefix-cache stable layer (design Decision 4).
# These tools are always injected (selector ON) and sort first; their schemas
# are byte-stable so the tools segment stays cacheable.
CORE_STABLE_TOOL_NAMES = (
    "Read", "Edit", "Write", "Bash", "Glob", "Grep", "InspectGitDiff",
)

#: ``tool_pairing_repaired`` observability bounds (issue #304).
PAIRING_EVENT_MAX_IDS = 20
PAIRING_EVENT_ID_LIMIT = 128


def _text_prefix_guess(result_text: str) -> bool:
    """Legacy text-prefix status guess — only used when no structured
    error_type signal exists (untagged tools, design Decision 6 fallback)."""
    return (
        result_text.startswith("[Error")
        or result_text.startswith("Error")
        or result_text.startswith("[Permission denied")
        or result_text.startswith("[MCP tool error")
    )


def _llm_exception_error_type(exc: Exception) -> str:
    """Classify an LLM call failure for the ``llm_error`` trace event.

    Connection/timeout failures are network_timeout (aligns with
    ErrorClassifier); everything else (API/auth/unknown) is model_error.
    """
    if isinstance(exc, (asyncio.TimeoutError, ConnectionError, TimeoutError)):
        return "network_timeout"
    return "model_error"


class SingleAttemptRetry:
    """Bound-loop replacement for RetryHook: one attempt, no backoff sleeps."""

    async def execute_with_retry(self, tool_call: ToolCall, execute_fn):
        try:
            return await execute_fn(tool_call)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(
                text=f"[Error: {exc}]",
                error_type=exception_error_type(exc),
            )

    async def before_tool_execute(self, tool_call: ToolCall) -> None: pass
    async def after_tool_execute(self, tool_call, result, error_type=None) -> None: pass


class AgentLoop:
    def __init__(
        self,
        llm: "LLM",
        tool_registry: ToolRegistry,
        hooks: Optional[HookManager] = None,
        memory: Optional[MemoryManager] = None,
        persistent_memory: PersistentMemory | None = None,
        planning_manager: Optional[PlanningManager] = None,
        subagent_manager: Optional[SubAgentManager] = None,
        expose_subagent_tools: bool = False,
        unregistered_subagent_tools: tuple[str, ...] = (),
        max_iterations: int | None = None,
        run_config: AgentRunConfig | None = None,
        tool_result_display: ToolResultDisplayConfig | None = None,
        skill_runtime: SkillRuntime | None = None,
        approval_handler: ApprovalHandler | None = None,
        question_handler: "QuestionHandler | None" = None,
        mcp_manager: "McpManager | None" = None,
        background_manager: BackgroundTaskManager | None = None,
        session_store: SessionStore | None = None,
        context_builder: ContextBuilder | None = None,
        cost_ledger: "CostLedger | None" = None,
        ledger_tool_name: str | None = None,
        include_workflow_asset_index: bool = True,
        artifact_scope_is_run: bool = False,
        expose_question_tool: bool = True,
        session_kind: str = "chat",
        runtime_tool_defaults: bool = True,
        inbox_drainer: Optional[Callable[[], list]] = None,
        manage_subagent_llm: bool = True,
        restricted: bool = False,
        enable_tool_retry: bool = True,
    ):
        self.llm = llm
        self.restricted = bool(restricted)
        self.manage_subagent_llm = bool(manage_subagent_llm)
        self.tool_registry = tool_registry
        self.cost_ledger = cost_ledger
        self.ledger_tool_name = ledger_tool_name
        self.hooks = hooks or HookManager()
        self.memory = memory or MemoryManager(llm=llm, cost_ledger=cost_ledger)
        if cost_ledger is not None:
            self.memory.cost_ledger = cost_ledger
        self.persistent_memory = persistent_memory
        self._planning = planning_manager or PlanningManager()
        self.subagent_manager = subagent_manager or SubAgentManager()
        if self.manage_subagent_llm:
            self.subagent_manager.configure_runtime(llm=llm)
        # 默认 SubAgentManager 与 root loop 共享同一个成本账本（显式注入的
        # manager 若自带账本则尊重其配置，不覆盖）。
        if (
            cost_ledger is not None
            and getattr(self.subagent_manager, "cost_ledger", None) is None
        ):
            self.subagent_manager.cost_ledger = cost_ledger
        self.max_iterations = max_iterations
        self.run_config = run_config or AgentRunConfig()
        policy_state = getattr(self.tool_registry.mode_policy, "runtime_state", None)
        self.runtime_state = policy_state or AgentRuntimeState(self.run_config.mode)
        self.tool_registry.mode_policy.runtime_state = self.runtime_state
        if self.restricted:
            if self.runtime_state.current_mode is not AgentMode.READ_ONLY:
                raise ValueError("restricted loop must start in read_only mode")
            if self.tool_registry.mode_policy.mode is not AgentMode.READ_ONLY:
                raise ValueError("restricted loop mode policy must be read_only")
        self.tool_result_display = tool_result_display or ToolResultDisplayConfig()
        self.skill_runtime = skill_runtime
        # Whether this loop injects the workflow-asset index (Q9: root only).
        # A construction-time fact, deliberately not inferred from spawn depth.
        self.include_workflow_asset_index = include_workflow_asset_index
        # 交互式提问工具的开关（change ``web-agent-group-chat`` Decision 9）：
        # 群内会话（``kind: room_member``）不暴露 ask 类工具——群聊轮次可能无人
        # 值守，弹出提问卡片会阻塞到超时。人设单聊与普通会话保持暴露。
        self.expose_question_tool = expose_question_tool
        # 会话种类，写进 ``SessionSnapshot.kind``（Decision 8）。
        self.session_kind = session_kind
        # 是否自动注册运行时附加工具（TodoWrite/Plan/Subagent/Question 等）。
        # Router（Supervisor S2）的 9 工具白名单必须保持精确，故传 False；
        # 默认 True 保持所有既有构造点行为不变。
        self.runtime_tool_defaults = (
            False if self.restricted else runtime_tool_defaults
        )
        # Worker inbox 注入源（Supervisor S2）：仅允许在每轮 iteration 顶部调用，
        # 返回带 source 的条目并追加为 role=user 消息；绝不从 on_event 回调注入。
        self.inbox_drainer = inbox_drainer
        # D4 artifact scope identity: a subagent keys by run_id (its session_id is
        # the non-durable subagent_id); a root loop keys by session_id (stable
        # across resume). A construction-time fact — the loop cannot tell root
        # from child by inspecting the run() arguments.
        self.artifact_scope_is_run = artifact_scope_is_run
        if context_builder is not None:
            self.context_builder = context_builder
        else:
            self.context_builder = self._make_default_context_builder()
        self.approval_handler = approval_handler or FailClosedApprovalHandler()
        # The command guard can answer `ask` *during* Bash execution, after the
        # loop's own pre-execution approval has already passed (design D3). Wire
        # the same handler into the tool so those requests reach the user; when
        # no handler is configured the tool fails closed, not open.
        try:
            self.tool_registry.get_tool("Bash").set_approval_cb(self.approval_handler)
        except (KeyError, AttributeError):
            pass
        self._question_handler = question_handler
        self.mcp_manager = mcp_manager
        self.background_manager = background_manager
        self.session_store = session_store
        self._active_on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None
        self._active_trace_recorder: Optional["TraceRecorder"] = None
        self._plan_document: dict | None = None
        #: 工具结果入库的 iteration 标记现由 ``self.memory.tool_result_spiller`` 持有
        #: （change tool-result-spill-module：迭代状态随剪枝算法内聚，loop 经
        #: ``mark`` / ``reset`` 触达，不再内联维护 dict）。
        #: agent 通用 ref store（D4）——``run()`` 期按 session_id/run_id 构造注入，
        #: 构造期拿不到 workspace_root 与 scope id。
        self._artifact_store: "AgentArtifactStore | None" = None
        #: 本 iteration 内经有损有界化的账本（``tool_calls_made``）条目数——错误路径
        #: 与正常路径都经 ``_bound_ledger_result``/``_bound_arguments`` 累加（L3：两路
        #: 都计，事件不欠计）。每个 iteration 顶部归零。
        self._bounded_ledger_count = 0
        self._plan_document_final = False
        self._plan_tools_registered = False
        self._subagent_tools_registered = False
        self._todo_tool_registered = False
        self._bg_tools_registered = False
        self._question_tool_registered = False
        self._execution_todos: list[PlanItem] = []
        self._todo_next_id = 1
        self._iteration = 0
        if self.restricted or not enable_tool_retry:
            self._retry = SingleAttemptRetry()
        else:
            self._retry = RetryHook(max_retries=3, base_delay=1.0)
        self._user_system_prompt = ""
        if self.runtime_tool_defaults:
            if self.runtime_state.current_mode is AgentMode.PLAN:
                self._ensure_plan_tools_registered()
            if expose_subagent_tools:
                self._ensure_subagent_tools_registered(unregistered=unregistered_subagent_tools)
            self._ensure_todo_tool_registered()
            self._ensure_background_task_tools_registered()
            if self.expose_question_tool:
                self._ensure_question_tool_registered()
        if self.skill_runtime is not None:
            self.tool_registry.register(ActivateSkillTool(self.skill_runtime))

    @property
    def planning_state(self) -> dict:
        return self._planning.snapshot()

    @property
    def plan_document(self) -> dict | None:
        return self._plan_document

    @property
    def plan_document_final(self) -> bool:
        return self._plan_document_final

    async def set_mode(
        self,
        mode: str | AgentMode,
        *,
        source: str,
        reason: str | None = None,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
        session_id: str | None = None,
        run_id: str | None = None,
    ) -> dict:
        if self.restricted:
            requested = mode if isinstance(mode, AgentMode) else parse_agent_mode(mode)
            if requested is not AgentMode.READ_ONLY:
                trace_sink = trace_recorder or self._active_trace_recorder
                violation = {
                    "old_mode": self.runtime_state.current_mode.value,
                    "new_mode": requested.value,
                    "source": source,
                    "reason": "restricted loop cannot change mode",
                    "error": "capability_violation",
                }
                if trace_sink:
                    trace_sink.record("capability_violation", **violation)
                event_sink = on_event or self._active_on_event
                if event_sink:
                    try:
                        await event_sink("capability_violation", violation)
                    except Exception:  # noqa: BLE001
                        pass
                raise PermissionError(
                    "capability_violation: restricted loop cannot change mode"
                )
            return self.runtime_state.set_mode(
                AgentMode.READ_ONLY, source=source, reason=reason
            )
        transition = self.runtime_state.set_mode(mode, source=source, reason=reason)
        if self.runtime_state.current_mode is AgentMode.PLAN:
            self._ensure_plan_tools_registered()
        if session_id is not None:
            transition["session_id"] = session_id
        trace_sink = trace_recorder or self._active_trace_recorder
        if trace_sink and trace_sink.session_id is not None and "session_id" not in transition:
            transition["session_id"] = trace_sink.session_id
        if run_id is not None:
            transition["run_id"] = run_id
        elif trace_sink and trace_sink.run_id is not None:
            transition["run_id"] = trace_sink.run_id
        event_sink = on_event or self._active_on_event
        if trace_sink:
            trace_sink.record_mode_changed(transition)
        if event_sink:
            await event_sink("mode_changed", transition)
        return transition

    async def set_plan(
        self,
        contents: list[str],
        *,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
    ) -> dict:
        snapshot = self._planning.set_plan(contents)
        await self._publish_planning_state(snapshot, on_event, trace_recorder)
        return snapshot

    async def update_plan_item(
        self,
        item_id: str,
        status: PlanStatus,
        note: str | None = None,
        *,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
    ) -> dict:
        snapshot = self._planning.update_item(item_id, status, note=note)
        await self._publish_planning_state(snapshot, on_event, trace_recorder)
        return snapshot

    async def update_plan_document(
        self,
        title: str,
        plan_markdown: str,
        steps: list[str],
        *,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
    ) -> dict:
        snapshot = await self.set_plan(
            steps,
            on_event=on_event,
            trace_recorder=trace_recorder,
        )
        document = {
            "title": title,
            "markdown": plan_markdown,
            "steps": [item["content"] for item in snapshot["items"]],
            "planning_state": snapshot,
            "status": "draft",
        }
        self._plan_document = document
        self._plan_document_final = False
        await self._publish_plan_document(
            "plan_document_updated",
            document,
            on_event,
            trace_recorder,
        )
        return document

    async def submit_plan_document(
        self,
        title: str,
        plan_markdown: str,
        steps: list[str],
        *,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
    ) -> dict:
        snapshot = await self.set_plan(
            steps,
            on_event=on_event,
            trace_recorder=trace_recorder,
        )
        document = {
            "title": title,
            "markdown": plan_markdown,
            "steps": [item["content"] for item in snapshot["items"]],
            "planning_state": snapshot,
            "status": "submitted",
        }
        self._plan_document = document
        self._plan_document_final = True
        await self._publish_plan_document(
            "plan_document_submitted",
            document,
            on_event,
            trace_recorder,
        )
        return document

    async def _publish_planning_state(
        self,
        snapshot: dict,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
    ) -> None:
        trace_sink = trace_recorder or self._active_trace_recorder
        event_sink = on_event or self._active_on_event
        if trace_sink:
            trace_sink.record_planning_state(snapshot)
        if event_sink:
            await event_sink("planning_state_updated", snapshot)

    async def _publish_plan_document(
        self,
        event_type: str,
        document: dict,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
    ) -> None:
        trace_sink = trace_recorder or self._active_trace_recorder
        event_sink = on_event or self._active_on_event
        if trace_sink:
            trace_sink.record_plan_document(event_type, document)
        if event_sink:
            await event_sink(event_type, document)

    def _ensure_question_tool_registered(self) -> None:
        if self._question_tool_registered:
            return
        from agent.tools.builtin.ask_user import AskUserQuestionTool
        self.tool_registry.register(AskUserQuestionTool(self._question_handler))
        self._question_tool_registered = True

    def _ensure_plan_tools_registered(self) -> None:
        if self._plan_tools_registered:
            return
        self.tool_registry.register(UpdatePlanTool(self.update_plan_document))
        self.tool_registry.register(ExitPlanModeTool(self.submit_plan_document))
        self._plan_tools_registered = True

    def _ensure_subagent_tools_registered(
        self,
        *,
        unregistered: tuple[str, ...] = (),
    ) -> None:
        """Register the subagent tool set, minus an explicit deny list.

        ``unregistered`` withdraws individual tools (change
        ``subagent-concurrency-queue``, decision D4: a child at ``max_depth``
        loses the spawn-class tools but keeps the read/cancel/bus tools), as
        opposed to ``expose_subagent_tools=False``, which withdraws the whole
        set.
        """
        if self._subagent_tools_registered:
            return
        tools = [
            CreateSubagentTool(self.subagent_manager),
            RunSubagentTool(self.subagent_manager),
            ListSubagentsTool(self.subagent_manager),
            GetSubagentRunTool(self.subagent_manager),
            CancelSubagentRunTool(self.subagent_manager),
            InspectSubagentTranscriptTool(self.subagent_manager),
            PublishBusMessageTool(self.subagent_manager),
            ReadBusTool(self.subagent_manager),
            ResumeSubagentTool(self.subagent_manager),
            # Workflow DSL entry points (change ``workflow-dsl-scheduler``).
            # ``StartWorkflow``/``RunWorkflow`` are also in ``SPAWN_TOOL_NAMES``
            # so a depth-capped child cannot raise a whole graph past the gate.
            DeclareWorkflowTool(self.subagent_manager),
            # ``DryRunWorkflow`` simulates a spec without spawning anything, so it
            # sits in the same tier as DeclareWorkflow: available at max depth, and
            # deliberately NOT in ``SPAWN_TOOL_NAMES`` (change ``workflow-dry-run``).
            DryRunWorkflowTool(self.subagent_manager),
            StartWorkflowTool(self.subagent_manager),
            GetWorkflowTool(self.subagent_manager),
            CancelWorkflowTool(self.subagent_manager),
            RunWorkflowTool(self.subagent_manager),
            # Q1: the read channel for result_ref artifacts. Read-only and not a
            # spawn entry point, so it stays available at max depth.
            ReadWorkflowResultTool(self.subagent_manager),
            # Workflow asset layer (change ``workflow-asset-persistence``).
            # ``RunWorkflowAsset`` is in ``SPAWN_TOOL_NAMES``; the other three
            # are not (they neither start a graph nor spend concurrency).
            SaveWorkflowAssetTool(self.subagent_manager),
            ListWorkflowAssetsTool(self.subagent_manager),
            GetWorkflowAssetTool(self.subagent_manager),
            RunWorkflowAssetTool(self.subagent_manager),
        ]
        withdrawn = set(unregistered)
        for tool in tools:
            if tool.name in withdrawn:
                continue
            self.tool_registry.register(tool)
        self._subagent_tools_registered = True

    def _ensure_todo_tool_registered(self) -> None:
        if self._todo_tool_registered:
            return
        self.tool_registry.register(TodoWriteTool(
            create_cb=self._todo_create,
            update_cb=self._todo_update,
            list_cb=self._todo_list,
        ))
        self._todo_tool_registered = True

    def _todo_create(self, content: str) -> PlanItem:
        item = PlanItem(id=self._new_todo_id(), content=content, status="pending")
        self._execution_todos.append(item)
        return item

    def _todo_update(self, item_id: str, status: str, note: str | None) -> PlanItem:
        for item in self._execution_todos:
            if item.id == item_id:
                item.status = status  # type: ignore[assignment]
                item.note = note
                return item
        raise ValueError(f"unknown todo item: {item_id}")

    def _todo_list(self, status_filter: str | None) -> list[PlanItem]:
        if status_filter is None:
            return list(self._execution_todos)
        return [item for item in self._execution_todos if item.status == status_filter]

    def _new_todo_id(self) -> str:
        item_id = f"todo-{self._todo_next_id}"
        self._todo_next_id += 1
        return item_id

    def _sync_todo_next_id(self) -> None:
        max_id = 0
        for item in self._execution_todos:
            if item.id.startswith("todo-"):
                try:
                    n = int(item.id.split("-", 1)[1])
                    if n > max_id:
                        max_id = n
                except ValueError:
                    pass
        self._todo_next_id = max_id + 1

    def _ensure_background_task_tools_registered(self) -> None:
        if self._bg_tools_registered:
            return
        if self.background_manager is None:
            return
        self.tool_registry.register(TaskOutputTool(
            get_task_cb=self._get_task_output,
        ))
        self.tool_registry.register(TaskStopTool(
            stop_task_cb=self._stop_task,
        ))
        try:
            bash_tool = self.tool_registry.get_tool("Bash")
            bash_tool.set_run_in_background_cb(self._run_in_background)
        except KeyError:
            pass
        self._bg_tools_registered = True

    async def _get_task_output(self, task_id: str, block: bool, timeout: float) -> str:
        entry = self.background_manager.get_task_output(task_id)
        if entry is None:
            return f"Error: Unknown task {task_id}"

        if not block or entry["status"] != "running":
            return self._format_task_output(task_id, entry)

        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            await asyncio.sleep(0.1)
            entry = self.background_manager.get_task_output(task_id)
            if entry is None or entry["status"] != "running":
                return self._format_task_output(task_id, entry)
            if asyncio.get_event_loop().time() >= deadline:
                return f"[Task {task_id} timeout] {self._format_task_output(task_id, entry)}"

    async def _stop_task(self, task_id: str) -> str:
        result = await self.background_manager.stop(task_id)
        if isinstance(result, dict):
            task_status = result.get(task_id, result)
            if isinstance(task_status, dict):
                return (
                    f"[Task {task_id} stopped]\n"
                    f"status: {task_status.get('status', 'unknown')}\n"
                    f"stdout: {task_status.get('stdout', '')}"
                )
        return str(result)

    async def _run_in_background(self, cmd: str, cwd: str, timeout: float | None, tool_call_id: str) -> str:
        return await self.background_manager.start(
            cmd=cmd,
            tool_call_id=tool_call_id,
            cwd=cwd,
            timeout=timeout,
        )

    @staticmethod
    def _format_task_output(task_id: str, entry: dict) -> str:
        return (
            f"[Task {task_id}]\n"
            f"status: {entry['status']}\n"
            f"exit_code: {entry.get('exit_code')}\n"
            f"stdout: {entry.get('stdout', '')}"
        )

    @property
    def execution_todos(self) -> list[PlanItem]:
        return list(self._execution_todos)

    def _todo_snapshot(self) -> dict:
        items = [item.to_dict() for item in self._execution_todos]
        return {
            "items": items,
            "count": len(items),
        }

    async def run(
        self,
        messages: list[Message],
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
        session_id: str | None = None,
        run_id: str | None = None,
        resume_snapshot: SessionSnapshot | None = None,
        budget_reservation=None,
    ) -> RunResult:
        resolved_run_id = run_id or new_run_id()
        owned_reservation = budget_reservation
        if trace_recorder:
            trace_recorder.set_run_identity(
                session_id=session_id,
                run_id=resolved_run_id,
            )
        # D4 scope identity: root agent keys by session_id (stable across resume),
        # subagent by run_id (subagent_id is a non-durable process-local id). The
        # store is built here because neither workspace_root nor the scope id is
        # known at construction time (D1). A root run without session_id keeps no
        # store ⇒ spill degrades to an honest [truncated] marker (D8), never a
        # dangling ref.
        self._artifact_store = self._make_artifact_store(session_id, resolved_run_id)
        # Historical tool results already in `messages` (preloaded by the caller,
        # or a resume rebuild inside `_run`) are pre-marked consumed. The reset
        # here covers the preloaded case; `_run` re-runs it after the resume
        # rebuild — see `ToolResultSpiller.reset` (M2).
        self.memory.tool_result_spiller.reset(messages)
        previous_on_event = self._active_on_event
        previous_trace_recorder = self._active_trace_recorder
        # Mount A (change fix-issue-255-mode-ceiling): snapshot this run's mode
        # ceiling so the whole run has one consistent capability bound, and every
        # nested spawn inherits it. Restore via ``reset(token)`` — NOT a plain
        # ``set(previous)`` (issue #261). A subagent run is an independent Task;
        # when such a task is abandoned and later finalised by GC (its event loop
        # already closed), ``GeneratorExit`` unwinds every nested ``finally`` —
        # including this restore — in whatever Context is *currently running*.
        # A plain ``set`` would then clobber a *later* run's live ceiling with a
        # stale value, silently widening that run's capability bound. ``reset``
        # names the Context it was created in and raises ``ValueError`` when that
        # differs, so the cross-context teardown becomes a no-op instead of a
        # write into the wrong context (the ``except`` below).
        ceiling_token = set_mode_ceiling(self.runtime_state.current_mode)
        self._active_on_event = on_event
        self._active_trace_recorder = trace_recorder
        # Mount A's sibling (issue #264): the sandbox sink is installed under
        # the same token discipline as the mode ceiling above, and for the same
        # reason — it lives in the same ``finally`` and is unwound by the same
        # abandoned-Task teardown. The ``set`` is gated on ``trace_recorder``
        # while the restore is not, so the token starts as ``None`` and only a
        # run that actually installed a sink will reset one. That gating also
        # drops the old unconditional ``set(previous)`` on recorder-less runs:
        # a self-write in-context was harmless, but cross-context it re-planted
        # a stale sink into a live run.
        sink_token = None
        if trace_recorder:
            # Sandbox backends/tools emit into the run's trace via the
            # contextvar sink; restore via ``reset(token)`` so nested subagent
            # runs and recorder-less runs do not cross-talk.
            sink_token = set_sandbox_sink(TraceRecorderSandboxSink(trace_recorder))
        try:
            # Pre-dispatch budget estimate + reserve happens before ``_run``
            # emits ``run_started`` / calls the provider.  A caller (Web run,
            # subagent dispatch, workflow node) may pass an already-reserved
            # token; the first LLM call reuses/tops it up and releases it.
            if owned_reservation is None:
                owned_reservation = await self.reserve_run_budget(
                    messages,
                    resume_snapshot=resume_snapshot,
                    label=f"agent_run:{self.runtime_state.current_mode.value}",
                )
            return await self._run(
                messages,
                on_event,
                trace_recorder,
                session_id=session_id,
                run_id=resolved_run_id,
                resume_snapshot=resume_snapshot,
                budget_reservation=owned_reservation,
            )
        finally:
            self._release_budget_reservation(owned_reservation)
            # Best-effort: cancellation/exception unwinding still executes this
            # finally. Repair before cleanup/save so a cancelled mid-tool run
            # persists a paired chain. Sync on purpose: awaiting here could be
            # cancelled again; do not emit a Web event from this path.
            try:
                self._apply_pairing_repair(
                    messages, source="finally", trace_recorder=trace_recorder,
                )
            except Exception:  # noqa: BLE001 - 不得掩盖原始取消/异常
                logger.warning("Failed to repair tool-call pairing in finally", exc_info=True)
            if self.background_manager is not None:
                self.background_manager.cleanup()
            if self.session_store is not None and session_id:
                try:
                    self._save_session(messages, session_id, resolved_run_id, resume_snapshot)
                except Exception:
                    logger.warning("Failed to save session", exc_info=True)
            self._active_on_event = previous_on_event
            self._active_trace_recorder = previous_trace_recorder
            if sink_token is not None:
                try:
                    reset_sandbox_sink(sink_token)
                except ValueError:
                    # Same cross-context teardown as the ceiling below: the
                    # token belongs to the abandoned Task's dead Context, so
                    # resetting it here would rewrite the *live* run's sandbox
                    # event ownership (issue #264). A token is consumed at most
                    # once per run, so the only reachable ``ValueError`` is this
                    # one; a reused token raises ``RuntimeError`` and stays loud.
                    pass
            try:
                reset_mode_ceiling(ceiling_token)
            except ValueError:
                # The token belongs to a different Context: this ``finally`` ran
                # in an out-of-band teardown (an abandoned Task finalised by GC
                # after its loop closed, issue #261). The ceiling it would restore
                # died with that Task's Context; touching the *live* Context here
                # would clobber a later run's bound, so skip.
                pass
            if self.cost_ledger is not None:
                # 只写显式配置了 ledger_path 的账本（CLI/Web 默认注入
                # ~/.asterwynd/ledger.jsonl）。ephemeral / benchmark / 测试用的
                # ``CostLedger()`` 没有路径，绝不能经此处回落到真实 home ledger
                # 污染用户日预算。
                ledger_path = getattr(self.cost_ledger, "ledger_path", None)
                if ledger_path:
                    try:
                        self.cost_ledger.flush(ledger_path)
                    except Exception:
                        logger.warning("Failed to flush cost ledger", exc_info=True)

    async def _run(
        self,
        messages: list[Message],
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
        session_id: str | None = None,
        run_id: str | None = None,
        resume_snapshot: SessionSnapshot | None = None,
        budget_reservation=None,
    ) -> RunResult:
        tool_calls_made: list[ToolCallMade] = []
        token_counters: dict[str, int] = {
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_creation": 0,
        }
        start_iteration = 0

        if resume_snapshot is not None:
            current_system = [m for m in messages if m.role == "system"]
            new_user_input = [m for m in messages if m.role != "system"]

            # ADV-8/ADV-D2: restore ALL synchronous snapshot state before the
            # first await. If set_mode() is cancelled mid-await, run()'s finally
            # must still see the full history and restored plan/skills/prompt;
            # otherwise it would save truncated/unrestored state over the old
            # snapshot.
            self._execution_todos = list(resume_snapshot.todos)
            self._sync_todo_next_id()
            if self.skill_runtime is not None and resume_snapshot.active_skills:
                self.skill_runtime.restore_skills(resume_snapshot.active_skills)
            if resume_snapshot.user_system_prompt:
                self._user_system_prompt = resume_snapshot.user_system_prompt

            conversation = [m for m in resume_snapshot.messages if m.role != "system"]
            messages.clear()
            messages.extend(current_system)
            messages.extend(conversation)
            messages.append(Message(role="user", content="[Session resumed. Continuing from where we left off.]"))
            messages.extend(new_user_input)
            # M2: the resume rebuild populated `messages` with the reloaded
            # history, whose tool results carry no in-run marker. Re-mark them
            # consumed (the earlier reset ran before this rebuild).
            self.memory.tool_result_spiller.reset(messages)
            start_iteration = 0

            if resume_snapshot.mode != self.runtime_state.current_mode:
                await self.set_mode(resume_snapshot.mode, source="resume")
                # Re-snapshot the ceiling to the restored mode (mount A): the
                # bound installed in ``run`` predates this resume restoration.
                set_mode_ceiling(self.runtime_state.current_mode)

            mode = self.runtime_state.current_mode.value
            logger.info(
                "Agent run resumed mode=%s session_id=%s run_id=%s",
                mode,
                session_id or "",
                run_id or "",
            )
        else:
            mode = self.runtime_state.current_mode.value
            if self.skill_runtime is not None:
                self.skill_runtime.begin_run(self._last_user_content(messages))

            logger.info(
                "Agent run started mode=%s session_id=%s run_id=%s",
                mode,
                session_id or "",
                run_id or "",
            )
            await self.hooks.on_run_started(AgentRunConfig(mode=self.runtime_state.current_mode))
            if trace_recorder:
                trace_recorder.record_run_started(mode)
            if on_event:
                event_data = {"mode": mode, "run_id": run_id}
                if session_id is not None:
                    event_data["session_id"] = session_id
                await on_event("run_started", event_data)

        repair_source = "resume" if resume_snapshot is not None else "run"
        repair_report = self._apply_pairing_repair(
            messages, source=repair_source, trace_recorder=trace_recorder,
        )
        await self._emit_pairing_repair_event(
            repair_report, source=repair_source, on_event=on_event,
        )

        iterations = (
            count(start_iteration)
            if self.max_iterations is None
            else range(start_iteration, self.max_iterations)
        )
        for iteration in iterations:
            self._iteration = iteration
            self._bounded_ledger_count = 0

            if self.background_manager is not None:
                completed = self.background_manager.check_completed()
                for task in completed:
                    observation = (
                        f"[Background task {task['task_id']} completed]\n"
                        f"Command: {task['command']}\n"
                        f"Status: {task['status']}\n"
                        f"Exit code: {task['exit_code']}\n"
                        f"Output:\n{task['stdout']}"
                    )
                    if task.get("output_truncated"):
                        observation += "\n[output truncated]"
                    messages.append(Message(role="user", content=observation))

            # Worker inbox drain（Supervisor S2）：与 background 注入同址，只在
            # iteration 顶部追加 role=user 的带 source 消息；此处上一轮 tool_calls
            # 已全部配对，禁止在 on_event 回调里注入（会破坏 tool_call 配对）。
            if self.inbox_drainer is not None:
                injected_trace: list[dict] = []
                for item in self.inbox_drainer() or ():
                    if isinstance(item, Message):
                        if item.role == "user":
                            messages.append(item)
                            injected_trace.append(
                                {"content": extract_text(item.content)[:4000], "source": item.source}
                            )
                        continue
                    if isinstance(item, dict):
                        content = item.get("content", "")
                        source = item.get("source") or "inbox"
                    else:
                        content = getattr(item, "content", "")
                        source = getattr(item, "source", None) or "inbox"
                    if not content:
                        continue
                    messages.append(
                        Message(role="user", content=content, source=str(source))
                    )
                    injected_trace.append(
                        {"content": str(content)[:4000], "source": str(source)}
                    )
                if injected_trace and trace_recorder is not None:
                    trace_recorder.record("inbox_injection", items=injected_trace)

            tool_schemas = self._select_tool_schemas(messages)

            contextualized = await self._messages_with_run_context(messages)
            await self.hooks.before_iteration(iteration, contextualized)
            # 预算 preflight 在真正调用 provider 之前（change supervisor-s1-cost-gates）：
            # - workflow 四维预算已超限则不再发起下一次 LLM 调用；
            # - 全局 USD 日预算按 prompt 估算先预扣（reserve），调用后按实际 usage 记账，
            #   finally 释放预扣（成功/异常/Cancelled 都不泄漏预扣额）。
            existing_reservation = budget_reservation
            budget_reservation = None
            try:
                budget_reservation = self._preflight_budget_before_llm(
                    contextualized,
                    tool_schemas if tool_schemas else None,
                    existing=existing_reservation,
                )
            except BaseException:
                self._release_budget_reservation(existing_reservation)
                raise
            try:
                response, streamed = await self._call_llm(
                    messages=contextualized,
                    tools=tool_schemas if tool_schemas else None,
                    on_event=on_event,
                )
                await self.hooks.after_llm_call(response)
                if response.usage:
                    token_counters["input"] += response.usage.input_tokens
                    token_counters["output"] += response.usage.output_tokens
                    token_counters["cache_read"] += response.usage.cache_read_input_tokens
                    token_counters["cache_creation"] += response.usage.cache_creation_input_tokens
                    self._record_llm_cost(session_id, response)
                elif self.restricted:
                    self._record_missing_llm_usage(session_id)
            finally:
                self._release_budget_reservation(budget_reservation)
                budget_reservation = None
            if trace_recorder:
                trace_recorder.record_iteration(
                    iteration,
                    assistant_preview=response.content or "",
                    tool_calls=[
                        self._observed_tool_call_delta(tc)
                        for tc in response.tool_calls
                    ],
                    input_tokens=response.usage.input_tokens if response.usage else None,
                    output_tokens=response.usage.output_tokens if response.usage else None,
                    model=getattr(self.llm, "model", None),
                    finish_reason=response.stop_reason,
                )

            if on_event:
                llm_event = {
                    "content": response.content,
                    "stop_reason": response.stop_reason,
                    "tool_calls": [
                        self._observed_tool_call_delta(tc)
                        for tc in response.tool_calls
                    ],
                }
                if streamed:
                    llm_event["streamed"] = True
                await on_event("llm_response", llm_event)

            if not response.tool_calls:
                # Bug 2: LLM 被 max_tokens 截断时，追加续接消息并继续迭代
                if response.stop_reason == "max_tokens":
                    if response.content:
                        messages.append(Message(role="assistant", content=response.content))
                    messages.append(Message(role="user", content="Please continue from where you left off."))
                    continue

                await self.hooks.on_completion(RunResult(
                    content=response.content or "",
                    stop_reason=StopReason.END_TURN,
                    tool_calls_made=tool_calls_made,
                    total_tokens=token_counters["input"] + token_counters["output"],
                    input_tokens=token_counters["input"],
                    output_tokens=token_counters["output"],
                    cache_read_input_tokens=token_counters["cache_read"],
                    cache_creation_input_tokens=token_counters["cache_creation"],
                ))
                if on_event:
                    await on_event("done", {
                        "content": response.content or "",
                        "stop_reason": "end_turn",
                    })
                messages.append(Message(role="assistant", content=response.content or "", reasoning=list(response.reasoning)))
                self._flush_tool_quality()
                return RunResult(
                    content=response.content or "",
                    stop_reason=StopReason.END_TURN,
                    tool_calls_made=tool_calls_made,
                    total_tokens=token_counters["input"] + token_counters["output"],
                    input_tokens=token_counters["input"],
                    output_tokens=token_counters["output"],
                    cache_read_input_tokens=token_counters["cache_read"],
                    cache_creation_input_tokens=token_counters["cache_creation"],
                )

            # Bug 3: assistant 消息只追加一次（移到 for 循环之外）
            messages.append(Message(role="assistant", content=response.content or "", tool_calls=list(response.tool_calls), reasoning=list(response.reasoning)))

            # Phase 1: Pre-process tool calls (parse, validate, approve)
            pending: list[dict] = []
            for delta in response.tool_calls:
                try:
                    arguments = self._parse_arguments(delta.arguments)
                except ValueError as e:
                    tool_call = ToolCall(id=delta.id, name=delta.name, arguments={})
                    logger.error(f"[AgentLoop] invalid arguments for tool {delta.name}: {e}")
                    await self.hooks.on_error(e)
                    result = f"[Error: {e}]"
                    if trace_recorder:
                        trace_recorder.record_tool_call(tool_call.name, tool_call.arguments)
                        trace_recorder.record_tool_result(
                            tool_call.name,
                            "error",
                            0,
                            result,
                            error_type="parse_error",
                        )
                    if on_event:
                        await on_event("tool_call", {
                            "name": tool_call.name,
                            "arguments": tool_call.arguments,
                        })
                        # D12: no full text on the event — carry the stable
                        # ``tool_call_id`` so the Web Expand button can fetch the
                        # full result on demand (GET .../tool-result/<id>).
                        await on_event("tool_result", {
                            "name": tool_call.name,
                            "tool_call_id": tool_call.id,
                            "display": summarize_tool_result(
                                tool_call.name,
                                result,
                                self.tool_result_display,
                            ).to_dict(),
                        })
                    messages.append(tool_result_message(tool_call.id, result))
                    self.memory.tool_result_spiller.mark(tool_call.id, self._iteration)
                    tool_calls_made.append(ToolCallMade(
                        name=tool_call.name,
                        arguments=self._bound_arguments(tool_call.arguments),
                        result=self._bound_ledger_result(result),
                    ))
                    continue

                tool_call = ToolCall(
                    id=delta.id,
                    name=delta.name,
                    arguments=arguments,
                )

                try:
                    tool = self.tool_registry.get_tool(tool_call.name)
                except KeyError:
                    logger.error(f"[AgentLoop] unknown tool: {tool_call.name}")
                    # Add as pre-denied entry — post-processing handles all side effects in order
                    pending.append({
                        "tool_call": tool_call,
                        "observed_tool_call": tool_call,
                        "tool": None,
                        "approval_granted": False,
                        "approval_request_data": None,
                        "pre_denied_result": f"[Error: unknown tool '{tool_call.name}']",
                        "error_type": "unknown_tool",
                        "decision": None,
                    })
                    continue

                decision = self.tool_registry.mode_policy.decide_tool(tool)
                observed_tool_call = tool_call
                approval_granted = False
                approval_request_data: dict | None = None
                pre_denied_result: str | None = None
                pre_denied_error_type: str | None = None
                if decision.requires_approval:
                    approval_request = build_approval_request(
                        tool_call_id=tool_call.id,
                        arguments=tool_call.arguments,
                        decision=decision,
                        mode=self.runtime_state.current_mode,
                        session_id=session_id,
                        run_id=run_id,
                    )
                    approval_request_data = approval_request.to_event_data()
                    observed_tool_call = ToolCall(
                        id=tool_call.id,
                        name=tool_call.name,
                        arguments=approval_request.redacted_args,
                    )
                    if trace_recorder:
                        trace_recorder.record_approval_request(approval_request_data)
                    if on_event:
                        await on_event("approval_request", approval_request_data)
                    try:
                        approval_response = await self.approval_handler.request_approval(
                            approval_request
                        )
                    except Exception as exc:
                        logger.exception("Approval handler failed")
                        approval_response = ApprovalResponse(
                            approval_id=approval_request.approval_id,
                            status=ApprovalDecisionStatus.UNAVAILABLE,
                            reason=f"{type(exc).__name__}: {exc}",
                        )
                    approval_granted = approval_response.approved
                    approval_response_data = {
                        "approval_id": approval_response.approval_id,
                        "tool_name": tool_call.name,
                        "status": approval_response.status.value,
                        "reason": approval_response.reason,
                        "session_id": session_id,
                        "run_id": run_id,
                    }
                    if trace_recorder:
                        trace_recorder.record_approval_response(approval_response_data)
                    if on_event:
                        await on_event("approval_response", approval_response_data)
                    if not approval_granted:
                        if approval_response.status is ApprovalDecisionStatus.DENIED:
                            pre_denied_result = (
                                f"[Approval denied: tool {tool_call.name} was not "
                                f"approved in {self.runtime_state.current_mode.value} "
                                f"mode: {approval_response.reason}]"
                            )
                            pre_denied_error_type = "approval_denied"
                        else:
                            pre_denied_result = (
                                f"[Approval unavailable: tool {tool_call.name} requires "
                                f"approval in {self.runtime_state.current_mode.value} "
                                f"mode: {approval_response.reason}]"
                            )
                            pre_denied_error_type = "approval_unavailable"

                pending.append({
                    "tool_call": tool_call,
                    "observed_tool_call": observed_tool_call,
                    "tool": tool,
                    "approval_granted": approval_granted,
                    "approval_request_data": approval_request_data,
                    "pre_denied_result": pre_denied_result,
                    "error_type": pre_denied_error_type,
                    "decision": decision,
                })

            # Phase 2: Execute with grouping
            executed = await self._execute_tool_calls(pending)

            # Phase 3: Post-process results in original order
            for entry in executed:
                tool_call = entry["tool_call"]
                observed_tool_call = entry["observed_tool_call"]
                result = entry["result"]
                duration_ms = entry["duration_ms"]
                approval_request_data = entry.get("approval_request_data")
                tool = entry["tool"]

                result_text = extract_text(result) if not isinstance(result, str) else result
                # Structured error_type from the source (produced-at tagging);
                # when absent, fall back to text-prefix guess + ErrorClassifier
                # for untagged tools (design Decision 6).
                error_type = entry.get("error_type")
                if error_type is not None:
                    status = "error"
                else:
                    status = "error" if _text_prefix_guess(result_text) else "ok"
                    if status == "error":
                        category = ErrorClassifier().classify(text=result_text)
                        if category is not ErrorCategory.UNKNOWN:
                            error_type = category.value
                approval_required = bool(
                    entry.get("decision") is not None
                    and getattr(entry["decision"], "requires_approval", False)
                )
                approval_granted = bool(entry.get("approval_granted"))

                if trace_recorder:
                    trace_recorder.record_tool_call(
                        observed_tool_call.name,
                        observed_tool_call.arguments,
                    )
                    trace_recorder.record_tool_result(
                        tool_call.name,
                        status,
                        duration_ms,
                        result,
                        error_type=error_type,
                        approval_required=approval_required,
                        approval_granted=approval_granted,
                    )
                    if tool_call.name == "Edit" and status == "ok":
                        path = str(tool_call.arguments.get("path", ""))
                        trace_recorder.record_edit(path, status, result)

                # Feed per-tool quality store (batch-2 tasks 4.1): success /
                # duration / approval outcome for the tool-governance scorer.
                quality = self.tool_registry.quality_store
                if quality is not None and tool is not None:
                    quality.record(
                        tool_call.name,
                        success=status == "ok",
                        duration_ms=duration_ms,
                        approval_required=approval_required,
                        approval_granted=approval_granted,
                        executed=entry.get("pre_denied_result") is None,
                    )

                if on_event:
                    await on_event("tool_call", {
                        "name": observed_tool_call.name,
                        "arguments": observed_tool_call.arguments,
                        "approval": approval_request_data,
                    })
                    await on_event("tool_result", {
                        "name": tool_call.name,
                        "tool_call_id": tool_call.id,
                        "display": summarize_tool_result(
                            tool_call.name,
                            result,
                            self.tool_result_display,
                        ).to_dict(),
                        })
                    activation = getattr(tool, "last_activation", None)
                    if activation and getattr(activation, "activated", False):
                        await on_event("skill_activated", {
                            "skill_name": activation.skill_name,
                            "source": activation.source,
                        })
                    if tool_call.name == "TodoWrite" and not (isinstance(result, str) and result.startswith("[Error")):
                        await on_event("todo_updated", self._todo_snapshot())

                messages.append(tool_result_message(tool_call.id, result))
                self.memory.tool_result_spiller.mark(tool_call.id, self._iteration)
                tool_calls_made.append(ToolCallMade(
                    name=tool_call.name,
                    arguments=self._bound_arguments(tool_call.arguments),
                    result=self._bound_ledger_result(result),
                ))

            # D3/D7 order: spill messages → judge hard ceiling → force compact.
            await self._spill_and_prune(
                messages,
                on_event=on_event,
                trace_recorder=trace_recorder,
                bounded_ledger=self._bounded_ledger_count,
            )
            before_msgs = len(messages)
            before_tokens = self.memory.count_tokens(messages)
            compacted = await self.memory.compact_if_needed(messages, iteration=self._iteration)
            if compacted:
                if on_event:
                    await on_event("memory_compaction", {
                        "total_messages": len(messages),
                        "before_messages": before_msgs,
                        "after_messages": len(messages),
                        "before_tokens": before_tokens,
                        "after_tokens": self.memory.count_tokens(messages),
                        "tiers": self.memory.tier_metadata(),
                    })
                if trace_recorder:
                    trace_recorder.record_compaction(
                        before_messages=before_msgs,
                        after_messages=len(messages),
                        before_tokens=before_tokens,
                        after_tokens=self.memory.count_tokens(messages),
                        tiers=self.memory.tier_metadata(),
                    )

        logger.warning(f"[AgentLoop] 达到最大迭代次数 {self.max_iterations}")
        final_content = self._last_assistant_content(messages)
        result = RunResult(
            content=final_content,
            stop_reason=StopReason.MAX_ITERATIONS,
            tool_calls_made=tool_calls_made,
            total_tokens=token_counters["input"] + token_counters["output"],
            input_tokens=token_counters["input"],
            output_tokens=token_counters["output"],
            cache_read_input_tokens=token_counters["cache_read"],
            cache_creation_input_tokens=token_counters["cache_creation"],
        )
        await self.hooks.on_completion(result)
        if on_event:
            await on_event("done", {
                "content": final_content,
                "stop_reason": "max_iterations",
            })
        self._flush_tool_quality()
        return result

    def _flush_tool_quality(self) -> None:
        """Persist per-tool quality windows at run end (batch-2 tasks 4.x)."""
        quality = self.tool_registry.quality_store
        if quality is not None:
            quality.record_run_end()

    def _select_tool_schemas(self, messages: list[Message]) -> list[dict]:
        """Select tool schemas for the LLM injection seam.

        Uses Top-K selection when a selector is configured on the registry;
        otherwise falls back to the full visible schema list (original
        behavior, design Q4 degrade-to-full fallback). The query is built from
        the most recent user message plus recent tool call names (design Q9).

        When a selector exists, the core stable tool set is wired via
        ``set_stable_tools`` so the stable prefix stays byte-identical for the
        prefix cache (design Decision 4; the selector wiring was previously
        inert).
        """
        selector = getattr(self.tool_registry, "_selector", None)
        if selector is None:
            return self.tool_registry.get_all_schemas()
        selector.set_stable_tools(CORE_STABLE_TOOL_NAMES)

        query_parts: list[str] = []
        for msg in reversed(messages):
            if msg.role == "user" and isinstance(msg.content, str):
                query_parts.append(msg.content)
                break
        # Recent tool call names (up to 3) as query hints.
        tool_hints: list[str] = []
        for msg in reversed(messages):
            if msg.role == "assistant" and getattr(msg, "tool_calls", None):
                for tc in msg.tool_calls:
                    name = getattr(tc, "name", None) or getattr(tc, "function", {}).get("name", "")
                    if name:
                        tool_hints.append(name)
                    if len(tool_hints) >= 3:
                        break
            if len(tool_hints) >= 3:
                break
        if tool_hints:
            query_parts.append("recently used: " + ", ".join(tool_hints))
        query = " ".join(query_parts)
        return self.tool_registry.select_schemas(query, k=5)

    async def reserve_run_budget(
        self,
        messages: list[Message],
        *,
        resume_snapshot: SessionSnapshot | None = None,
        label: str = "run",
    ):
        """Pre-dispatch estimate + reserve for one run (before run_started)."""
        ledger = self.cost_ledger
        if ledger is None:
            return None
        if float(getattr(ledger, "daily_usd_limit", 0.0) or 0.0) <= 0:
            return None
        reserver = getattr(ledger, "reserve_daily_usd", None)
        if not callable(reserver):
            return None
        probe_messages = list(messages)
        if resume_snapshot is not None and getattr(resume_snapshot, "messages", None):
            probe_messages = [*resume_snapshot.messages, *probe_messages]
        try:
            contextualized = await self._messages_with_run_context(list(probe_messages))
        except Exception:  # noqa: BLE001 - 估算失败按原始消息估算
            contextualized = probe_messages
        try:
            tool_schemas = self._select_tool_schemas(probe_messages)
        except Exception:  # noqa: BLE001
            tool_schemas = []
        amount = self._estimate_call_reserve_usd(
            contextualized, tool_schemas if tool_schemas else None
        )
        return reserver(amount, label=label)

    def _preflight_run_budget(self) -> None:
        """兼容旧入口：仅检查日预算是否已无余额。"""
        ledger = self.cost_ledger
        if ledger is None:
            return
        checker = getattr(ledger, "check_daily_budget", None)
        if callable(checker):
            checker(label=f"agent_run:{self.runtime_state.current_mode.value}")

    def _preflight_budget_before_llm(self, messages, tools, *, existing=None):
        """在 ``_call_llm`` 之前做预算 preflight 并预扣日预算。

        顺序：先检查 workflow 四维预算（已超限直接抛 ``WorkflowBudgetExceeded``，
        不发起调用），再为全局 USD 日预算按 prompt 估算预扣 ``reserve_daily_usd``；
        日预算不足/超限时在 provider 调用前抛 ``DailyBudgetExceeded``。日预算上限为 0
        （不限）时不预扣、不改变旧行为。
        """
        manager = self.subagent_manager
        if manager is not None:
            checker = getattr(manager, "check_workflow_budget_before_llm", None)
            if callable(checker):
                checker()
        ledger = self.cost_ledger
        if ledger is None:
            return None
        if float(getattr(ledger, "daily_usd_limit", 0.0) or 0.0) <= 0:
            return existing
        reserver = getattr(ledger, "reserve_daily_usd", None)
        if not callable(reserver):
            return existing
        amount = self._estimate_call_reserve_usd(messages, tools)
        label = f"llm_call:{self.runtime_state.current_mode.value}"
        if existing is None:
            return reserver(amount, label=label)
        existing_items = existing if isinstance(existing, (list, tuple)) else [existing]
        active_items: list = []
        covered = 0.0
        for item in existing_items:
            active_amount = self._active_reservation_amount(ledger, item)
            if active_amount > 0:
                active_items.append(item)
                covered += active_amount
            elif item is not None:
                # Released / cross-UTC-day stale token: it cannot cover this
                # call; drop any lingering old-day hold (idempotent no-op if
                # already released) so ownership is not leaked across midnight.
                self._release_budget_reservation(item)
        shortfall = max(amount - covered, 0.0)
        if shortfall > 1e-12 or not active_items:
            active_items.append(
                reserver(shortfall if active_items else amount, label=label)
            )
        return active_items

    @staticmethod
    def _active_reservation_amount(ledger, reservation) -> float:
        """Coverage from ``reservation`` only if it is live for the current UTC day.

        A released/stale token (e.g. after a wait timeout race or a hold made
        on a previous UTC day) has no value; otherwise the loop would skip
        preflight reserve and bypass today's daily cap until midnight reset.
        """
        if reservation is None:
            return 0.0
        if not bool(getattr(reservation, "enforced", True)):
            return 0.0
        amount = float(getattr(reservation, "amount_usd", 0.0) or 0.0)
        if amount <= 0:
            return 0.0
        checker = getattr(ledger, "reservation_active", None)
        if callable(checker):
            try:
                if not checker(reservation):
                    return 0.0
            except Exception:  # noqa: BLE001 - conservative fallback
                return 0.0
        else:
            reservations = getattr(ledger, "_reservations", None)
            if isinstance(reservations, dict):
                rid = getattr(reservation, "reservation_id", None)
                if rid is not None and rid not in reservations:
                    return 0.0
        # Defense-in-depth for ledgers/stubs: even a still-registered token
        # must match the ledger's current UTC day to be usable as coverage.
        res_day = getattr(reservation, "day", None)
        if res_day is not None:
            current_day = None
            day_fn = getattr(ledger, "current_day", None)
            if callable(day_fn):
                try:
                    current_day = day_fn()
                except Exception:  # noqa: BLE001
                    current_day = None
            if current_day is None:
                normalize = getattr(ledger, "_normalize_day", None)
                if callable(normalize):
                    try:
                        current_day = normalize(None)
                    except Exception:  # noqa: BLE001
                        current_day = None
            if current_day is not None and str(res_day) != str(current_day):
                return 0.0
        return amount

    def _estimate_call_reserve_usd(self, messages, tools) -> float:
        """估算一次调用要预扣的 USD：prompt token 成本 + 配置的固定预留额。"""
        from agent.cost_tracker import compute_cost_cached

        try:
            prompt_tokens = self.memory.count_tokens(messages)
        except Exception:  # noqa: BLE001 - 估算失败退化为未计 prompt
            prompt_tokens = 0
        if tools:
            try:
                prompt_tokens += max(1, len(str(tools)) // 4)
            except Exception:  # noqa: BLE001
                pass
        model = str(getattr(self.llm, "model", "unknown") or "unknown")
        output_cap = 0
        if self.restricted:
            output_cap = int(
                getattr(self.llm, "per_call_output_tokens", 0) or 0
            ) or 4096
        estimate = compute_cost_cached(model, prompt_tokens, 0, 0, output_cap).cost
        extra = float(getattr(self.cost_ledger, "reserve_usd_per_call", 0.0) or 0.0)
        return max(estimate, 0.0) + extra

    def _release_budget_reservation(self, reservation) -> None:
        if reservation is None:
            return
        if isinstance(reservation, (list, tuple)):
            for item in reservation:
                self._release_budget_reservation(item)
            return
        ledger = self.cost_ledger
        if ledger is None:
            return
        releaser = getattr(ledger, "release_daily_reservation", None)
        if callable(releaser):
            releaser(reservation)

    def _record_llm_cost(self, session_id: str | None, response: LLMResponse) -> None:
        """记一次 LLM 调用的成本：CostLedger 四维归因 + workflow 四维预算。

        Q6 方案 B（用户确认）：workflow 账本的 token/cost 记账点选**这里**——只有
        这个位置同时拿得到 ``response.usage`` 的 cache 四档与 run 身份 contextvar
        （``SubagentRunUsage`` 无 cache 字段，从 run 终态反算会系统性偏低）。

        归因键的取法是**一次查表**（grill 决策 4）：``session_id`` 就是
        ``session.subagent_id``，``SubagentSessionRecord`` 自带 workflow_id/node_id，
        图距与 edge 从当前 run 记录读（``current_run_id()`` 在执行上下文里可用）。
        根 loop（无 workflow 身份）不记 workflow 预算。
        """
        usage = response.usage
        if usage is None:
            return
        attribution = None
        manager = self.subagent_manager
        if manager is not None:
            try:
                attribution = manager.attribution_for(session_id or "")
            except Exception:  # noqa: BLE001 - 归因是尽力而为的可观测性
                attribution = None
        if self.cost_ledger:
            keys = attribution or {}
            self.cost_ledger.record(
                model=getattr(self.llm, "model", "unknown"),
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                session_id=session_id or "unknown",
                phase=resolve_phase(self.runtime_state.current_mode.value),
                tool_name=self.ledger_tool_name,
                workflow_id=keys.get("workflow_id"),
                node_id=keys.get("node_id"),
                depth=keys.get("graph_distance"),
                edge=keys.get("edge"),
                cache_read_tokens=usage.cache_read_input_tokens,
                cache_write_tokens=usage.cache_creation_input_tokens,
                run_id=keys.get("run_id") or current_run_id(),
                participant_id=keys.get("participant_id"),
            )
        # workflow 级四维度预算（D1）：只在本上下文属于某个 workflow run 时累加。
        if manager is not None:
            try:
                manager.record_workflow_llm_usage(
                    model=getattr(self.llm, "model", "unknown"),
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read_tokens=usage.cache_read_input_tokens,
                    cache_write_tokens=usage.cache_creation_input_tokens,
                )
            except Exception:  # noqa: BLE001 - 预算记账失败不能拖垮 LLM 循环
                pass

    def _record_missing_llm_usage(self, session_id: str | None) -> None:
        """Record an explicit usage_unknown entry when a provider omits usage."""
        ledger = self.cost_ledger
        if ledger is None:
            return
        manager = self.subagent_manager
        attribution = None
        if manager is not None:
            try:
                attribution = manager.attribution_for(session_id or "")
            except Exception:  # noqa: BLE001
                attribution = None
        keys = attribution or {}
        model = str(getattr(self.llm, "model", "unknown") or "unknown")
        self._missing_usage_records = getattr(self, "_missing_usage_records", 0) + 1
        recorder = getattr(ledger, "record", None)
        if callable(recorder):
            recorder(
                model=model,
                input_tokens=0,
                output_tokens=0,
                session_id=session_id or "unknown",
                phase=resolve_phase(self.runtime_state.current_mode.value),
                tool_name=self.ledger_tool_name,
                workflow_id=keys.get("workflow_id"),
                node_id=keys.get("node_id"),
                depth=keys.get("graph_distance"),
                edge=keys.get("edge"),
                run_id=keys.get("run_id") or current_run_id(),
                participant_id=keys.get("participant_id"),
                usage_missing=True,
            )

    async def _call_llm(
        self,
        messages: list[Message],
        tools: Optional[list[dict]] = None,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
    ) -> tuple[LLMResponse, bool]:
        self._apply_cache_plan(messages, tools)
        try:
            if not self._should_stream_llm():
                return await self.llm.chat(
                    messages=messages,
                    tools=tools,
                ), False

            response: LLMResponse | None = None
            content = ""
            stream_chat = getattr(self.llm, "stream_chat")
            async for event in stream_chat(messages=messages, tools=tools):
                if event.type == "reasoning_delta":
                    # 思维链增量走独立事件，前端渲染到折叠区而非正文（issue #256 D5）。
                    reasoning_text = event.content or ""
                    if on_event and event.delta:
                        await on_event("reasoning_delta", {
                            "delta": event.delta,
                            "content": reasoning_text,
                        })
                    continue

                if event.type == "assistant_delta":
                    content = event.content or f"{content}{event.delta}"
                    if on_event and event.delta:
                        await on_event("assistant_delta", {
                            "delta": event.delta,
                            "content": content,
                        })
                    continue

                if event.type == "complete":
                    response = event.response or LLMResponse(
                        content=event.content or content,
                        stop_reason=event.stop_reason,
                    )
                    content = event.content or response.content or content
                    if on_event:
                        await on_event("assistant_stream_complete", {
                            "content": content,
                            "stop_reason": response.stop_reason,
                        })

            if response is None:
                response = LLMResponse(content=content, stop_reason="end_turn")
                if on_event:
                    await on_event("assistant_stream_complete", {
                        "content": content,
                        "stop_reason": response.stop_reason,
                    })
            return response, True
        except Exception as exc:
            # Tag the LLM failure at the source, then re-raise to keep the
            # existing run-failure semantics (design Decision 5 / grill Q4).
            recorder = self._active_trace_recorder
            if recorder is not None:
                body = getattr(exc, HTTP_BODY_ATTRIBUTE, "")
                recorder.record_llm_error(
                    _llm_exception_error_type(exc),
                    str(exc),
                    detail=body if isinstance(body, str) else "",
                )
            raise

    def _apply_cache_plan(
        self,
        messages: list[Message],
        tools: Optional[list[dict]] = None,
    ) -> None:
        """Set the Anthropic cache_control breakpoint plan on the LLM.

        Only providers that declare ``supports_cache_control`` receive the
        plan (OpenAI auto-caches and must never see cache_control).  The plan
        is consumed (read-and-cleared) by ``AnthropicLLM._build_payload``.
        """
        if not getattr(self.llm, "supports_cache_control", False):
            return
        plan = self._compute_cache_plan(messages, tools)
        try:
            self.llm.cache_plan = plan
        except Exception:
            logger.debug("cache_plan not settable on llm", exc_info=True)

    def _compute_cache_plan(
        self,
        messages: list[Message],
        tools: Optional[list[dict]] = None,
    ) -> CachePlan:
        """Per-mode breakpoint strategy (design Decision 4 / grill Q3).

        Selector OFF (default): the full tools array is deterministic, so the
        breakpoint on the last stable system block caches tools + system
        together.  Selector ON: the varying tail invalidates the system
        breakpoint, so only the last core tool carries the breakpoint.
        """
        from agent.message import TextBlock

        # Compute the absolute system-block index of the LAST cacheable block.
        # System blocks can precede the injected context (e.g. a pre-existing
        # system message), so a cache count alone would misplace the breakpoint.
        stable_system_breakpoint = 0
        block_index = 0
        for m in messages:
            if m.role != "system":
                continue
            if isinstance(m.content, list):
                for b in m.content:
                    if isinstance(b, TextBlock) and b.cache:
                        stable_system_breakpoint = block_index + 1
                    block_index += 1
            else:
                block_index += 1  # a plain-string system block renders as one block

        selector = getattr(self.tool_registry, "_selector", None)
        if selector is None:
            return CachePlan(
                stable_system_block_count=stable_system_breakpoint,
                stable_tool_count=0,
            )

        stable_names = getattr(selector, "_stable", set())
        stable_tool_count = 0
        for tool in tools or []:
            func = tool.get("function") or {}
            name = func.get("name") or tool.get("name")
            if name in stable_names:
                stable_tool_count += 1
            else:
                break  # stable tools are a contiguous prefix
        return CachePlan(stable_system_block_count=0, stable_tool_count=stable_tool_count)

    def _should_stream_llm(self) -> bool:
        stream_chat = getattr(self.llm, "stream_chat", None)
        if not callable(stream_chat):
            return False
        if hasattr(self.llm, "stream"):
            return bool(getattr(self.llm, "stream"))
        return True

    def _parse_arguments(self, arguments: str) -> dict:
        import json
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError as e:
            raise ValueError(f"invalid JSON tool arguments: {e.msg}") from e
        if not isinstance(parsed, dict):
            raise ValueError("tool arguments must be a JSON object")
        return parsed

    async def _execute_single_tool(
        self, tool_call: ToolCall, observed_tool_call: ToolCall, approval_granted: bool
    ) -> tuple[str | list, str | None, float]:
        """Execute one tool call and return ``(text, error_type, duration_ms)``.

        ``tool_call`` has original args for execution; ``observed_tool_call``
        may have redacted args for hooks/events. ``ToolResult`` is unpacked
        here so hooks and Phase 3 consumers only see plain text; ``error_type``
        rides alongside for ``record_tool_result`` (design Decision 2 / grill Q7).
        """
        await self.hooks.before_tool_execute(observed_tool_call)
        current_tool_call_id.set(tool_call.id)
        tool_start = time.time()
        if self.restricted:
            allowed = getattr(self.tool_registry, "_tools", {})
            if tool_call.name not in allowed:
                result = ToolResult(
                    text=f"[Permission denied: restricted loop tool {tool_call.name!r} is not allowed]",
                    error_type="capability_violation",
                )
                duration_ms = (time.time() - tool_start) * 1000
                await self.hooks.after_tool_execute(
                    observed_tool_call, result.text, error_type=result.error_type
                )
                return result.text, result.error_type, duration_ms
        if tool_call.name == "Bash":
            try:
                result = await self.tool_registry.execute(
                    tool_call, approval_granted=approval_granted,
                )
            except asyncio.TimeoutError as e:
                logger.error(f"[AgentLoop] tool {tool_call.name} raised: {e}")
                await self.hooks.on_error(e)
                result = ToolResult(text=f"[Error: {e}]", error_type="timeout")
            except Exception as e:
                logger.error(f"[AgentLoop] tool {tool_call.name} raised: {e}")
                await self.hooks.on_error(e)
                result = ToolResult(text=f"[Error: {e}]")
        else:
            result = await self._retry.execute_with_retry(
                tool_call,
                execute_fn=lambda tc: self.tool_registry.execute(
                    tc, approval_granted=approval_granted,
                ),
            )
        text = result.text if isinstance(result, ToolResult) else result
        error_type = result.error_type if isinstance(result, ToolResult) else None
        if tool_call.name != "Bash" and isinstance(text, str) and text.startswith("[Error"):
            logger.error(
                f"[AgentLoop] tool {tool_call.name} retry exhausted: {text}"
            )
        duration_ms = (time.time() - tool_start) * 1000
        await self.hooks.after_tool_execute(observed_tool_call, text, error_type=error_type)
        return text, error_type, duration_ms

    async def _execute_tool_calls(self, items: list[dict]) -> list[dict]:
        """Execute pre-processed tool calls with parallel grouping.

        Consecutive parallelizable tools are gathered concurrently.
        Non-parallelizable tools and pre-denied calls are executed serially.
        Results are returned in original order.
        """
        # Build groups: consecutive parallelizable (non-denied, non-approved) calls form one group
        groups: list[list[dict]] = []
        current_group: list[dict] = []
        for item in items:
            tool = item.get("tool")
            decision = item.get("decision")
            # Exclude from parallel if: pre-denied, not parallelizable, or required approval
            pre_denied = item.get("pre_denied_result")
            requires_approval = decision is not None and decision.requires_approval
            is_parallel = (
                tool is not None
                and tool.parallelizable
                and not pre_denied
                and not requires_approval
            )
            if is_parallel:
                current_group.append(item)
            else:
                if current_group:
                    groups.append(current_group)
                    current_group = []
                groups.append([item])
        if current_group:
            groups.append(current_group)

        # Execute groups
        results: list[dict] = []
        for group in groups:
            if len(group) > 1:
                # Parallel group — gather concurrently
                group_names = [item["tool_call"].name for item in group]
                if self._active_trace_recorder:
                    self._active_trace_recorder.record_parallel_execution(group_names)

                async def _run_one(item: dict) -> dict:
                    pre_denied = item.get("pre_denied_result")
                    if pre_denied is not None:
                        return {**item, "result": pre_denied, "duration_ms": 0.0}
                    text, error_type, duration_ms = await self._execute_single_tool(
                        item["tool_call"], item["observed_tool_call"], item["approval_granted"],
                    )
                    return {**item, "result": text, "error_type": error_type, "duration_ms": duration_ms}

                group_results = await asyncio.gather(
                    *[_run_one(item) for item in group],
                    return_exceptions=True,
                )
                # Unwrap exceptions from gather
                for i, r in enumerate(group_results):
                    if isinstance(r, Exception):
                        group_results[i] = {
                            **group[i],
                            "result": f"[Error: {r}]",
                            "error_type": exception_error_type(r),
                            "duration_ms": 0.0,
                        }
                results.extend(group_results)
            else:
                # Serial group (single item)
                item = group[0]
                pre_denied = item.get("pre_denied_result")
                if pre_denied is not None:
                    results.append({**item, "result": pre_denied, "duration_ms": 0.0})
                else:
                    text, error_type, duration_ms = await self._execute_single_tool(
                        item["tool_call"], item["observed_tool_call"], item["approval_granted"],
                    )
                    results.append({**item, "result": text, "error_type": error_type, "duration_ms": duration_ms})

        return results

    def _observed_tool_call_delta(self, delta: ToolCallDelta) -> dict:
        try:
            parsed = self._parse_arguments(delta.arguments)
        except ValueError:
            arguments: dict | str = delta.arguments
        else:
            redacted = redact_value(parsed)
            arguments = redacted if isinstance(redacted, dict) else {}
        return {"id": delta.id, "name": delta.name, "arguments": arguments}

    # ------------------------------------------------------------------
    # Tool-result lifecycle (change tool-result-lifecycle, D1/D3/D4/D8/D9/D10)
    # ------------------------------------------------------------------

    def _make_artifact_store(
        self, session_id: str | None, run_id: str | None
    ) -> "AgentArtifactStore | None":
        """按 D4 身份构造本 run 的 agent ref store。

        子 agent 用 ``run_id``（``session_id`` 那里是进程内 ``subagent_id``），
        根 agent 用 ``session_id``（resume 时不变，``run_id`` 会新起）；根没有
        ``session_id``（benchmark 直跑，无 resume 场景）时回落到 ``run_id``，
        使 spill 仍可用而非退化为有损 ``[truncated]``。
        """
        if self.restricted:
            return None
        if self.artifact_scope_is_run:
            scope = run_id
        else:
            scope = session_id or run_id
        if not scope:
            return None
        policy = getattr(self.tool_registry, "workspace_policy", None)
        workspace_root = getattr(policy, "workspace_root", None)
        if workspace_root is None:
            return None
        try:
            return AgentArtifactStore.for_workspace(workspace_root, scope)
        except ValueError:
            return None

    def _spill_enabled(self) -> bool:
        """D8：spill 与「回读工具已注册」成对启用。

        回读工具不可用时**不 spill**（退回 ``[truncated]``），否则会写出一个模型
        去用却不存在的 ref，违反 spec「SHALL NOT 声称存在可读的 ref」。
        """
        if self._artifact_store is None:
            return False
        try:
            self.tool_registry.get_tool("ReadWorkflowResult")
        except KeyError:
            return False
        return True

    def _bound_ledger_result(self, result):
        """账本池（trace/tool_calls_made）的有界化：超阈 ⇒ 有界预览（D2/D6b）。

        预览保前缀（``benchmarks/agent_runner.py`` 只 ``startswith("[Error")``——安全），
        无 ref（trace/tcm 无消费者按 ref 回读）。判定走 ``MemoryManager``，与 messages
        剪枝共享同一计数器/阈值来源。每次实际有界化计入 ``_bounded_ledger_count``（L3）。
        """
        if not self.memory.is_oversized_result(result):
            return result
        self._bounded_ledger_count += 1
        return make_preview(result)

    def _bound_arguments(self, arguments: dict) -> dict:
        """``ToolCallMade.arguments`` 的有界化（D6b）：超阈时截断其中的大字符串。"""
        from agent.trace_recorder import bound_value

        if not isinstance(arguments, dict):
            return arguments
        if value_bytes(arguments) > MAX_RESULT_BYTES:
            self._bounded_ledger_count += 1
            return bound_value(arguments)
        return arguments

    async def _spill_and_prune(
        self,
        messages: list[Message],
        *,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]] = None,
        trace_recorder: Optional["TraceRecorder"] = None,
        bounded_ledger: int = 0,
    ) -> None:
        """剪枝（D3）→ 发可观测（D9）。**在 ``compact_if_needed`` 之前**调用。

        剪枝算法与迭代状态在 ``self.memory.tool_result_spiller``（change
        tool-result-spill-module）；落盘回读由本 run 的 ``_artifact_store`` 承担（D1 两段式）。
        """
        store = self._artifact_store
        save = store.save_result if (store is not None and self._spill_enabled()) else None

        def _save(text: str) -> str:
            # Globally unique key: the same scope (session_id / run_id) is reused
            # across runs (resume keeps session_id), so a per-run counter would
            # let a later run overwrite an earlier run's ref file — the old
            # preview, still carried in the reloaded messages, would then read
            # back the wrong body. A uuid key is durable-unique per spill.
            return save(new_key("result"), text)

        stats = self.memory.tool_result_spiller.spill(
            messages,
            current_iteration=self._iteration,
            save=_save if save is not None else None,
        )
        if stats.messages_spilled or bounded_ledger:
            if trace_recorder:
                trace_recorder.record_tool_result_spill(
                    spilled_messages=stats.messages_spilled,
                    bounded_ledger=bounded_ledger,
                    released_bytes=stats.bytes_released,
                )
            if on_event:
                await on_event("tool_result_spill", {
                    "spilled_messages": stats.messages_spilled,
                    "bounded_ledger": bounded_ledger,
                    "released_bytes": stats.bytes_released,
                })

    async def _messages_with_run_context(self, messages: list[Message]) -> list[Message]:
        workspace_policy = getattr(self.tool_registry, "workspace_policy", None)
        cwd = str(workspace_policy.workspace_root) if workspace_policy else os.getcwd()
        ctx = BuildContext(
            cwd=cwd,
            mode=self.runtime_state.current_mode,
            context_window=self._context_window,
            total_budget=self._injection_budget,
            user_system_prompt=self._user_system_prompt,
        )
        # Stable prefix layering (design Decision 4): system blocks are injected
        # as a list of per-P-layer TextBlocks; cacheable layers (P0/P1/P2) carry
        # the cache flag for the Anthropic cache_control breakpoint.
        blocks = await self.context_builder.build_blocks(ctx)

        if not blocks:
            return messages

        insert_at = 0
        while insert_at < len(messages) and messages[insert_at].role == "system":
            insert_at += 1

        context_message = Message(role="system", content=blocks)
        return [
            *messages[:insert_at],
            context_message,
            *messages[insert_at:],
        ]

    @property
    def _context_window(self) -> int:
        """Model context window size.  Defaults to 100K when not exposed by LLM."""
        return getattr(self.llm, "context_window", 100_000)

    @property
    def _injection_budget(self) -> int:
        """Injection-layer budget: min(20K, 20% of context window)."""
        return min(20_000, int(self._context_window * 0.20))

    def _make_default_context_builder(self) -> ContextBuilder:
        """Create a ContextBuilder with all currently-implemented sources."""
        builder = ContextBuilder(total_budget=self._injection_budget)
        # P0: System prompt (critical, never truncated)
        builder.register(SystemPromptSource())
        # P1: ASTER.md project instructions (critical, never truncated)
        builder.register(AsterMdSource())
        # P2: Memory index + Todo (execution progress, Todo raised from P5 per issue #107)
        builder.register(MemoryIndexSource(persistent_memory=self.persistent_memory))
        # P2: workflow-asset index (Q4=B). Root loops only — a subagent loop is
        # constructed with include_workflow_asset_index=False (see
        # ``SubAgentManager._build_subagent_loop``), so this text never reaches
        # every child's system prompt.
        if self.include_workflow_asset_index:
            builder.register(WorkflowAssetIndexSource(manager=self.subagent_manager))
        builder.register(TodoSource(todo_renderer=self._todo_context))
        # P4: Skill index + active skill
        builder.register(SkillIndexSource(skill_runtime=self.skill_runtime))
        builder.register(SkillActiveSource(skill_runtime=self.skill_runtime))
        # P5: Plan mode + planning state
        builder.register(PlanModeSource())
        builder.register(PlanningStateSource(planning_manager=self._planning))
        return builder

    def _todo_context(self) -> str:
        mode = self.runtime_state.current_mode
        if mode not in (AgentMode.BUILD, AgentMode.READ_ONLY):
            return ""
        if not self._execution_todos:
            return ""

        status_order = {"in_progress": 0, "pending": 1, "completed": 2}
        sorted_items = sorted(
            self._execution_todos[-10:],
            key=lambda item: (status_order.get(str(item.status), 99), self._execution_todos.index(item)),
        )

        lines = ["## Current Progress"]
        for item in sorted_items:
            marker = {"pending": " ", "in_progress": "▶", "completed": "✓"}.get(str(item.status), " ")
            line = f"- [{marker}] {item.content}"
            if item.note:
                line = f"{line} ({item.note})"
            lines.append(line)
        return "\n".join(lines)

    def _last_assistant_content(self, messages: list[Message]) -> str:
        for message in reversed(messages):
            if message.role == "assistant" and message.content:
                return message.content
        return ""

    def _last_user_content(self, messages: list[Message]) -> str:
        for message in reversed(messages):
            if message.role == "user":
                return extract_text(message.content)
        return ""

    @staticmethod
    def _bounded_pairing_ids(report: RepairReport) -> tuple[list[str], bool]:
        ids = [call.tool_call_id for call in report.repaired]
        bounded = [
            value if len(value) <= PAIRING_EVENT_ID_LIMIT
            else value[:PAIRING_EVENT_ID_LIMIT] + "…"
            for value in ids[:PAIRING_EVENT_MAX_IDS]
        ]
        return bounded, len(ids) > PAIRING_EVENT_MAX_IDS

    def _pairing_event_data(self, report: RepairReport, source: str) -> dict:
        ids, truncated = self._bounded_pairing_ids(report)
        return {
            "source": source,
            "count": len(report.repaired),
            "tool_call_ids": ids,
            "truncated": truncated,
            "synthetic_prefix": SYNTHETIC_TOOL_RESULT_PREFIX,
        }

    def _apply_pairing_repair(
        self,
        messages: list[Message],
        *,
        source: str,
        trace_recorder: "TraceRecorder | None" = None,
    ) -> RepairReport:
        """Synchronously repair dangling tool_calls before any LLM request.

        Safe to call from ``run()``'s ``finally``: pure sync in-memory work,
        no awaits. Never swallows the caller's original cancellation/exception
        (the caller wraps this call in its own try/except).
        """
        report = repair_tool_call_pairing(messages)
        if not report.changed:
            return report
        messages[:] = report.messages
        ids, truncated = self._bounded_pairing_ids(report)
        logger.warning(
            "Repaired %d dangling tool call(s) with synthetic results (source=%s): %s%s",
            len(report.repaired),
            source,
            ", ".join(ids),
            " …" if truncated else "",
        )
        if trace_recorder is not None:
            try:
                trace_recorder.record(
                    "tool_pairing_repaired",
                    **self._pairing_event_data(report, source),
                )
            except Exception:  # noqa: BLE001 - 可观测性不得打断 run
                logger.warning("Failed to record tool pairing repair", exc_info=True)
        return report

    async def _emit_pairing_repair_event(
        self,
        report: RepairReport,
        *,
        source: str,
        on_event: Optional[Callable[[str, dict], Awaitable[None]]],
    ) -> None:
        if not report.changed or on_event is None:
            return
        try:
            await on_event("tool_pairing_repaired", self._pairing_event_data(report, source))
        except Exception:  # noqa: BLE001 - 可观测性不得打断 run
            logger.warning("Failed to emit tool pairing repair event", exc_info=True)

    def _save_session(
        self,
        messages: list[Message],
        session_id: str,
        run_id: str,
        resume_snapshot: SessionSnapshot | None,
    ) -> None:
        if self.session_store is None:
            return
        now = datetime.now(timezone.utc).isoformat()
        created_at = resume_snapshot.created_at if resume_snapshot else now
        snapshot = SessionSnapshot(
            schema_version=CURRENT_SCHEMA_VERSION,
            session_id=session_id,
            created_at=created_at,
            updated_at=now,
            messages=list(messages),
            mode=self.runtime_state.current_mode,
            todos=list(self._execution_todos),
            active_skills=self.skill_runtime.active_skill_names if self.skill_runtime else [],
            run_id=run_id,
            iteration=self._iteration,
            user_system_prompt=self._user_system_prompt,
            runtime_fingerprint=self._build_runtime_fingerprint(),
            kind=self.session_kind,
        )
        self.session_store.save(snapshot)

    def _build_runtime_fingerprint(self) -> dict:
        model = getattr(self.llm, "model", "unknown")
        provider = getattr(self.llm, "provider", "unknown")
        try:
            from agent import __version__ as agent_version
        except ImportError:
            agent_version = "unknown"
        return {
            "cwd": os.getcwd(),
            "model": str(model),
            "provider": str(provider),
            "agent_version": agent_version,
        }
