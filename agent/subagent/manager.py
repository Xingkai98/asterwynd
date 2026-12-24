from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from contextlib import suppress
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from agent.message import Message, system_message, extract_text
from agent.result import RunResult, StopReason
from agent.run_config import AgentMode, AgentRunConfig, ModePolicy, parse_agent_mode
from agent.run_identity import new_run_id
from agent.tools.factory import build_default_tool_registry
from agent.workspace_policy import WorkspacePolicy
from agent.hooks.manager import HookManager
from agent.memory.manager import MemoryManager
from agent.hooks.builtin import TracingHook
from agent.trace_recorder import TraceRecorder
from agent.subagent.budget import BudgetExceededError, BudgetHook, BudgetTracker
from agent.subagent.context import (
    current_bus,
    current_graph_distance,
    current_mode_ceiling,
    current_node_id,
    current_run_id,
    current_spawn_depth,
    current_workflow_id,
    set_current_run_id,
    set_spawn_depth,
)
from agent.subagent.snapshot import SubagentSnapshotStore
from agent.subagent.workflow_store import WorkflowStore
from agent.subagent.workflow_budget import WorkflowBudgetExceeded
from agent.subagent.binding import RunBinding, parse_run_binding
from agent.cost_tracker import DailyBudgetExceeded, estimate_call_reserve_usd
from agent.redaction import redact_text, redact_text_or_json, redact_value

if TYPE_CHECKING:
    from agent.config import AsterwyndConfig
    from agent.cost_tracker import CostLedger
    from agent.llm import LLM
    from agent.session import SessionSnapshot
    from agent.tools.sandbox import ExecutionBackend

logger = logging.getLogger("asterwynd.subagent")

#: 落盘 bounded summary 的字符预算。token 预算（四档）是**调度器**给节点 task 输入
#: 的口径；这里是 artifact 侧的摘要件，只保证「比全文短、够定位」。Q6：``run.summary``
#: 本身保留全文，裁剪只发生在落盘件与出口 projection。
BOUNDED_SUMMARY_CHARS = 2000


def _bounded_summary(
    text: str, max_tokens: int | None, *, has_ref: bool = True
) -> str:
    """把全文裁成 bounded summary 落盘件（短文本 no-op，见 grill 风险「中」）。

    ``has_ref`` 决定截断标记**敢不敢**提「全文在哪」。没有落盘引用时（普通
    ``RunSubagent`` 的 run 没有 workflow 身份，``result_ref`` 为 ``None``），
    声称「full result in result_ref」是一句**假话**——读者按图索骥会扑空。
    调用方必须如实传入，不能读 ``run.result_ref`` 属性推断（见
    ``_write_result_artifacts`` 的赋值顺序陷阱：那里 ref 在调用**之后**才写回）。

    预算**上限钉死**在 ``TRANSCRIPT_ITEM_LIMIT``（issue #213）：``max_tokens`` 是 run
    预算、由发起调用的模型自设且无上界校验，若预算随它无限放大，这个「bounded」字段
    本身就是一条无界通道——它和 ``summary`` 在同一个返回体里，只修后者等于没修
    （审阅 R1 的 blocker：``max_tokens=500000`` 时它返回 30000 字全文）。
    """
    budget_chars = BOUNDED_SUMMARY_CHARS
    if max_tokens:
        budget_chars = max(budget_chars, max_tokens * 4)
    budget_chars = min(budget_chars, TRANSCRIPT_ITEM_LIMIT)
    if len(text) <= budget_chars:
        return text
    marker = (
        "\n…[truncated; full result in result_ref]"
        if has_ref
        else "\n…[truncated]"
    )
    return text[:budget_chars] + marker


#: 模型面**单条内容**的字符上限。约束一次投影里单条的 ``arguments`` / ``content`` /
#: ``summary``——三者都是「子 agent 撰写的原始文本」，在模型面与 HTTP 面是同一个概念，
#: 不该有两个数（与 web 路由的 ``TRANSCRIPT_CONTENT_LIMIT`` 同值）。
#:
#: 这个上限**固定**、不随 run 预算（``max_tokens``）浮动：``max_tokens`` 由发起调用的
#: 模型自行设定且无上界校验，若上限随其浮动，**被检视的子 agent 就能通过调大自己的
#: 预算来决定父 agent 收到多少**——那不是界，是旋钮。
TRANSCRIPT_ITEM_LIMIT = 4000

#: 历史名（issue #212 引入，当时只约束 ``arguments``）。语义已扩宽到单条内容的三处，
#: 保留为兼容别名以免制造「半改半不改」；新代码请用 ``TRANSCRIPT_ITEM_LIMIT``。
TOOL_CALL_ARGUMENT_LIMIT = TRANSCRIPT_ITEM_LIMIT

#: ``inspect_transcript`` 的合法 ``scope``（change ``workflow-tool-discoverability`` 的
#: 改后修订，D2 纪律）：原本只有 ``InspectSubagentTranscript`` 的工具 schema 手写一份，
#: 运行期按 ``scope == "summary"`` 分支**无镜像常量**——schema 改了、运行期不跟就会静默
#: 漂移。提为模块常量作为**单一来源**，工具层 schema 从它派生。
TRANSCRIPT_SCOPES = ("summary", "recent_messages")


def _clip(text: str, limit: int) -> tuple[str, bool]:
    """按 ``limit`` 截断，返回 ``(文本, 是否被截断)``。

    截断标志必须跟着文本一起回流，不能只留文本——否则下游（路由层）再按自己的
    预算截一次时，只能看到「已经被上游截短了的串」，从而把「其实截过」报成
    「没截断」，即一条**假话**。
    """
    text = text or ""
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _bounded_arguments(arguments: str) -> tuple[str, bool]:
    """截断 ``arguments``（``_clip`` 的具名封装，保留 #212 的调用形状）。"""
    return _clip(arguments, TRANSCRIPT_ITEM_LIMIT)


def _bounded_content(content: str) -> tuple[str, bool]:
    """截断消息 ``content`` / ``summary``（与 ``arguments`` 同一上限）。"""
    return _clip(content, TRANSCRIPT_ITEM_LIMIT)


def _bounded_content_message(content: str) -> dict:
    """投影一条消息的 ``content`` + 截断标志（与 ``_project_tool_calls`` 对称）。"""
    text, truncated = _bounded_content(content)
    return {"content": text, "content_truncated": truncated}


def _project_tool_calls(message: Message) -> dict:
    """投影一条 assistant 消息发起的工具调用（无调用时返回空 dict）。

    AgentLoop 的大多数轮次**只有工具调用、没有文字**（``loop.py:750``：
    ``Message(role="assistant", content="", tool_calls=[...])``）。只投影
    ``role``/``content`` 会让这些消息变成一串空行——用户看到「对话不全」。

    ``arguments`` 是 JSON 字符串（与主 chat ``tool_call`` 事件同口径）。这里
    **按 ``TOOL_CALL_ARGUMENT_LIMIT`` 无条件截断**，而不是把截断留给调用方：
    一个 ``Write`` 调用能带几十 KB 正文，而 ``inspect_transcript`` 的调用方
    既有 HTTP 路由（自带 ``content_limit``）也有**模型面工具**
    （``InspectSubagentTranscript``，其输出直接进上下文）——后者漏截断就是
    上百倍放大，而「截断与否全看调用方是否记得」是最容易失守的一类契约。
    """
    if not message.tool_calls:
        return {}
    projected = []
    for call in message.tool_calls:
        arguments, truncated = _bounded_arguments(call.arguments)
        projected.append({
            "name": call.name,
            "arguments": arguments,
            "arguments_truncated": truncated,
        })
    return {"tool_calls": projected}

# Run statuses that no longer change: a queued run cancelled before it ever
# executed must be skipped by the worker instead of being launched.
TERMINAL_RUN_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "budget_exceeded"}
)


@dataclass
class WorkerInboxItem:
    """A follow-up message delivered to a busy Worker at its next iteration top.

    Supervisor S2: when ``worker_inbox_enabled`` is on, ``run_subagent`` on a
    session that already has an active run no longer raises; it appends the
    task here and the running AgentLoop drains it at the top of the next
    iteration as a ``role=user`` ``Message(source="inbox")``.
    """
    item_id: str
    content: str
    source: str = "inbox"
    thread_id: str | None = None
    actor_run_id: str | None = None
    dedupe_key: str | None = None
    created_at: float = field(default_factory=time.time)


@dataclass
class SubagentArtifact:
    path: str
    kind: str = "file"


@dataclass
class SubagentRunUsage:
    total_tokens: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class SubagentRunRecord:
    run_id: str
    task: str
    status: str
    summary: str = ""
    reason: str | None = None
    usage: SubagentRunUsage = field(default_factory=SubagentRunUsage)
    artifacts: list[SubagentArtifact] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    trace: dict | None = None
    # Per-run budget limits (issue 79, decision D3). Defaulted from config in
    # ``run_subagent`` unless overridden per run.
    max_tokens: int | None = None
    max_time_s: float | None = None
    # Explicit logical identity, fixed at spawn time (decision D6). A run that
    # waits in the queue past the end of its parent run still knows its
    # ``parent_run_id`` / ``depth`` / ``workflow_id`` from these fields.
    parent_run_id: str | None = None
    workflow_id: str | None = None
    node_id: str | None = None
    depth: int = 0
    # 成本归因四维的另两把键（change ``workflow-budget-attribution``，D3/Q8/Q13）：
    # ``edge`` = 实际触发本 run 的拓扑来源（调度器派发点算出后透传，见 Q8 规则）；
    # ``graph_distance`` = workflow 图距（0=leaf/1=shard/2=domain/3+=root），与
    # ``depth``（spawn 嵌套深度）是**两个独立字段**，图距绝不影响深度闸。
    edge: str | None = None
    graph_distance: int | None = None
    # Workflow result artifacts (change ``workflow-result-aggregation``, D1).
    # ``summary`` above stays the FULL text (Q6); these refs point at the
    # on-disk artifacts written when the run reaches a terminal state.
    result_ref: str | None = None
    summary_ref: str | None = None
    transcript_ref: str | None = None
    artifact_refs: list[str] = field(default_factory=list)
    # Internal: set by the time-budget monitor *before* it cancels so the
    # cancelled-task handler records ``budget_exceeded`` instead of ``cancelled``.
    _budget_kill_reason: str | None = field(default=None, repr=False)
    # Internal: daily-budget reservation held from dispatch until the run's
    # first LLM call (or terminal cleanup). Not serialized in envelopes.
    budget_reservation: object | None = field(default=None, repr=False)
    # Internal: terminal run listeners are notified at most once.
    _terminal_notified: bool = field(default=False, repr=False)
    # Deliberation bound-run metadata (restricted runs never expose raw output).
    binding_id: str | None = None
    model_key: str | None = None
    participant_id: str | None = None
    restricted: bool = False
    protected_ref: str | None = None
    resolved_model: str | None = None
    resolved_provider: str | None = None

    def to_result_dict(self) -> dict:
        """Parent/public run envelope（D7 的第三种表示，Q6）。

        本方法保留 ``summary`` **全文**（Q6：改成裁剪版会经 ``state.summary`` 一路
        传导到下游）；**模型面**的 bounded 化在 ``_format_run_envelope`` 出口做
        （issue #213：那里才区分「谁在看」）。``summary_full_chars`` 给出全文长度，让模型
        知道被裁掉多少、值不值得按 ref 翻页。
        """
        return {
            "run_id": self.run_id,
            "status": self.status,
            "summary": self.summary,
            # 命名带 ``full_`` 前缀以消歧（审阅 R1 Issue 5）：模型面出口的 ``summary``
            # 会被裁短，而同 payload 的这个数是**全文**长度——不写清楚极易被读成
            # ``len(summary)``。模型据此判断「被裁掉多少、值不值得按 ref 翻页」。
            "summary_full_chars": len(self.summary),
            "bounded_summary": _bounded_summary(
                self.summary, self.max_tokens, has_ref=bool(self.result_ref or self.summary_ref)
            ),
            "reason": self.reason,
            "max_tokens": self.max_tokens,
            "max_time_s": self.max_time_s,
            "usage": {
                "total_tokens": self.usage.total_tokens,
                "tool_calls": self.usage.tool_calls,
                "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens,
            },
            "artifacts": [
                {"path": artifact.path, "kind": artifact.kind}
                for artifact in self.artifacts
            ],
            "result_ref": self.result_ref,
            "summary_ref": self.summary_ref,
            "transcript_ref": self.transcript_ref,
            "artifact_refs": list(self.artifact_refs),
            "restricted": self.restricted,
            "binding_id": self.binding_id,
        }


@dataclass
class SubagentSessionRecord:
    subagent_id: str
    name: str
    description: str
    mode: AgentMode
    status: str
    created_at: float = field(default_factory=time.time)
    messages: list[Message] = field(default_factory=list)
    runs: list[SubagentRunRecord] = field(default_factory=list)
    active_run_id: str | None = None
    # Explicit parent/child identity, fixed at session creation (decision D6).
    parent_run_id: str | None = None
    workflow_id: str | None = None
    node_id: str | None = None
    depth: int = 0
    binding_id: str | None = None
    model_key: str | None = None
    participant_id: str | None = None
    restricted: bool = False

    def to_summary_dict(self) -> dict:
        return {
            "subagent_id": self.subagent_id,
            "name": self.name,
            "mode": self.mode.value,
            "status": self.status,
            "created_at": self.created_at,
            "active_run_id": self.active_run_id,
            "run_count": len(self.runs),
            "parent_run_id": self.parent_run_id,
            "workflow_id": self.workflow_id,
            "node_id": self.node_id,
            "depth": self.depth,
            "restricted": self.restricted,
            "binding_id": self.binding_id,
        }


@dataclass
class _QueueItem:
    """A queued run plus the context captured at enqueue time.

    ``context`` is the enqueuing context (``copy_context()``), not the
    execution task's: the child loop must observe the spawning parent's
    ``spawn_depth`` and message bus even though the parent task's contextvars
    are already reset by the time the queue drains (grill decision 2 / risk
    "contextvars 丢失").
    """

    session: SubagentSessionRecord
    run: SubagentRunRecord
    context: Context
    resume_snapshot: "SessionSnapshot | None" = None


class _ExecutionPermits:
    """Bounded pool of execution permits (decision D1).

    A permit is held while a subagent loop actually runs LLM/tool calls. A run
    that blocks waiting on another run *suspends* its permit for the duration
    of the wait and resumes it afterwards, so a parent never occupies an
    execution slot while waiting on its children — without that, a saturated
    pool (``max_active=1``, or a hierarchical manager waiting on workers it
    itself saturated) would deadlock instead of just queueing.

    Bookkeeping is plain synchronous code, which under asyncio's cooperative
    scheduling is atomic; only ``resume`` awaits (for a slot to free up).
    """

    def __init__(self, limit: int):
        self._limit = limit
        self._in_use = 0
        self._holders: set[str] = set()
        self._suspended: set[str] = set()
        # Insertion-ordered: a resumer's position is its place in line.
        self._resuming: list[str] = []
        self._notices: deque[asyncio.Future[None]] = deque()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def holders(self) -> frozenset[str]:
        return frozenset(self._holders)

    @property
    def available(self) -> int:
        """Slots the queue may fill.

        Runs that are resuming (a wait just ended) have priority over new
        queue starts, so their pending claim is subtracted here; otherwise the
        pump could starve a parent that already suspended its permit.
        """
        return self._limit - self._in_use - len(self._resuming)

    def try_acquire(self, run_id: str) -> bool:
        if self.available <= 0:
            return False
        self._in_use += 1
        self._holders.add(run_id)
        return True

    def suspend(self, run_id: str | None) -> bool:
        """Give up a permit for the duration of a wait (idempotent).

        Returns whether a permit was actually released, so the caller knows to
        resume afterwards.
        """
        if run_id is None or run_id not in self._holders:
            return False
        self._holders.discard(run_id)
        self._suspended.add(run_id)
        self._in_use -= 1
        self._wake()
        return True

    async def resume(self, run_id: str) -> None:
        """Take a permit back after a wait, waiting for a slot if needed.

        Resumers queue in arrival order: a run waits while the slots taken by
        executing runs plus the runs *ahead of it* in line fill the pool.
        """
        if run_id not in self._suspended:
            return
        self._suspended.discard(run_id)
        self._resuming.append(run_id)
        try:
            while self._in_use + self._resuming.index(run_id) >= self._limit:
                await self._wait_notice()
        finally:
            with suppress(ValueError):
                self._resuming.remove(run_id)
            # Later resumers' positions in line just improved.
            self._wake()
        self._in_use += 1
        self._holders.add(run_id)

    def release(self, run_id: str) -> None:
        if run_id in self._holders:
            self._holders.discard(run_id)
            self._in_use -= 1
        self._suspended.discard(run_id)
        self._wake()

    def _wake(self) -> None:
        """Wake every waiting resumer; each rechecks the slot count itself.

        Waking all (rather than one) keeps the pool free of per-waiter
        bookkeeping races: the herd is at most the number of active runs.
        """
        while self._notices:
            notice = self._notices.popleft()
            if not notice.done():
                notice.set_result(None)

    async def _wait_notice(self) -> None:
        notice: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._notices.append(notice)
        try:
            await notice
        finally:
            with suppress(ValueError):
                self._notices.remove(notice)


# Spawn-class tools withdrawn from a child agent once its depth reaches
# ``max_depth`` (decision D4): the child does the work itself instead of
# hitting a RuntimeError that invites retrying under a different name.
# ``StartWorkflow``/``RunWorkflow`` joined the list in ``workflow-dsl-scheduler``
# (grill decision 6): they are spawn entry points that would otherwise let a
# depth-capped child raise a whole graph past the depth gate.
SPAWN_TOOL_NAMES = (
    "CreateSubagent",
    "RunSubagent",
    "ResumeSubagent",
    "StartWorkflow",
    "RunWorkflow",
    # ``workflow-asset-persistence``: running a saved asset is equivalent to
    # starting a whole graph, so it joins the gate. The read/save asset tools
    # (ListWorkflowAssets/GetWorkflowAsset/SaveWorkflowAsset) stay available.
    "RunWorkflowAsset",
)


class SubAgentManager:
    def __init__(
        self,
        *,
        llm: "LLM | None" = None,
        config: "AsterwyndConfig | None" = None,
        workspace_policy: WorkspacePolicy | None = None,
        parent_mode: AgentMode = AgentMode.BUILD,
        cost_ledger: "CostLedger | None" = None,
        sandbox: "ExecutionBackend | None" = None,
        max_active: int | None = None,
        max_concurrent_runs: int | None = None,
        max_queued_runs: int | None = None,
        max_spawns: int | None = None,
        max_depth: int | None = None,
        worker_inbox_enabled: bool = False,
        worker_inbox_max_size: int | None = None,
        resolve_model: Callable[[str], object] | None = None,
        state_store_factory: object | None = None,
        bound_loop_builder: Callable[..., object] | None = None,
    ):
        self.llm = llm
        self.resolve_model = resolve_model
        # Explicit store factory configured for a dedicated manager (e.g. an
        # isolated deliberation manager).  Shared main-session managers leave
        # this None; bound deliberation workflows use the separate
        # ``_bound_state_store_factory`` below so normal workflows keep their
        # workspace-scoped stores (I1).
        self.state_store_factory = state_store_factory
        self._bound_state_store_factory: object | None = None
        self._bound_workflow_factories: dict[str, object] = {}
        self._bound_loop_builder = bound_loop_builder
        self._bindings: dict[str, RunBinding] = {}
        self._restricted_persistence_errors: dict[str, dict[str, Any]] = {}
        self._bound_workflows: set[str] = set()
        self._bound_contexts: dict[str, object] = {}
        self.config = config
        self.workspace_policy = workspace_policy or WorkspacePolicy()
        #: Conservative static lower bound for the mode clamp, used when the
        #: execution context carries no ceiling (see ``_parent_mode``). It is a
        #: *static* value on purpose: the previous ``parent_mode_provider``
        #: callback was overwritten by every subagent loop construction, which
        #: made concurrent nodes clobber each other's bound (issue #255).
        self.parent_mode = parent_mode
        self.cost_ledger = cost_ledger
        self.sandbox = sandbox
        self._sessions: dict[str, SubagentSessionRecord] = {}
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._run_waiters: dict[str, asyncio.Event] = {}
        self._pending: deque[_QueueItem] = deque()
        # Concurrency / nesting-depth / cumulative-spawn guardrails (decisions
        # D2/D5; reference: Codex max_threads queueing, Claude Code #68110 /
        # #69206 unbounded burn). ``max_concurrent_runs`` stays accepted as a
        # legacy alias for ``max_active``.
        guardrails = getattr(config, "subagents", None) if config is not None else None
        self.max_active = max_active if max_active is not None else (
            max_concurrent_runs
            if max_concurrent_runs is not None
            else getattr(guardrails, "max_active", 5)
        )
        self.max_queued_runs = (
            max_queued_runs
            if max_queued_runs is not None
            else getattr(guardrails, "max_queued_runs", 20)
        )
        self.max_spawns = (
            max_spawns
            if max_spawns is not None
            else getattr(guardrails, "max_spawns", 200)
        )
        self.max_depth = (
            max_depth
            if max_depth is not None
            else getattr(guardrails, "max_depth", 3)
        )
        self._permits = _ExecutionPermits(self.max_active)
        self._spawn_count = 0
        # Workflow identity (change ``workflow-dsl-scheduler``, D8/Q6): a workflow
        # run owns its own cumulative-spawn bucket, so a long-lived manager no
        # longer accumulates every spawn into one lifetime counter. Runs with no
        # workflow in context keep the C1 manager-lifetime semantics.
        self._workflow_spawn_counts: dict[str, int] = {}
        self._workflow_spawn_limits: dict[str, int] = {}
        # Guardrail rejection/degradation counters (change
        # ``benchmark-workflow-replay``, D4/Q3). Same bucketing as the spawn
        # counts: a workflow in context owns the entry, otherwise the counts
        # fall back to the manager lifetime. Instrumentation only — the
        # counters sit inside existing branches, they do not add execution
        # paths. Kinds: ``depth_capped`` (spawn tools withdrawn at max_depth)
        # and ``spawn_budget`` (``_check_spawn_budget`` rejected a spawn).
        self._workflow_rejection_counts: dict[str, dict[str, int]] = {}
        self._rejection_counts: dict[str, int] = {}
        # Workflow registry (grill Q1: manager-scoped, in-memory; persistence for
        # benchmark replay belongs to C5).
        self._workflows: dict[str, object] = {}
        # Workflow 图事件 sink（change ``workflow-graph-visualization``，Q1/Q3）：
        # web 层在 ``_create_session`` 时注入一个 session 级 forwarder，调度器在
        # 节点迁移处调用它推 ``workflow_started``/``workflow_snapshot``。
        # **约定**：sink 是同步可调用对象 ``(event_type, data) -> None``，且自身
        # 吞掉发送异常——调度器侧还会再包一层 try/except（Q11：调用 sink 永不抛）。
        # 没有 sink 的路径（benchmark / 纯后端调用）天然静默，这正是 Q3 选的
        # 「按有没有 sink 分」口径。
        self.graph_sink: "Callable[[str, dict], None] | None" = None
        self._snapshot_store_impl: SubagentSnapshotStore | None = None
        # Workflow result stores, keyed by workflow_id (change
        # ``workflow-result-aggregation``): results live in their own subtree,
        # never in the checkpoint namespace (grill decision 1).
        self._workflow_stores: dict[str, WorkflowStore] = {}
        #: Per-run daily-budget reservations held between dispatch and run
        #: cleanup (queued/cancelled runs release them via ``_release_run_budget``).
        self._run_budget_reservations: dict[str, object] = {}
        self._dispatch_tool_tokens_cache: dict[AgentMode, int] = {}
        # Supervisor S2: busy-worker inbox (opt-in rollback switch; default off
        # preserves the historical "already has an active run" RuntimeError).
        self.worker_inbox_enabled = bool(worker_inbox_enabled)
        self.worker_inbox_max_size = (
            worker_inbox_max_size
            if worker_inbox_max_size is not None
            else self.max_queued_runs
        )
        self._inboxes: dict[str, deque[WorkerInboxItem]] = {}
        self._inbox_counter = 0
        self._drained_inbox: list[dict] = []
        self._run_listeners: list[Callable[[SubagentSessionRecord, SubagentRunRecord], None]] = []

    @property
    def max_concurrent_runs(self) -> int:
        """Legacy alias for ``max_active`` (pre-queue attribute name)."""
        return self.max_active

    @property
    def _permit_holders(self) -> frozenset[str]:
        """Run ids currently holding an execution permit (introspection/tests)."""
        return self._permits.holders

    def configure_runtime(
        self,
        *,
        llm: "LLM | None" = None,
        config: "AsterwyndConfig | None" = None,
        workspace_policy: WorkspacePolicy | None = None,
    ) -> None:
        if llm is not None:
            self.llm = llm
        if config is not None:
            self.config = config
        if workspace_policy is not None:
            self.workspace_policy = workspace_policy

    def configure_bound_runtime(
        self,
        *,
        resolve_model: Callable[[str], object] | None = None,
        state_store_factory: object | None = None,
        bound_loop_builder: Callable[..., object] | None = None,
        bindings: list[RunBinding] | tuple[RunBinding, ...] | None = None,
    ) -> None:
        """Inject trusted runtime hooks for bound deliberation runs.

        Keeps ``manager.llm`` untouched: restricted runs resolve their own
        per-binding model via ``resolve_model`` and build a whitelist loop via
        the trusted ``bound_loop_builder``.
        """
        if resolve_model is not None:
            self.resolve_model = resolve_model
        if state_store_factory is not None:
            # Do NOT overwrite ``self.state_store_factory`` on a shared
            # main-session manager: that would redirect ordinary workflows and
            # snapshots into the deliberation state root.  Bound workflows are
            # selected per workflow_id by ``_workflow_store``.
            self._bound_state_store_factory = state_store_factory
        if bound_loop_builder is not None:
            self._bound_loop_builder = bound_loop_builder
        if bindings is not None:
            self.register_bindings(bindings)

    def register_bindings(self, bindings) -> None:
        for binding in bindings:
            parsed = binding if isinstance(binding, RunBinding) else parse_run_binding(binding)
            existing = self._bindings.get(parsed.binding_id)
            if existing is not None and existing.digest != parsed.digest:
                raise ValueError(
                    f"binding_id {parsed.binding_id!r} already registered with different content"
                )
            self._bindings[parsed.binding_id] = parsed

    def get_binding(self, binding_id: str) -> RunBinding | None:
        return self._bindings.get(binding_id)

    def register_bound_context(self, workflow_id: str, context: object) -> None:
        self._bound_contexts[workflow_id] = context
        self._bound_workflows.add(workflow_id)

    def get_bound_context(self, workflow_id: str | None) -> object | None:
        if not workflow_id:
            return None
        return self._bound_contexts.get(workflow_id)

    def remove_bound_context(self, workflow_id: str) -> None:
        self._bound_contexts.pop(workflow_id, None)

    def register_bound_workflow(self, workflow_id: str, *, store_factory: object | None = None) -> None:
        self._bound_workflows.add(workflow_id)
        if store_factory is not None:
            # Keep per-workflow ownership so multiple bound scopes sharing one
            # manager never redirect each other's workflow/protected stores.
            self._bound_workflow_factories[workflow_id] = store_factory
            self._bound_state_store_factory = store_factory

    def release_bound_workflow(
        self,
        workflow_id: str,
        *,
        binding_ids: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        """Release per-workflow bound context, bindings and cached stores (I2).

        The persisted state remains in the bound StateStoreFactory; the
        manager only drops in-memory references so long-lived Web/main-session
        processes do not accumulate snapshots and plans per deliberation.
        """
        self._bound_contexts.pop(workflow_id, None)
        self._bound_workflows.discard(workflow_id)
        self._bound_workflow_factories.pop(workflow_id, None)
        ids: set[str] = set(binding_ids or ())
        prefix = f"b_{workflow_id}_"
        for binding_id in list(self._bindings):
            if binding_id in ids or binding_id.startswith(prefix):
                self._bindings.pop(binding_id, None)
        self._workflow_stores.pop(workflow_id, None)
        scheduler = self._workflows.get(workflow_id)
        release = getattr(scheduler, "release_bound_resources", None)
        if callable(release):
            try:
                release()
            except Exception:  # noqa: BLE001 - cleanup is best effort
                pass

    def reserve_bound_llm_call(self, *, workflow_id: str, tokens: int, cost_usd: float):
        scheduler = self._workflows.get(workflow_id)
        reserve = getattr(scheduler, "reserve_llm_call", None)
        if callable(reserve):
            return reserve(tokens=tokens, cost_usd=cost_usd)
        return None

    def release_bound_llm_call(self, *, workflow_id: str, reservation_id: str | None) -> None:
        scheduler = self._workflows.get(workflow_id)
        release = getattr(scheduler, "release_llm_call", None)
        if callable(release):
            release(reservation_id)

    def is_bound_workflow(self, workflow_id: str) -> bool:
        if workflow_id in self._bound_workflows or workflow_id in self._bound_workflow_factories:
            return True
        for factory in (self._bound_state_store_factory, self.state_store_factory):
            if factory is None or not hasattr(factory, "is_bound_workflow"):
                continue
            try:
                if bool(factory.is_bound_workflow(workflow_id)):
                    return True
            except Exception:  # noqa: BLE001
                return True
        if workflow_id in self._workflows:
            scheduler = self._workflows.get(workflow_id)
            return bool(getattr(scheduler, "_bound", False))
        return False

    def _store_factory_for_workflow(self, workflow_id: str):
        """Pick the store factory by workflow ownership, never globally (I1)."""
        owner_factory = self._bound_workflow_factories.get(workflow_id)
        if owner_factory is not None:
            return owner_factory
        if self.is_bound_workflow(workflow_id):
            return self._bound_state_store_factory or self.state_store_factory
        return self.state_store_factory

    def create_subagent(
        self,
        *,
        name: str,
        description: str = "",
        mode: str | AgentMode | None = None,
        binding_id: str | None = None,
        participant_id: str | None = None,
        restricted: bool = False,
    ) -> dict:
        # Only the cumulative spawn budget rejects session creation: the depth
        # guard stays on the run paths (defensive fail-fast, decision D4 —
        # normally the spawn tools are already withdrawn at max depth), and
        # counting from creation is what stops 空建 session 刷爆 (decision Q5).
        self._check_spawn_budget()
        requested_mode = self._parent_mode() if mode is None else (
            mode if isinstance(mode, AgentMode) else parse_agent_mode(mode)
        )
        effective_mode = self._clamp_mode(requested_mode)
        subagent_id = uuid.uuid4().hex[:8]
        session = SubagentSessionRecord(
            subagent_id=subagent_id,
            name=name,
            description=description,
            mode=effective_mode,
            status="idle",
            messages=[system_message("你是一个受限的子 agent。按任务目标完成工作并汇报结果。")],
            parent_run_id=current_run_id(),
            workflow_id=current_workflow_id(),
            node_id=current_node_id(),
            depth=current_spawn_depth() + 1,
            binding_id=binding_id,
            model_key=(self._bindings.get(binding_id).llm.model_key if binding_id and binding_id in self._bindings and self._bindings[binding_id].llm is not None else None),
            participant_id=participant_id,
            restricted=bool(restricted or binding_id is not None),
        )
        self._sessions[subagent_id] = session
        self._count_spawn()
        return session.to_summary_dict()

    def list_subagents(self) -> list[dict]:
        return [session.to_summary_dict() for session in self._sessions.values()]

    def get_subagent(self, subagent_id: str) -> dict | None:
        session = self._sessions.get(subagent_id)
        if session is None:
            return None
        data = session.to_summary_dict()
        data["description"] = session.description
        return data

    def find_run(self, subagent_id: str, run_id: str) -> SubagentRunRecord | None:
        """Look up a run record without raising (used for live status polling)."""
        session = self._sessions.get(subagent_id)
        if session is None:
            return None
        for run in session.runs:
            if run.run_id == run_id:
                return run
        return None

    def active_run(self, subagent_id: str) -> SubagentRunRecord | None:
        """该 session 当前 active 的 run 记录（无则 None）。"""
        session = self._sessions.get(subagent_id)
        if session is None or session.active_run_id is None:
            return None
        return self.find_run(subagent_id, session.active_run_id)

    def attribution_for(self, subagent_id: str) -> dict | None:
        """loop 层 cost 记账的归因键（grill 决策 4：一次查表）。

        ``session_id`` 传的就是 ``session.subagent_id``，而 ``SubagentSessionRecord``
        自带 ``workflow_id``/``node_id``；图距与 edge 是**run 级**事实，从当前活跃 run
        读（``current_run_id()`` 在 run 执行上下文里可用，取的是本 run 的记录）。

        不是 workflow 内的调用（根 loop / 普通 spawn）返回 ``None``——归因键全缺省时
        ``CostLedger.record`` 的三维账单行为与改造前逐字节一致。
        """
        session = self._sessions.get(subagent_id)
        if session is None or session.workflow_id is None:
            return None
        run = self.active_run(subagent_id)
        if run is None:
            run_id = current_run_id()
            run = self.find_run(subagent_id, run_id) if run_id else None
        return {
            "workflow_id": session.workflow_id,
            "node_id": session.node_id,
            "graph_distance": getattr(run, "graph_distance", None),
            "edge": getattr(run, "edge", None),
            "run_id": getattr(run, "run_id", None),
            "participant_id": getattr(run, "participant_id", None) or session.participant_id,
        }

    def check_daily_budget(self, *, label: str | None = None) -> None:
        """全局 USD 日预算准入检查（无 ledger / 上限 0 时无操作）。"""
        ledger = self.cost_ledger
        if ledger is None:
            return
        checker = getattr(ledger, "check_daily_budget", None)
        if callable(checker):
            checker(label=label)

    def _tool_schema_tokens(self, mode: AgentMode, binding: RunBinding | None = None) -> int:
        if binding is not None:
            # Restricted loops only carry a small whitelist; never build the
            # default full registry or reuse its cached token count.
            return 512
        cached = self._dispatch_tool_tokens_cache.get(mode)
        if cached is not None:
            return cached
        tokens = 0
        try:
            # Build the same registry surface as the real subagent loop (including
            # the dynamically registered subagent/todo/background tools) so the
            # dispatch estimate matches AgentLoop._estimate_call_reserve_usd().
            loop = self._build_subagent_loop(mode)
            schemas = loop.tool_registry.get_all_schemas()
            tokens = len(str(schemas)) // 4
        except Exception:  # noqa: BLE001 - 估算失败只按消息文本估算
            tokens = 0
        self._dispatch_tool_tokens_cache[mode] = tokens
        return tokens

    def _dispatch_prompt_tokens(
        self,
        task: str,
        *,
        session: SubagentSessionRecord | None = None,
        mode: AgentMode | None = None,
        binding: RunBinding | None = None,
    ) -> int:
        if binding is not None:
            # Restricted runs do not inject ASTER.md/memory/tool index; estimate
            # only the restricted system prompt, task and whitelist schemas.
            prompt_text = str(task or "")
            return max(len(prompt_text) // 4, 1) + self._tool_schema_tokens(
                mode or AgentMode.READ_ONLY, binding
            )
        try:
            from agent.context.sources import _render_system_prompt
            from agent.memory.manager import _count_tokens
        except Exception:  # pragma: no cover - defensive
            _render_system_prompt = None  # type: ignore[assignment]

            def _count_tokens(text: str) -> int:
                return len(text) // 4
        existing_texts: list[str] = []
        if session is not None:
            for message in getattr(session, "messages", []) or []:
                content = getattr(message, "content", "")
                if isinstance(content, str):
                    existing_texts.append(content)
        else:
            # 预扣发生在 create_subagent 之前时还没有 session；其首条消息
            # 固定是受限子 agent 的 system message，估算必须包含它，避免
            # 预扣额略小于实际首轮 prompt 导致 run 启动后才被补扣拒绝。
            existing_texts.append(
                "你是一个受限的子 agent。按任务目标完成工作并汇报结果。"
            )
        system_text = (
            _render_system_prompt(str(self.workspace_policy.workspace_root))
            if _render_system_prompt is not None
            else ""
        )
        prompt_text = "\n".join([system_text, *existing_texts, str(task or "")])
        try:
            tokens = int(_count_tokens(prompt_text or " "))
        except Exception:  # noqa: BLE001
            tokens = len(prompt_text) // 4
        return max(tokens, 1) + self._tool_schema_tokens(mode or self.parent_mode)

    def estimate_dispatch_reserve_usd(
        self,
        task: str,
        *,
        session: SubagentSessionRecord | None = None,
        mode: AgentMode | None = None,
        binding: RunBinding | None = None,
    ) -> float:
        ledger = self.cost_ledger
        if ledger is None:
            return 0.0
        if float(getattr(ledger, "daily_usd_limit", 0.0) or 0.0) <= 0:
            return 0.0
        if binding is not None and binding.llm is not None:
            model = str(binding.llm.model or "unknown")
        else:
            model = str(getattr(self.llm, "model", "unknown") or "unknown")
        return estimate_call_reserve_usd(
            model,
            self._dispatch_prompt_tokens(task, session=session, mode=mode, binding=binding),
            reserve_usd_per_call=float(
                getattr(ledger, "reserve_usd_per_call", 0.0) or 0.0
            ),
        )

    def check_dispatch_affordable(
        self,
        task: str,
        *,
        session: SubagentSessionRecord | None = None,
        mode: AgentMode | None = None,
        label: str | None = None,
        binding: RunBinding | None = None,
    ) -> None:
        """Pre-dispatch estimate check (does not hold a reservation)."""
        ledger = self.cost_ledger
        if ledger is None:
            return
        if float(getattr(ledger, "daily_usd_limit", 0.0) or 0.0) <= 0:
            return
        amount = self.estimate_dispatch_reserve_usd(task, session=session, mode=mode, binding=binding)
        checker = getattr(ledger, "check_daily_budget", None)
        if not callable(checker):
            return
        try:
            checker(requested_usd=amount, label=label)
        except TypeError:  # pragma: no cover - stub ledger compatibility
            checker(label=label)

    def reserve_dispatch_budget(
        self,
        task: str,
        *,
        session: SubagentSessionRecord | None = None,
        mode: AgentMode | None = None,
        label: str | None = None,
        binding: RunBinding | None = None,
    ):
        ledger = self.cost_ledger
        if ledger is None:
            return None
        if float(getattr(ledger, "daily_usd_limit", 0.0) or 0.0) <= 0:
            return None
        reserver = getattr(ledger, "reserve_daily_usd", None)
        if not callable(reserver):
            return None
        amount = self.estimate_dispatch_reserve_usd(task, session=session, mode=mode, binding=binding)
        return reserver(amount, label=label or "subagent")

    def _remember_run_reservation(self, run_id: str, reservation) -> None:
        if reservation is not None:
            self._run_budget_reservations[run_id] = reservation

    def _release_run_budget(self, run_id: str) -> None:
        reservation = self._run_budget_reservations.pop(run_id, None)
        if reservation is None:
            return
        self._release_reservation_obj(reservation)

    def _release_reservation_obj(self, reservation) -> None:
        """Release one reservation token (idempotent)."""
        if reservation is None:
            return
        ledger = self.cost_ledger
        if ledger is None:
            return
        releaser = getattr(ledger, "release_daily_reservation", None)
        if callable(releaser):
            releaser(reservation)

    def _run_is_tracked_live(self, run_id: str) -> bool:
        """True while ``run_id`` is queued or executing in this manager."""
        if run_id in self._active_tasks:
            return True
        return any(item.run.run_id == run_id for item in self._pending)

    def _handle_enqueue_failure(
        self, session: SubagentSessionRecord, run: SubagentRunRecord
    ) -> None:
        """Handle an exception escaping ``_enqueue_run``.

        ``run_subagent(wait=True, timeout_s=...)`` raises ``TimeoutError`` when
        the caller's wait expires; the run itself keeps queued/running and MUST
        keep its reservation (ownership transfers to the live run, whose
        terminal cleanup releases it).  Only a genuinely unqueued/dangling run
        is rolled back here.
        """
        if run.status in TERMINAL_RUN_STATUSES:
            # Normal terminal cleanup already released its reservation.
            self._release_run_budget(run.run_id)
            return
        if self._run_is_tracked_live(run.run_id):
            return
        self._release_run_budget(run.run_id)
        if session.active_run_id == run.run_id:
            session.active_run_id = None
            session.status = "idle"
        try:
            session.runs.remove(run)
        except ValueError:
            pass
        if (
            session.messages
            and session.messages[-1].role == "user"
            and session.messages[-1].content == run.task
        ):
            session.messages.pop()
        waiter = self._run_waiters.pop(run.run_id, None)
        if waiter is not None:
            waiter.set()

    def _discard_empty_subagent(self, subagent_id: str) -> bool:
        """Rollback a just-created session that never got a run.

        Used by workflow dispatch when pre-create reservation / admission fails
        after ``create_subagent``; removes the orphan session and rolls back
        the spawn-count charged at creation.  Sessions with any run record or
        active run are left untouched.
        """
        session = self._sessions.get(subagent_id)
        if session is None:
            return False
        if session.runs or session.active_run_id is not None:
            return False
        self._sessions.pop(subagent_id, None)
        workflow_id = getattr(session, "workflow_id", None)
        if workflow_id is None:
            if self._spawn_count > 0:
                self._spawn_count -= 1
        else:
            used = self._workflow_spawn_counts.get(workflow_id, 0)
            if used > 0:
                self._workflow_spawn_counts[workflow_id] = used - 1
        return True

    def check_workflow_budget_before_llm(self) -> None:
        """loop 调用 LLM 前的 workflow 四维预算 preflight（无 workflow 身份时无操作）。

        真正超限时由调度器置粘性 stop_new 并抛 ``WorkflowBudgetExceeded``，保证下一次
        provider 调用不会发生；异常在 ``_run_loop`` 被映射为 run 的 ``budget_exceeded``。
        """
        workflow_id = current_workflow_id()
        if workflow_id is None:
            return
        scheduler = self._workflows.get(workflow_id)
        checker = getattr(scheduler, "preflight_llm_call_budget", None)
        if callable(checker):
            checker()

    def record_workflow_llm_usage(
        self,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        """把一次 LLM 调用累加进当前 workflow 的四维度预算账本（Q6 方案 B）。

        根 loop（``current_workflow_id()`` 为 None）不记——workflow 预算只对 workflow
        run 生效。workflow 身份经 ``copy_context()`` 随入队快照固定，执行期读取正确。
        """
        workflow_id = current_workflow_id()
        if workflow_id is None:
            return
        scheduler = self._workflows.get(workflow_id)
        record = getattr(scheduler, "record_llm_usage", None)
        if record is None:
            return
        record(
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        )

    # -- workflow registry / spawn buckets (change workflow-dsl-scheduler) ---

    def register_workflow(self, scheduler: object) -> None:
        self._workflows[getattr(scheduler, "workflow_id")] = scheduler

    def get_workflow(self, workflow_id: str) -> object | None:
        return self._workflows.get(workflow_id)

    def list_workflows(self) -> list[str]:
        return list(self._workflows)

    def register_workflow_bucket(self, workflow_id: str, limit: int) -> None:
        """Open the cumulative-spawn bucket owned by one workflow run (Q6).

        ``limit`` is calibrated by the scheduler to ``max_runs * 2`` so the
        spawn bucket (1 create + 1 run per subagent run) can never fire before
        the workflow's own run gate — otherwise a graph could die of
        "spawn budget exceeded" while still inside its declared run budget.
        """
        self._workflow_spawn_counts[workflow_id] = 0
        self._workflow_spawn_limits[workflow_id] = limit

    def release_workflow_bucket(self, workflow_id: str) -> None:
        self._workflow_spawn_counts.pop(workflow_id, None)
        self._workflow_spawn_limits.pop(workflow_id, None)
        # Rejection counts are snapshotted into the envelope before this runs
        # (same reason as the spawn counts — the bucket is gone afterwards).
        self._workflow_rejection_counts.pop(workflow_id, None)

    def spawn_count(self) -> int:
        """Spawns charged in the current context's bucket (introspection/tests)."""
        workflow_id = current_workflow_id()
        if workflow_id is None:
            return self._spawn_count
        return self._workflow_spawn_counts.get(workflow_id, 0)

    def spawn_count_for(self, workflow_id: str) -> int:
        """Spawns charged to an explicit workflow bucket (no ambient context).

        The benchmark collector reads this *inside* ``scheduler.run()``, before
        the bucket is released — afterwards ``spawn_count()`` would fall back to
        the manager-lifetime counter, a different quantity entirely.
        """
        return self._workflow_spawn_counts.get(workflow_id, 0)

    def _count_rejection(self, kind: str) -> None:
        """Record one guardrail rejection/degradation (change C5, D4/Q3).

        Mirrors :meth:`_count_spawn`'s bucketing so a per-workflow figure exists
        without a new execution path: the increment sits inside the branch that
        already decided to reject or withdraw.
        """
        workflow_id = current_workflow_id()
        if workflow_id is None:
            self._rejection_counts[kind] = self._rejection_counts.get(kind, 0) + 1
            return
        bucket = self._workflow_rejection_counts.setdefault(workflow_id, {})
        bucket[kind] = bucket.get(kind, 0) + 1

    def rejection_counts_for(self, workflow_id: str) -> dict[str, int]:
        """Per-workflow rejection counts, keyed by kind (``depth_capped`` etc.)."""
        return dict(self._workflow_rejection_counts.get(workflow_id, {}))

    # ------------------------------------------------------------------
    # Worker inbox (Supervisor S2)
    # ------------------------------------------------------------------

    def add_run_listener(
        self, listener: Callable[[SubagentSessionRecord, SubagentRunRecord], None]
    ) -> None:
        """Register a synchronous terminal-run listener (called at most once/run)."""
        self._run_listeners.append(listener)

    def remove_run_listener(self, listener) -> None:
        if listener in self._run_listeners:
            self._run_listeners.remove(listener)

    def _notify_run_terminal(
        self, session: SubagentSessionRecord, run: SubagentRunRecord
    ) -> None:
        if run._terminal_notified:
            return
        run._terminal_notified = True
        for listener in list(self._run_listeners):
            try:
                listener(session, run)
            except Exception:  # noqa: BLE001 - observability must not break run lifecycle
                logger.warning(
                    "Subagent run listener failed run_id=%s", run.run_id, exc_info=True
                )

    def enqueue_worker_inbox(
        self,
        subagent_id: str,
        content: str,
        *,
        source: str = "inbox",
        thread_id: str | None = None,
        actor_run_id: str | None = None,
        dedupe_key: str | None = None,
    ) -> WorkerInboxItem | None:
        """Append a follow-up to a worker's bounded inbox; None when full."""
        self._require_session(subagent_id)
        if not content:
            return None
        inbox = self._inboxes.setdefault(subagent_id, deque())
        if len(inbox) >= self.worker_inbox_max_size:
            return None
        self._inbox_counter += 1
        item = WorkerInboxItem(
            item_id=f"inbox-{self._inbox_counter}",
            content=content,
            source=source or "inbox",
            thread_id=thread_id,
            actor_run_id=actor_run_id,
            dedupe_key=dedupe_key,
        )
        inbox.append(item)
        return item

    def inbox_items(self, subagent_id: str) -> list[WorkerInboxItem]:
        return list(self._inboxes.get(subagent_id, ()))

    def inbox_size(self, subagent_id: str) -> int:
        return len(self._inboxes.get(subagent_id, ()))

    def drain_worker_inbox(self, subagent_id: str) -> list[WorkerInboxItem]:
        """Pop all pending inbox items for ``subagent_id`` (drain at iteration top)."""
        inbox = self._inboxes.get(subagent_id)
        if not inbox:
            return []
        items = list(inbox)
        inbox.clear()
        for item in items:
            self._drained_inbox.append(
                {
                    "subagent_id": subagent_id,
                    "item_id": item.item_id,
                    "source": item.source,
                    "thread_id": item.thread_id,
                    "content_preview": item.content[:200],
                }
            )
        if len(self._drained_inbox) > 200:
            del self._drained_inbox[:-200]
        return items

    def drain_worker_inbox_for_run(self, run_id: str) -> list[WorkerInboxItem]:
        for subagent_id, session in self._sessions.items():
            if session.active_run_id == run_id:
                return self.drain_worker_inbox(subagent_id)
            for run in session.runs:
                if run.run_id == run_id and run.status == "running":
                    return self.drain_worker_inbox(subagent_id)
        return []

    def drained_inbox_history(self) -> list[dict]:
        return list(self._drained_inbox)

    def _promote_inbox_after_run(
        self,
        session: SubagentSessionRecord,
        finished_run: SubagentRunRecord,
    ) -> SubagentRunRecord | None:
        """Deterministically process inbox items left when a run terminates.

        A busy-worker message can be queued during the active run's *final*
        LLM call; an ``end_turn`` response ends the loop without another
        iteration, so an iteration-top-only drain would strand the item
        forever.  On every terminal state, drain the bounded inbox and start
        one follow-up run on the same worker session (preserving order, depth
        and parent identity) with ``Message(source="inbox")``.  If the
        follow-up cannot be admitted/reserved, record a terminal run so
        listeners/Thread receive an explicit failure instead of a silently
        lost queued message.  Returns the follow-up run when created.
        """
        if not self.worker_inbox_enabled:
            return None
        if session.active_run_id is not None:
            return None
        items = self.drain_worker_inbox(session.subagent_id)
        if not items:
            return None
        task = "\n\n".join(item.content for item in items if item.content).strip()
        if not task:
            return None
        budget_defaults = getattr(self.config, "subagents", None) if self.config else None
        max_tokens = (
            finished_run.max_tokens
            if finished_run.max_tokens is not None
            else getattr(budget_defaults, "default_max_tokens", None)
        )
        max_time_s = (
            finished_run.max_time_s
            if finished_run.max_time_s is not None
            else getattr(budget_defaults, "default_max_time_s", None)
        )
        followup = SubagentRunRecord(
            run_id=new_run_id(),
            task=task,
            status="queued",
            max_tokens=max_tokens,
            max_time_s=max_time_s,
            parent_run_id=finished_run.parent_run_id,
            workflow_id=finished_run.workflow_id,
            node_id=finished_run.node_id,
            depth=finished_run.depth,
            edge=finished_run.edge,
            graph_distance=finished_run.graph_distance,
        )
        try:
            reservation = self.reserve_dispatch_budget(
                task,
                session=session,
                mode=session.mode,
                label=f"subagent-inbox:{session.subagent_id}",
            )
        except DailyBudgetExceeded as exc:
            session.runs.append(followup)
            self._mark_budget_exceeded(
                session, followup, "daily_usd", None, reason=str(exc)
            )
            return followup
        except Exception as exc:  # noqa: BLE001 - surface failure, never swallow
            session.runs.append(followup)
            self._mark_failed(
                session,
                followup,
                str(exc),
                TraceRecorder(task_id=session.subagent_id),
            )
            return followup
        followup.budget_reservation = reservation
        session.runs.append(followup)
        self._remember_run_reservation(followup.run_id, reservation)
        session.active_run_id = followup.run_id
        session.status = "running"
        session.messages.append(
            Message(role="user", content=task, source="inbox")
        )
        waiter = asyncio.Event()
        self._run_waiters[followup.run_id] = waiter
        self._pending.append(
            _QueueItem(
                session=session,
                run=followup,
                context=copy_context(),
                resume_snapshot=None,
            )
        )
        self._pump_queue()
        if self._take_back_if_queue_full(session, followup):
            # ``_take_back_if_queue_full`` removed the run/released its budget;
            # notify listeners so Supervisor Threads record an explicit failure.
            self._notify_run_terminal(session, followup)
        return followup

    async def run_subagent(
        self,
        *,
        subagent_id: str,
        task: str,
        wait: bool = False,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
        max_time_s: float | None = None,
        edge: str | None = None,
        budget_reservation: object | None = None,
        source: str = "user",
        thread_id: str | None = None,
        actor_run_id: str | None = None,
        dedupe_key: str | None = None,
        binding_id: str | None = None,
        binding: RunBinding | None = None,
        participant_id: str | None = None,
    ) -> dict:
        reservation = budget_reservation
        resolved_binding: RunBinding | None = None
        if binding is not None:
            resolved_binding = binding if isinstance(binding, RunBinding) else parse_run_binding(binding)
            binding_id = resolved_binding.binding_id
        elif binding_id is not None:
            resolved_binding = self._bindings.get(binding_id)
        if binding_id is not None and resolved_binding is None:
            raise ValueError(f"unknown run binding: {binding_id!r}")
        if resolved_binding is not None:
            if binding_id not in self._bindings:
                self.register_bindings([resolved_binding])
            participant_id = participant_id or resolved_binding.participant_id
            if resolved_binding.limits.max_tokens > 0:
                max_tokens = resolved_binding.limits.max_tokens
            if resolved_binding.limits.max_time_s > 0:
                max_time_s = resolved_binding.limits.max_time_s
        try:
            session = self._require_session(subagent_id)
            # 准入层（仍 fail-fast）：同 session 已有 active run 时：
            # - 默认（worker_inbox_enabled=False）保持既有行为：抛 RuntimeError；
            # - Supervisor S2 开启后：忙时写入 Worker inbox，由运行中 AgentLoop
            #   下一轮 iteration 顶部 drain（不再 raise）。
            if session.active_run_id is not None:
                if not self.worker_inbox_enabled:
                    raise RuntimeError(f"subagent {subagent_id} already has an active run")
                active = self.active_run(subagent_id)
                item = self.enqueue_worker_inbox(
                    subagent_id,
                    task,
                    # Busy-worker delivery happens through the Worker inbox:
                    # provenance is always ``inbox`` (never confused with a
                    # real user message after persistence/resume).
                    source="inbox",
                    thread_id=thread_id,
                    actor_run_id=actor_run_id,
                    dedupe_key=dedupe_key,
                )
                if item is None:
                    return {
                        "subagent_id": subagent_id,
                        "run_id": active.run_id if active is not None else None,
                        "status": "queue_full",
                        "reason": (
                            f"worker inbox is full ({self.worker_inbox_max_size}/"
                            f"{self.worker_inbox_max_size}); wait for the active run "
                            "to drain it before sending more"
                        ),
                        "queued": False,
                    }
                position = self.inbox_size(subagent_id)
                return {
                    "subagent_id": subagent_id,
                    "run_id": active.run_id if active is not None else None,
                    "active_run_id": active.run_id if active is not None else None,
                    "status": "inbox_queued",
                    "queued": True,
                    "inbox_item_id": item.item_id,
                    "inbox_position": position,
                    "source": item.source,
                    "thread_id": item.thread_id,
                }
            self._check_admission(check_daily_budget=reservation is None)
            if reservation is None:
                reserve_kwargs = dict(
                    task=task,
                    session=session,
                    mode=session.mode,
                    label=f"subagent:{subagent_id}",
                )
                if resolved_binding is not None:
                    reserve_kwargs["binding"] = resolved_binding
                reservation = self.reserve_dispatch_budget(**reserve_kwargs)

            if resolved_binding is not None:
                session.binding_id = resolved_binding.binding_id
                session.model_key = (
                    resolved_binding.llm.model_key if resolved_binding.llm is not None else None
                )
                session.participant_id = participant_id or resolved_binding.participant_id
                session.restricted = True
                if session.workflow_id:
                    self._bound_workflows.add(session.workflow_id)

            budget_defaults = getattr(self.config, "subagents", None) if self.config else None
            run = self._new_run(
                session,
                task,
                max_tokens=(
                    max_tokens
                    if max_tokens is not None
                    else getattr(budget_defaults, "default_max_tokens", None)
                ),
                max_time_s=(
                    max_time_s
                    if max_time_s is not None
                    else getattr(budget_defaults, "default_max_time_s", None)
                ),
                edge=edge,
                budget_reservation=reservation,
                binding_id=(
                    resolved_binding.binding_id
                    if resolved_binding is not None
                    else binding_id
                ),
                participant_id=participant_id,
                restricted=bool(resolved_binding is not None or session.restricted),
            )
        except Exception:
            self._release_reservation_obj(reservation)
            raise
        self._remember_run_reservation(run.run_id, reservation)
        try:
            await self._enqueue_run(
                session, run, wait=wait, timeout_s=timeout_s, source=source
            )
        except BaseException:
            self._handle_enqueue_failure(session, run)
            raise
        return self._format_run_envelope(session.subagent_id, run)

    async def resume_subagent(
        self,
        *,
        subagent_id: str,
        task: str,
        run_id: str,
        wait: bool = False,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
        max_time_s: float | None = None,
        budget_reservation: object | None = None,
    ) -> dict:
        """Resume a previously interrupted run from its checkpoint.

        The snapshot is loaded and passed to ``AgentLoop.run(resume_snapshot=...)``
        which rebuilds the transcript and appends a continue marker. The in-flight
        tool call (if any) is retried by the model — resume is transcript-level,
        not stack-level (issue 79, decision D2).
        """
        reservation = budget_reservation
        try:
            session = self._require_session(subagent_id)
            if session.restricted or session.binding_id or any(
                run.restricted or run.binding_id for run in session.runs
            ):
                raise PermissionError(
                    f"restricted_run_not_resumable: run {run_id} belongs to a bound "
                    "deliberation run and cannot be resumed; rerun via a trusted binding"
                )
            if session.active_run_id is not None:
                raise RuntimeError(f"subagent {subagent_id} already has an active run")
            # 累计 spawn 预算最后检查（在快照检查之后，见 Q5 计数语义）。
            snapshot = self._snapshot_store().load(run_id)
            if snapshot is not None and getattr(snapshot, "runtime_fingerprint", None):
                fp = snapshot.runtime_fingerprint if isinstance(snapshot.runtime_fingerprint, dict) else {}
                if fp.get("restricted") or fp.get("binding_id"):
                    raise PermissionError(
                        f"restricted_run_not_resumable: checkpoint for {run_id} is restricted"
                    )
            if snapshot is None:
                raise KeyError(f"no checkpoint found for run {run_id}")
            self._check_admission(check_daily_budget=reservation is None)
            if reservation is None:
                reservation = self.reserve_dispatch_budget(
                    task,
                    session=session,
                    mode=session.mode,
                    label=f"subagent-resume:{subagent_id}",
                )

            budget_defaults = getattr(self.config, "subagents", None) if self.config else None
            run = self._new_run(
                session,
                task,
                max_tokens=(
                    max_tokens
                    if max_tokens is not None
                    else getattr(budget_defaults, "default_max_tokens", None)
                ),
                max_time_s=(
                    max_time_s
                    if max_time_s is not None
                    else getattr(budget_defaults, "default_max_time_s", None)
                ),
                budget_reservation=reservation,
            )
        except Exception:
            self._release_reservation_obj(reservation)
            raise
        self._remember_run_reservation(run.run_id, reservation)
        # Reset the session transcript to system + the continue prompt; the
        # loop's resume path folds the snapshot history back in from the
        # checkpoint and the run worker appends the continue task.
        session.messages = [
            system_message("你是一个受限的子 agent。按任务目标完成工作并汇报结果。")
        ]
        try:
            await self._enqueue_run(
                session,
                run,
                wait=wait,
                timeout_s=timeout_s,
                resume_snapshot=snapshot,
            )
        except BaseException:
            self._handle_enqueue_failure(session, run)
            raise
        return self._format_run_envelope(session.subagent_id, run)

    def _new_run(
        self,
        session: SubagentSessionRecord,
        task: str,
        *,
        max_tokens: int | None,
        max_time_s: float | None,
        edge: str | None = None,
        budget_reservation: object | None = None,
        binding_id: str | None = None,
        participant_id: str | None = None,
        restricted: bool = False,
    ) -> SubagentRunRecord:
        """Create and register a new run record for a session.

        The run starts in ``queued``; ``started_at`` is assigned when the
        queue worker actually begins executing it (decision Q3: queue time is
        not billed against the time budget). ``depth`` and ``parent_run_id``
        are fixed here — at spawn time, in the *spawning* context — so the
        delayed execution of a queued run still knows its logical nesting
        (decision D6).
        """
        run_id = new_run_id()
        run = SubagentRunRecord(
            run_id=run_id,
            task=task,
            status="queued",
            max_tokens=max_tokens,
            max_time_s=max_time_s,
            parent_run_id=current_run_id(),
            workflow_id=current_workflow_id(),
            node_id=current_node_id(),
            depth=current_spawn_depth() + 1,
            # 图距从 contextvar 读（Q13 路径 X）；``edge`` 从调度器派发点透传
            # （决策 6：``_new_run`` 时没有「上游节点」contextvar，推不出来）。
            graph_distance=current_graph_distance(),
            edge=edge,
            budget_reservation=budget_reservation,
            binding_id=binding_id or session.binding_id,
            model_key=session.model_key,
            participant_id=participant_id or session.participant_id,
            restricted=bool(restricted or session.restricted),
        )
        session.runs.append(run)
        return run

    async def _enqueue_run(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
        *,
        wait: bool = False,
        timeout_s: float | None = None,
        resume_snapshot: "SessionSnapshot | None" = None,
        source: str = "user",
    ) -> None:
        """Queue a run for execution, optionally blocking until it terminates.

        ``session.active_run_id`` is claimed here — at enqueue, not at
        execution — so a session cannot be queued twice while it waits (grill
        decision 4). When an execution slot is free the run starts immediately
        and ``run.status`` is ``running`` on return; otherwise it stays
        ``queued`` until a slot frees up. The spawning context is captured at
        enqueue time so a delayed run still sees the parent's ``spawn_depth``
        and message bus (grill decision 2).
        """
        session.active_run_id = run.run_id
        session.status = "running"
        session.messages.append(
            Message(role="user", content=run.task, source=source or "user")
        )
        waiter = asyncio.Event()
        self._run_waiters[run.run_id] = waiter

        self._pending.append(
            _QueueItem(
                session=session,
                run=run,
                context=copy_context(),
                resume_snapshot=resume_snapshot,
            )
        )
        self._pump_queue()
        if self._take_back_if_queue_full(session, run):
            return
        # 计数在真正接单之后：被 queue_full 拒绝的 spawn 不消耗预算。
        self._count_spawn()
        if wait:
            await self._wait_for_run(waiter, timeout_s)

    async def _wait_for_run(
        self,
        waiter: asyncio.Event,
        timeout_s: float | None,
    ) -> None:
        """Block until a run terminates, releasing the waiter's own permit.

        Decision D1 applied to the waiting window itself: the run that is
        blocked here (identified by ``current_run_id``) hands its execution
        permit back for the duration of the wait and reacquires it afterwards,
        so a parent waiting on children it saturated cannot self-starve.
        """
        waiting_run_id = current_run_id()
        suspended = self._permits.suspend(waiting_run_id)
        if suspended:
            # The freed slot is exactly what a queued run was waiting for.
            self._pump_queue()
        try:
            await asyncio.wait_for(waiter.wait(), timeout=timeout_s)
        finally:
            if suspended:
                await self._permits.resume(waiting_run_id)
        if waiter.is_set():
            # 被等的 run 可能刚被惰性跳过（取消/预算），或从未真正入队：
            # 只泵一次，把该 run 从队列中清掉并让出槽位（wait=false 路径的泵
            # 覆盖不到 queue_full 未触发的情形）。
            self._pump_queue()

    def _pump_queue(self) -> None:
        """Start queued runs while execution permits are available.

        Called on every enqueue and on every permit release; both are the only
        state transitions that can unblock the queue, so no background worker
        (and no lost-wakeup race) is needed. Cancelled queued runs are skipped
        lazily here — they keep their queue slot (decision Q7: conservative
        bound) but never execute.
        """
        while self._pending:
            item = self._pending[0]
            if item.run.status in TERMINAL_RUN_STATUSES:
                self._pending.popleft()
                self._cleanup_queued_item(item)
                continue
            if not self._permits.try_acquire(item.run.run_id):
                return
            self._pending.popleft()
            self._start_task(item)

    def _start_task(self, item: _QueueItem) -> None:
        """Mark a run as executing and spawn its task in the captured context.

        The permit was reserved by ``_pump_queue`` immediately before, and the
        run is published to ``_active_tasks`` synchronously, so a cancellation
        always sees a consistent state. ``run.status`` flips to ``running``
        here (not inside the task) so ``run_subagent(wait=false)`` returns
        ``running`` whenever a slot was free at spawn time (decision Q8).

        Permit release (plus waiter wake-up and the queue pump) is bound to the
        *task* via this done-callback, not only to the coroutine body: a task
        cancelled before its first step never enters ``_execute_run``, so its
        ``finally`` never runs. ``release`` is idempotent, so the normal path —
        where ``_execute_run``'s ``finally`` already released — stays a no-op.
        """
        run = item.run
        run.status = "running"
        run.started_at = time.time()
        bg_task = asyncio.create_task(
            self._execute_run_in_context(item), context=item.context
        )
        self._active_tasks[run.run_id] = bg_task
        bg_task.add_done_callback(lambda _: self._on_run_task_done(run.run_id))
        if run.max_time_s is not None:
            # The time budget starts counting at execution, not at enqueue
            # (decision Q3): while queued the run burns no budget. The monitor
            # runs in the run's captured context so its checkpoint can still
            # see the orchestration bus.
            asyncio.create_task(
                self._monitor_run_timeout(item.session, run), context=item.context
            )

    def _on_run_task_done(self, run_id: str) -> None:
        """Task-lifetime teardown for a run (idempotent with ``_execute_run``).

        Runs for every terminal state of the task — including tasks cancelled
        before their first step, where the coroutine body (and its ``finally``)
        never executed. Releasing a permit already released by ``_execute_run``
        is a no-op, so both paths are safe.
        """
        self._release_run_budget(run_id)
        self._active_tasks.pop(run_id, None)
        self._permits.release(run_id)
        waiter = self._run_waiters.pop(run_id, None)
        if waiter is not None:
            waiter.set()
        self._pump_queue()

    async def _execute_run_in_context(self, item: _QueueItem) -> None:
        """Execute a run inside the context captured when it was enqueued.

        The spawning context is replayed as the execution context, then the
        run's explicit ``depth`` and run id are installed (decision D6) so
        nested spawns and the depth-based tool gate read the run's own values
        instead of a possibly-stale contextvar.

        No tokens are reset: the task owns a private copy of the captured
        context, so the values die with the task — and a reset in ``finally``
        would itself raise when the task is torn down outside its context
        (``GeneratorExit`` during ``Task.__del__``).
        """
        set_spawn_depth(item.run.depth)
        set_current_run_id(item.run.run_id)
        await self._execute_run(item.session, item.run, item.resume_snapshot)

    def _take_back_if_queue_full(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
    ) -> bool:
        """Queue overflow (Q1): drop the pending run and report ``queue_full``.

        Checked *after* the pump, so a spawn that started executing (or was
        skipped as cancelled) is never turned into ``queue_full``. A dropped
        run leaves no record — matching the old fail-fast guard — so the
        session is immediately re-runnable.
        """
        if run.status in TERMINAL_RUN_STATUSES:
            return True
        if len(self._pending) <= self.max_queued_runs:
            return False
        for item in list(self._pending):
            if item.run is run:
                self._pending.remove(item)
                break
        run.status = "queue_full"
        run.reason = (
            f"subagent queue is full ({self.max_queued_runs}/{self.max_queued_runs}); "
            "wait for queued runs to finish (GetSubagentRun with wait=true) "
            "before spawning more"
        )
        if session.runs and session.runs[-1] is run:
            session.runs.pop()
        session.active_run_id = None
        session.status = "idle"
        if (
            session.messages
            and session.messages[-1].role == "user"
            and session.messages[-1].content == run.task
        ):
            session.messages.pop()
        self._release_run_budget(run.run_id)
        waiter = self._run_waiters.pop(run.run_id, None)
        if waiter is not None:
            waiter.set()
        return True

    def _cleanup_queued_item(self, item: _QueueItem) -> None:
        """Release a skipped queue item's bookkeeping (waiter already set)."""
        self._release_run_budget(item.run.run_id)
        waiter = self._run_waiters.pop(item.run.run_id, None)
        if waiter is not None:
            waiter.set()

    async def get_subagent_run(
        self,
        *,
        subagent_id: str,
        run_id: str | None = None,
        wait: bool = False,
        timeout_s: float | None = None,
    ) -> dict:
        session = self._require_session(subagent_id)
        run = self._find_run(session, run_id)
        if wait and run.status not in TERMINAL_RUN_STATUSES:
            # .get() + 状态复查：waiter 可能已被 _execute_run 的 finally pop 掉
            # （grill 风险：下标访问会 KeyError）。
            waiter = self._run_waiters.get(run.run_id)
            if waiter is not None:
                await self._wait_for_run(waiter, timeout_s)
        return self._format_run_envelope(session.subagent_id, run)

    async def cancel_subagent_run(
        self,
        *,
        subagent_id: str,
        run_id: str | None = None,
    ) -> dict:
        session = self._require_session(subagent_id)
        run = self._find_run(session, run_id)
        if run.status in TERMINAL_RUN_STATUSES:
            return self._format_run_envelope(session.subagent_id, run)
        if run.status == "queued":
            # Q7：排队 run 不在 _active_tasks，惰性取消——标记终态 + 唤醒 waiter；
            # 该 run 仍占队列名额，worker 出队时跳过。
            self._release_run_budget(run.run_id)
            self._mark_cancelled(session, run, TraceRecorder(task_id=session.subagent_id))
            waiter = self._run_waiters.pop(run.run_id, None)
            if waiter is not None:
                waiter.set()
            return self._format_run_envelope(session.subagent_id, run)
        task = self._active_tasks.get(run.run_id)
        if task is None or task.done():
            return self._format_run_envelope(session.subagent_id, run)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        if run.status == "running":
            self._mark_cancelled(session, run, TraceRecorder(task_id=session.subagent_id))
            waiter = self._run_waiters.pop(run.run_id, None)
            if waiter is not None:
                waiter.set()
        return self._format_run_envelope(session.subagent_id, run)

    def inspect_transcript(
        self,
        *,
        subagent_id: str,
        scope: str = "summary",
        run_id: str | None = None,
        limit: int = 5,
        include_tool_results: bool = False,
    ) -> dict:
        session = self._require_session(subagent_id)
        if session.restricted or session.binding_id or any(
            run.restricted or run.binding_id for run in session.runs
        ):
            latest = session.runs[-1] if session.runs else None
            return {
                "subagent_id": subagent_id,
                "run_id": run_id,
                "scope": scope,
                "status": latest.status if latest is not None else None,
                "restricted": True,
                "summary": (
                    self._safe_restricted_summary(latest)
                    if latest is not None
                    else "deliberation_pass_protected"
                ),
                "summary_truncated": False,
                "messages": [],
                "truncated": False,
                "included_tool_results": False,
                "reason": "restricted_run_safe_projection",
            }
        if scope == "summary":
            latest_run = session.runs[-1] if session.runs else None
            raw_summary = latest_run.summary if latest_run is not None else ""
            # 单条内容截断（issue #213）：summary 是子 agent 的**原始输出**全文
            # （``_complete_run`` 的 ``run.summary = result.content``），不是浓缩件
            # ——它和 recent_messages 的 content 同源同质，必须同一口径。
            summary, summary_truncated = _bounded_content(raw_summary)
            # ``summary`` is empty for a run that has not produced output yet;
            # the run status tells the caller whether that means "still queued"
            # or "already terminal without output" (queueing makes the queued
            # window a common state, so the two must be distinguishable).
            return {
                "subagent_id": subagent_id,
                "run_id": run_id,
                "scope": "summary",
                "status": latest_run.status if latest_run is not None else None,
                "summary": summary,
                "summary_truncated": summary_truncated,
                # ``truncated`` 仍是**条数**语义（本分支恒 False），与单条截断分开。
                "truncated": False,
                "included_tool_results": include_tool_results,
            }

        messages = session.messages
        if not include_tool_results:
            messages = [msg for msg in messages if msg.role != "tool"]
        tail = messages[-limit:]
        return {
            "subagent_id": subagent_id,
            "run_id": run_id,
            "scope": "recent_messages",
            "messages": [
                {
                    "role": msg.role,
                    "tool_call_id": msg.tool_call_id,
                    # 单条 content 与 arguments 同一上限（issue #213）：tools 结果
                    # （一次 Read/Bash 的整份输出）是超长文本最常见的来源。
                    **_bounded_content_message(extract_text(msg.content)),
                    **_project_tool_calls(msg),
                }
                for msg in tail
            ],
            "truncated": len(messages) > limit,
            "included_tool_results": include_tool_results,
        }

    async def _execute_run(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
        resume_snapshot: "SessionSnapshot | None" = None,
    ) -> None:
        trace = TraceRecorder(task_id=session.subagent_id)
        try:
            # The execution permit covers exactly this loop run (decision D1).
            # It is released in the ``finally`` below, the only block every
            # cancel/timeout path is guaranteed to execute — releasing it at
            # the call site would leak a slot whenever the task is cancelled.
            # The slot was reserved synchronously by the queue pump before this
            # task was created; the release is idempotent either way.
            await self._run_loop(session, run, trace, resume_snapshot)
        finally:
            try:
                # Terminal inbox handoff MUST happen before the waiter wakes:
                # a queued busy-worker message must never be stranded when the
                # active run ended with no further iteration (e.g. end_turn).
                self._promote_inbox_after_run(session, run)
            except Exception:  # noqa: BLE001 - never break terminal cleanup
                logger.warning(
                    "Failed to promote worker inbox after run_id=%s",
                    run.run_id,
                    exc_info=True,
                )
            finally:
                self._release_run_budget(run.run_id)
                self._permits.release(run.run_id)
                waiter = self._run_waiters.pop(run.run_id, None)
                if waiter is not None:
                    waiter.set()
                # A permit just freed up: start the next queued run.
                self._pump_queue()

    async def _run_loop(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
        trace: TraceRecorder,
        resume_snapshot: "SessionSnapshot | None",
    ) -> None:
        tracker = BudgetTracker(
            max_tokens=run.max_tokens,
            max_time_s=run.max_time_s,
            started_at=run.started_at,
        )
        restricted = bool(run.restricted or session.restricted or run.binding_id)
        binding: RunBinding | None = None
        try:
            if restricted:
                if not run.binding_id:
                    raise RuntimeError("restricted run is missing binding_id")
                binding = self._bindings.get(run.binding_id)
                if binding is None:
                    raise RuntimeError(
                        f"restricted run references unknown binding {run.binding_id!r}"
                    )
                if binding.kind != "subagent" or binding.llm is None:
                    raise RuntimeError("restricted run binding is not a subagent binding")
                if binding.limits.max_tokens > 0:
                    tracker.max_tokens = binding.limits.max_tokens
                if binding.limits.max_time_s > 0:
                    tracker.max_time_s = binding.limits.max_time_s
                llm = await self._resolve_bound_model(run, binding)
                run.resolved_model = str(getattr(llm, "model", binding.llm.model))
                run.resolved_provider = binding.llm.provider
                loop = self._build_bound_subagent_loop(
                    session=session,
                    run=run,
                    binding=binding,
                    tracker=tracker,
                    llm=llm,
                )
            else:
                if self.llm is None:
                    raise RuntimeError("subagent manager LLM is not configured")
                loop = self._build_subagent_loop(
                    session.mode, budget=tracker, depth=run.depth, run_id=run.run_id
                )
            result = await loop.run(
                session.messages,
                trace_recorder=trace,
                session_id=session.subagent_id,
                run_id=run.run_id,
                resume_snapshot=resume_snapshot,
                budget_reservation=run.budget_reservation,
            )
            if restricted and result.stop_reason is StopReason.MAX_ITERATIONS:
                self._mark_budget_exceeded(
                    session,
                    run,
                    "calls",
                    trace,
                    tokens=tracker.tokens,
                    input_tokens=tracker.input_tokens,
                    output_tokens=tracker.output_tokens,
                    reason=f"budget exceeded (calls): max_calls reached",
                )
                return
            self._complete_run(session, run, result, trace)
        except BudgetExceededError as exc:
            self._write_checkpoint(session, run)
            self._mark_budget_exceeded(
                session,
                run,
                exc.dimension,
                trace,
                tokens=tracker.tokens,
                input_tokens=tracker.input_tokens,
                output_tokens=tracker.output_tokens,
            )
        except DailyBudgetExceeded as exc:
            self._write_checkpoint(session, run)
            self._mark_budget_exceeded(
                session,
                run,
                "daily_usd",
                trace,
                tokens=tracker.tokens,
                input_tokens=tracker.input_tokens,
                output_tokens=tracker.output_tokens,
                reason=str(exc),
            )
        except WorkflowBudgetExceeded as exc:
            self._write_checkpoint(session, run)
            self._mark_budget_exceeded(
                session,
                run,
                exc.dimension,
                trace,
                tokens=tracker.tokens,
                input_tokens=tracker.input_tokens,
                output_tokens=tracker.output_tokens,
                reason=str(exc),
            )
        except asyncio.CancelledError:
            self._write_checkpoint(session, run)
            if run._budget_kill_reason is not None:
                self._mark_budget_exceeded(
                    session,
                    run,
                    run._budget_kill_reason,
                    trace,
                    tokens=tracker.tokens,
                    input_tokens=tracker.input_tokens,
                    output_tokens=tracker.output_tokens,
                )
            else:
                self._mark_cancelled(session, run, trace)
            raise
        except Exception as exc:
            self._write_checkpoint(session, run)
            self._mark_failed(session, run, str(exc), trace)

    async def _resolve_bound_model(self, run: SubagentRunRecord, binding: RunBinding):
        if binding.llm is None:
            raise RuntimeError("bound binding has no llm")
        resolver = self.resolve_model
        if resolver is None:
            raise RuntimeError("bound resolve_model is not configured")
        try:
            resolved = resolver(binding.llm.model_key)
            if hasattr(resolved, "__await__"):
                resolved = await resolved
        except Exception as exc:
            raise RuntimeError(
                f"failed to resolve model_key {binding.llm.model_key!r}: {exc}"
            ) from exc
        if resolved is None:
            raise RuntimeError(f"model_key {binding.llm.model_key!r} resolved to None")
        return resolved

    def _build_bound_subagent_loop(
        self,
        *,
        session: SubagentSessionRecord | None = None,
        run: SubagentRunRecord | None = None,
        binding: RunBinding | None = None,
        tracker: BudgetTracker | None = None,
        llm=None,
    ):
        builder = self._bound_loop_builder
        if builder is None:
            raise RuntimeError(
                "bound_loop_builder is not configured; restricted deliberation cannot run"
            )
        return builder(
            manager=self,
            session=session,
            run=run,
            binding=binding,
            tracker=tracker,
            llm=llm,
        )

    def _protected_store(self, workflow_id: str):
        factory = self._store_factory_for_workflow(workflow_id)
        if factory is None or not hasattr(factory, "protected_store"):
            raise RuntimeError("protected store factory is not configured")
        return factory.protected_store(workflow_id)

    def _write_protected_audit(self, run: SubagentRunRecord, payload: dict) -> str | None:
        workflow_id = run.workflow_id
        if not workflow_id:
            return None
        store = self._protected_store(workflow_id)
        return store.write_json(f"runs/{run.run_id}.audit.json", payload)

    def _sanitize_trace(self, trace: TraceRecorder) -> dict:
        """Whitelist trace export for restricted runs (no message/tool content)."""
        raw = trace.to_dict()
        steps = raw.get("steps", [])
        safe_steps: list[dict] = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            step_type = step.get("type")
            data = step.get("data") if isinstance(step.get("data"), dict) else {}
            safe_data: dict = {}
            if step_type == "llm_iteration":
                safe_data = {
                    "iteration": data.get("iteration"),
                    "input_tokens": data.get("input_tokens"),
                    "output_tokens": data.get("output_tokens"),
                    "model": data.get("model"),
                    "tool_call_count": len(data.get("tool_calls") or []),
                    "finish_reason": data.get("finish_reason"),
                }
            elif step_type == "tool_call":
                safe_data = {"tool_name": data.get("tool_name") or data.get("name")}
            elif step_type in ("run_started", "run_completed", "error", "mode_changed"):
                safe_data = {
                    key: value
                    for key, value in data.items()
                    if key in ("mode", "run_id", "error_type", "status")
                }
            else:
                safe_data = {"type": step_type}
            safe_steps.append(
                {
                    "step": step.get("step"),
                    "type": step_type,
                    "data": redact_value(safe_data)[0],
                }
            )
        return {
            "schema_version": raw.get("schema_version", "1.1"),
            "task_id": "restricted",
            "mode": "read_only",
            "restricted": True,
            "steps": safe_steps,
        }

    def _safe_restricted_summary(self, run: SubagentRunRecord) -> str:
        return (
            "deliberation_pass_protected "
            f"status={run.status} run_id={run.run_id}"
        )

    def _persist_restricted_completion(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
        result: RunResult,
    ) -> None:
        workflow_id = run.workflow_id
        binding = self._bindings.get(run.binding_id) if run.binding_id else None
        redacted_output, redaction_mode, redactions = redact_text_or_json(
            result.content or ""
        )
        record = {
            "schema_version": "deliberation.pass.record.v1",
            "workflow_id": workflow_id,
            "run_id": run.run_id,
            "node_id": run.node_id,
            "participant_id": run.participant_id,
            "binding_id": run.binding_id,
            "status": run.status,
            "stop_reason": getattr(result.stop_reason, "value", str(result.stop_reason)),
            "raw_output": redacted_output,
            "output_hash": "sha256:" + __import__("hashlib").sha256(
                redacted_output.encode("utf-8")
            ).hexdigest(),
            "redaction_mode": redaction_mode,
            "redactions": redactions,
            "provider": binding.llm.provider if binding and binding.llm else None,
            "model": run.resolved_model or (binding.llm.model if binding and binding.llm else None),
            "model_key": binding.llm.model_key if binding and binding.llm else run.model_key,
            "family": binding.llm.family if binding and binding.llm else None,
            "usage": {
                "total_tokens": result.total_tokens,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "tool_calls": len(result.tool_calls_made),
            },
            "created_at": run.created_at,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
        }
        if workflow_id:
            store = self._protected_store(workflow_id)
            transcript = [message.to_dict() for message in session.messages]
            redacted_transcript, transcript_redactions = redact_value(transcript)
            transcript_ref = store.write_json(
                f"runs/{run.run_id}.transcript.json",
                {
                    "schema_version": "deliberation.transcript.v1",
                    "restricted": True,
                    "messages": redacted_transcript,
                    "redactions": transcript_redactions,
                },
            )
            safe_trace = self._sanitize_trace_db(run.trace or {})
            trace_ref = store.write_json(f"runs/{run.run_id}.trace.json", safe_trace)
            record["transcript_protected_ref"] = transcript_ref
            record["trace_protected_ref"] = trace_ref
            ref = store.write_json(f"runs/{run.run_id}.json", record)
            run.protected_ref = ref
            run.result_ref = None
            run.transcript_ref = None
            run.summary_ref = None
            run.artifact_refs = []
            run.restricted = True
            # Safe summary only in generic workflow artifacts (never raw output).
            try:
                generic_store = self._workflow_store(workflow_id)
                generic_store.save_summary(run.run_id, self._safe_restricted_summary(run))
            except Exception:  # noqa: BLE001 - safe summary artifact is best effort
                logger.warning("Failed to persist restricted safe summary", exc_info=True)

    def _sanitize_trace_db(self, raw: dict) -> dict:
        safe_steps = []
        for step in (raw.get("steps") or []):
            if not isinstance(step, dict):
                continue
            step_type = step.get("type")
            data = step.get("data") if isinstance(step.get("data"), dict) else {}
            if step_type == "llm_iteration":
                safe_data = {
                    "iteration": data.get("iteration"),
                    "input_tokens": data.get("input_tokens"),
                    "output_tokens": data.get("output_tokens"),
                    "model": data.get("model"),
                    "tool_call_count": len(data.get("tool_calls") or []),
                    "finish_reason": data.get("finish_reason"),
                }
            elif step_type == "tool_call":
                safe_data = {"tool_name": data.get("tool_name") or data.get("name")}
            elif step_type in ("run_started", "run_completed", "error", "mode_changed"):
                safe_data = {
                    key: value
                    for key, value in data.items()
                    if key in ("mode", "run_id", "error_type", "status")
                }
            else:
                safe_data = {"type": step_type}
            safe_steps.append(
                {
                    "step": step.get("step"),
                    "type": step_type,
                    "data": redact_value(safe_data)[0],
                }
            )
        return {
            "schema_version": raw.get("schema_version", "1.1"),
            "task_id": "restricted",
            "mode": "read_only",
            "restricted": True,
            "steps": safe_steps,
        }

    def _resolve_sandbox(self) -> "ExecutionBackend | None":
        """Return the sandbox for sub-agent registries.

        Prefers an explicitly-provided sandbox; otherwise self-heals from
        ``config.sandbox`` (cached) so every construction site — CLI, web, or
        benchmark — runs sub-agents in the same sandbox as the parent.
        """
        if self.sandbox is not None:
            return self.sandbox
        config = self.config
        if config is None:
            return None
        from agent.tools.sandbox import build_execution_backend

        self.sandbox = build_execution_backend(
            config.sandbox.backend,
            image=config.sandbox.image,
            memory_mb=config.sandbox.memory_mb,
            cpus=config.sandbox.cpus,
            timeout=config.sandbox.timeout_seconds,
        )
        return self.sandbox

    def _build_subagent_loop(
        self,
        mode: AgentMode,
        budget: BudgetTracker | None = None,
        depth: int | None = None,
        run_id: str | None = None,
    ) -> AgentLoop:
        from agent.loop import AgentLoop

        config = self.config
        registry = build_default_tool_registry(
            policy=self.workspace_policy,
            mode_policy=ModePolicy(
                AgentRunConfig(mode=mode),
                deny_tools_by_mode=config.deny_tools_by_mode() if config else None,
                permission_profiles_by_mode=(
                    config.permission_profiles_by_mode() if config else None
                ),
            ),
            ignore_patterns=config.tools.ignore_patterns if config else (),
            code_intelligence_config=config.tools.code_intelligence if config else None,
            browser_config=config.tools.browser if config else None,
            web_search_config=config.tools.web_search if config else None,
            read_output_config=config.tools.read if config else None,
            sandbox=self._resolve_sandbox(),
            cost_ledger=self.cost_ledger,
        )
        hooks = HookManager([TracingHook()])
        if budget is not None:
            hooks.hooks.append(BudgetHook(budget))
        # Depth gate (decision D4): at ``max_depth`` the child keeps the
        # read/cancel/bus tools but loses the four spawn-class tools. The gate
        # reads the run's *explicit* depth (``depth=None`` keeps the historical
        # behavior of exposing everything), never the ambient contextvar — a
        # delayed queue run cannot rely on it.
        if depth is not None and depth >= self.max_depth:
            hidden_tools = SPAWN_TOOL_NAMES
            # Instrumentation (C5 Q3): one count per *construction*, so
            # ``depth_capped_runs`` means "runs whose capability was degraded",
            # not "times the model hit the guardrail". ``depth is None`` keeps
            # the historical un-gated behaviour and is deliberately not counted.
            self._count_rejection("depth_capped")
        else:
            hidden_tools = ()
        return AgentLoop(
            llm=self.llm,
            tool_registry=registry,
            hooks=hooks,
            memory=MemoryManager(max_tokens=80_000, cost_ledger=self.cost_ledger),
            run_config=AgentRunConfig(mode=mode),
            subagent_manager=self,
            expose_subagent_tools=True,
            unregistered_subagent_tools=hidden_tools,
            tool_result_display=config.tools.display if config else None,
            cost_ledger=self.cost_ledger,
            ledger_tool_name="subagent",
            # Q9: the workflow-asset index is injected into root/session loops
            # only. Making it a construction-time fact beats inferring "am I
            # root?" from spawn depth at render time.
            include_workflow_asset_index=False,
            # D4: a subagent keys its tool-result artifacts by run_id (its
            # session_id is the process-local subagent_id, which does not
            # survive resume).
            artifact_scope_is_run=True,
            # Supervisor S2: worker inbox drains at iteration top only.
            inbox_drainer=(
                (lambda rid=run_id: self.drain_worker_inbox_for_run(rid))
                if run_id is not None
                else None
            ),
        )

    def _complete_run(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
        result: RunResult,
        trace: TraceRecorder,
    ) -> None:
        run.status = "completed" if result.stop_reason is not StopReason.ERROR else "failed"
        run.usage = SubagentRunUsage(
            total_tokens=result.total_tokens,
            tool_calls=len(result.tool_calls_made),
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
        )
        run.finished_at = time.time()
        restricted = bool(run.restricted or session.restricted or run.binding_id)
        if restricted:
            run.restricted = True
            run.reason = redact_text(str(result.error or ""))[0] or None
            run.trace = self._sanitize_trace(trace)
            try:
                self._persist_restricted_completion(session, run, result)
            except Exception as exc:  # noqa: BLE001 - required protected write failed
                run.status = "failed"
                run.reason = f"persistence_error: {type(exc).__name__}: {exc}"
                run.summary = self._safe_restricted_summary(run)
                self._restricted_persistence_errors[run.run_id] = {
                    "run_id": run.run_id,
                    "workflow_id": run.workflow_id,
                    "node_id": run.node_id,
                    "message": str(exc),
                    "key": getattr(exc, "key", None),
                    "path": getattr(exc, "path", None),
                }
                session.messages = []
                session.active_run_id = None
                session.status = "idle"
                self._release_run_budget(run.run_id)
                self._notify_run_terminal(session, run)
                self._promote_inbox_after_run(session, run)
                return
            run.summary = self._safe_restricted_summary(run)
            # Drop raw in-memory messages: originals live only in the redacted
            # protected transcript.
            session.messages = []
        else:
            run.summary = result.content
            run.reason = result.error
            run.trace = trace.to_dict()
        session.active_run_id = None
        session.status = "idle"
        self._release_run_budget(run.run_id)
        if not restricted:
            self._write_result_artifacts(session, run)
        self._notify_run_terminal(session, run)
        self._promote_inbox_after_run(session, run)

    def consume_restricted_persistence_error(
        self, run_id: str
    ) -> dict[str, Any] | None:
        """Pop a fatal protected-write failure recorded for a restricted run."""
        return self._restricted_persistence_errors.pop(run_id, None)

    def _write_result_artifacts(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
    ) -> None:
        """落盘一个成功 workflow run 的完整结果（D1，grill 决策 2/3）。

        这是**新增写点**：``_write_checkpoint`` 只在异常/取消分支调用，正常收尾
        走 ``_complete_run``，它今天只把 ``result.content`` 写进 ``run.summary``。
        没有这一步，spec delta 的「完整结果落盘、内存只持摘要」在成功路径下不成立。

        内存里仍只持 bounded summary + ref：``run.summary`` 保留全文（Q6），
        落盘的 ``summary_ref`` 是裁剪件，下游消费它而不是全文。

        workflow store 不可用（无 workflow 身份 / 落盘失败）时保持 refs 为空——
        落盘是**尽力而为的可观测性**，不能让它把一次成功的 run 变成失败。
        """
        workflow_id = run.workflow_id
        if not workflow_id:
            return
        try:
            store = self._workflow_store(workflow_id)
            refs: list[str] = []
            result_ref = store.save_result(run.run_id, run.summary)
            refs.append(result_ref)
            transcript_ref = store.save_transcript(
                run.run_id, [message.to_dict() for message in session.messages]
            )
            refs.append(transcript_ref)
            # ``has_ref=True`` 是**显式**的：``result_ref`` 在本行之后（:run.result_ref =）
            # 才写回 run，读属性此刻恒为 None，会让落盘件永远丢掉导航信息。
            # 本分支已成功 ``save_result``，全文确有落盘，故可如实声称。
            summary_ref = store.save_summary(
                run.run_id,
                _bounded_summary(run.summary, run.max_tokens, has_ref=True),
            )
            refs.append(summary_ref)
            run.result_ref = result_ref
            run.transcript_ref = transcript_ref
            run.summary_ref = summary_ref
            run.artifact_refs = refs
        except Exception:
            logger.warning(
                "Failed to persist workflow result artifacts run_id=%s", run.run_id,
                exc_info=True,
            )

    def _workflow_store(self, workflow_id: str, *, create: bool = True) -> WorkflowStore:
        """本 workflow run 的结果 store（独立 subtree，grill 决策 1）。"""
        store = self._workflow_stores.get(workflow_id)
        if store is None:
            factory = self._store_factory_for_workflow(workflow_id)
            if factory is not None and hasattr(factory, "workflow_store"):
                try:
                    store = factory.workflow_store(workflow_id, create=create)
                except TypeError:
                    # Compatibility for injected factories without ``create``;
                    # StateStoreFactory supports the read-only flag.
                    store = factory.workflow_store(workflow_id)
            else:
                store = WorkflowStore.for_workspace(
                    self.workspace_policy.workspace_root, workflow_id
                )
            self._workflow_stores[workflow_id] = store
        return store

    def workflow_store(self, workflow_id: str, *, create: bool = True) -> WorkflowStore:
        """公开入口：``ReadWorkflowResult`` 工具与 scheduler 事件日志共用。

        Read-only callers pass ``create=False`` so resolving an unknown ref
        never creates workflow directories in the state root.
        """
        return self._workflow_store(workflow_id, create=create)

    def _mark_failed(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
        reason: str,
        trace: TraceRecorder,
    ) -> None:
        run.status = "failed"
        restricted = bool(run.restricted or session.restricted or run.binding_id)
        cleaned_reason = redact_text(str(reason))[0] if restricted else reason
        if restricted:
            run.reason = cleaned_reason
            run.restricted = True
            run.summary = self._safe_restricted_summary(run)
            run.trace = self._sanitize_trace(trace)
            session.messages = []
            try:
                self._protected_audit_failure(run, cleaned_reason)
            except Exception:  # noqa: BLE001
                pass
        else:
            run.reason = reason
            run.trace = trace.to_dict()
        run.finished_at = time.time()
        session.active_run_id = None
        session.status = "idle"
        self._release_run_budget(run.run_id)
        self._notify_run_terminal(session, run)
        self._promote_inbox_after_run(session, run)

    def _mark_cancelled(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
        trace: TraceRecorder,
    ) -> None:
        if run.status in TERMINAL_RUN_STATUSES:
            return  # already terminal
        run.status = "cancelled"
        restricted = bool(run.restricted or session.restricted or run.binding_id)
        run.reason = "cancelled"
        run.finished_at = time.time()
        if restricted:
            run.summary = self._safe_restricted_summary(run)
            run.trace = self._sanitize_trace(trace)
            session.messages = []
        else:
            run.trace = trace.to_dict()
        session.active_run_id = None
        session.status = "idle"
        self._release_run_budget(run.run_id)
        self._notify_run_terminal(session, run)
        self._promote_inbox_after_run(session, run)

    def _mark_budget_exceeded(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
        dimension: str,
        trace: TraceRecorder | None,
        tokens: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        reason: str | None = None,
    ) -> None:
        if run.status in TERMINAL_RUN_STATUSES:
            return  # already terminal
        run.status = "budget_exceeded"
        restricted = bool(run.restricted or session.restricted or run.binding_id)
        raw_reason = reason or f"budget exceeded ({dimension})"
        run.reason = redact_text(str(raw_reason))[0] if restricted else raw_reason
        run.finished_at = time.time()
        # Backfill cost summary (review M1): the run consumed real tokens even
        # though it never reached a normal completion, so the failure/cost
        # summary must reflect them for benchmark cost attribution.
        #
        # C4 task 2.4：过去这里把 input/output 直接写 0，`CostLedger` 按 run.usage
        # 报的 cost 因此系统性偏低、与 workflow 账本打架（Q12）。现在补填 tracker
        # 实际累计的分量；调用方拿不到分量时退化为「全部记在 input」并**保留
        # total**——宁可粗粒度，也不能报 0。
        if tokens:
            if input_tokens is None and output_tokens is None:
                # 调用方拿不到分量：退化为「全部记在 input」并保留 total——
                # 宁可粗粒度，也不能报 0。
                resolved_input, resolved_output = tokens, 0
            else:
                resolved_input = input_tokens or 0
                resolved_output = output_tokens or 0
            run.usage = SubagentRunUsage(
                total_tokens=tokens,
                input_tokens=resolved_input,
                output_tokens=resolved_output,
            )
        if restricted:
            run.restricted = True
            run.summary = self._safe_restricted_summary(run)
            run.trace = self._sanitize_trace(trace) if trace is not None else None
            # Preserve protected audit/transcript for restricted budget failures
            # before dropping raw messages from public/in-memory state.
            try:
                self._persist_restricted_failure(
                    session, run, str(run.reason or raw_reason), trace
                )
            except Exception:  # noqa: BLE001 - protected persistence is best effort
                pass
            session.messages = []
        else:
            run.trace = trace.to_dict() if trace is not None else None
        session.active_run_id = None
        session.status = "idle"
        self._release_run_budget(run.run_id)
        self._notify_run_terminal(session, run)
        self._promote_inbox_after_run(session, run)

    def _persist_restricted_failure(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
        reason: str,
        trace: TraceRecorder | None,
    ) -> None:
        """Write protected transcript + audit for a restricted failure path."""
        workflow_id = run.workflow_id
        if not workflow_id:
            return
        store = self._protected_store(workflow_id)
        transcript = [message.to_dict() for message in session.messages]
        redacted_transcript, redactions = redact_value(transcript)
        transcript_ref = store.write_json(
            f"runs/{run.run_id}.transcript.json",
            {
                "schema_version": "deliberation.transcript.v1",
                "restricted": True,
                "status": run.status,
                "reason": redact_text(str(reason))[0],
                "messages": redacted_transcript,
                "redactions": redactions,
            },
        )
        safe_trace = self._sanitize_trace_db(run.trace or {})
        trace_ref = store.write_json(f"runs/{run.run_id}.trace.json", safe_trace)
        usage = run.usage
        store.write_json(
            f"runs/{run.run_id}.audit.json",
            {
                "schema_version": "deliberation.failure_audit.v1",
                "run_id": run.run_id,
                "workflow_id": workflow_id,
                "node_id": run.node_id,
                "participant_id": run.participant_id,
                "binding_id": run.binding_id,
                "status": run.status,
                "reason": redact_text(str(reason))[0],
                "restricted": True,
                "resumable": False,
                "transcript_protected_ref": transcript_ref,
                "trace_protected_ref": trace_ref,
                "redactions": redactions,
                "usage": {
                    "total_tokens": getattr(usage, "total_tokens", 0) if usage is not None else 0,
                    "input_tokens": getattr(usage, "input_tokens", 0) if usage is not None else 0,
                    "output_tokens": getattr(usage, "output_tokens", 0) if usage is not None else 0,
                },
            },
        )

    def _protected_audit_failure(self, run: SubagentRunRecord, reason: str) -> None:
        if not run.workflow_id:
            return
        try:
            self._protected_store(run.workflow_id).write_json(
                f"runs/{run.run_id}.audit.json",
                {
                    "schema_version": "deliberation.failure_audit.v1",
                    "run_id": run.run_id,
                    "status": run.status,
                    "reason": redact_text(reason)[0],
                    "restricted": True,
                    "resumable": False,
                },
            )
        except Exception:
            pass

    def _snapshot_store(self) -> SubagentSnapshotStore:
        if self._snapshot_store_impl is None:
            factory = self.state_store_factory
            if factory is not None and hasattr(factory, "snapshot_store"):
                self._snapshot_store_impl = factory.snapshot_store()
            else:
                self._snapshot_store_impl = SubagentSnapshotStore.for_workspace(
                    self.workspace_policy.workspace_root
                )
        return self._snapshot_store_impl

    def _write_checkpoint(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
    ) -> None:
        """Snapshot the run before an interrupt/kill so it can be resumed.

        A compact view of the active orchestration bus (if any) is folded into
        the snapshot so a resumed run can still see what was exchanged even
        though the in-memory bus does not survive the run (design D5).
        """
        if run.restricted or session.restricted or run.binding_id or session.binding_id:
            # Restricted runs never leave a resumable checkpoint.  Write only a
            # tiny protected audit record (no transcript/summary) when possible.
            try:
                self._write_protected_audit(
                    run,
                    {
                        "schema_version": "deliberation.checkpoint_audit.v1",
                        "run_id": run.run_id,
                        "binding_id": run.binding_id or session.binding_id,
                        "resumable": False,
                        "status": run.status,
                        "reason": redact_text(str(run.reason or ""))[0],
                    },
                )
            except Exception:  # noqa: BLE001 - audit is best effort
                pass
            return
        try:
            store = self._snapshot_store()
            bus_summary = ""
            bus = current_bus()
            if bus is not None:
                bus_summary = bus.compact_summary()
            store.save(store.snapshot_for_run(session, run, bus_summary))
        except Exception:
            logger.warning(
                "Failed to write subagent checkpoint run_id=%s", run.run_id,
                exc_info=True,
            )

    async def _monitor_run_timeout(
        self,
        session: SubagentSessionRecord,
        run: SubagentRunRecord,
    ) -> None:
        """Time-budget kill path: cancel a run stuck past ``max_time_s``.

        Started only when the run *begins executing* (decision Q3: queue time
        is not billed), so ``started_at`` is always set here. The monitor marks
        ``_budget_kill_reason`` and snapshots *before* cancelling so the
        cancelled-task handler records ``budget_exceeded`` (and the checkpoint
        is resumable) rather than a plain ``cancelled``. Should the monitor
        still find the run queued (a slot freed but the task not yet
        scheduled), the kill applies to the queued run: it is marked terminal
        and skipped lazily by the queue pump.
        """
        await asyncio.sleep(run.max_time_s)
        task = self._active_tasks.get(run.run_id)
        if task is None:
            # No task: either the run already terminated, or (defensively) it is
            # still queued — the latter is marked terminal directly, with no
            # task to cancel; the queue pump skips it lazily.
            if run.status == "queued":
                self._write_checkpoint(session, run)
                self._mark_budget_exceeded(session, run, "time", None)
                waiter = self._run_waiters.pop(run.run_id, None)
                if waiter is not None:
                    waiter.set()
            return
        if task.done():
            return
        run._budget_kill_reason = "time"
        self._write_checkpoint(session, run)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def _format_run_envelope(
        self,
        subagent_id: str,
        run: SubagentRunRecord,
        *,
        full_summary: bool = False,
    ) -> dict:
        """Run envelope。默认把 ``summary`` 裁成**模型面单条上限**（issue #213）。

        默认值取 bounded 是刻意的：这是模型面出口（``GetSubagentRun`` / ``RunSubagent``
        / ``CancelSubagentRun`` 都经它），新增调用方忘记传参时必须落在**安全侧**。

        唯一需要全文的是调度器——它拿 ``summary`` 喂 ``state.summary``，而聚合器
        ``_merge_contributions_bounded`` 用 ``len(merged) <= budget*4`` 判断**要不要**
        调 summarizer 压缩；提前裁短会让它误判「没超预算」而**静默跳过压缩**，聚合
        质量无声下降。所以那一处显式传 ``full_summary=True``。

        上限用**固定**的 ``TRANSCRIPT_ITEM_LIMIT``，不读 ``run.max_tokens``：后者由
        发起调用的模型自设且无上界校验，拿它当预算等于让被检视的子 agent 决定父 agent
        能收到多少。
        """
        session = self._sessions.get(subagent_id)
        is_restricted = bool(
            run.restricted
            or run.binding_id
            or (session is not None and (session.restricted or session.binding_id))
        )
        payload = {"subagent_id": subagent_id}
        payload.update(run.to_result_dict())
        if is_restricted:
            safe = self._safe_restricted_summary(run)
            payload.update(
                {
                    "summary": safe,
                    "bounded_summary": safe,
                    "summary_full_chars": len(safe),
                    "summary_truncated": False,
                    "result_ref": None,
                    "summary_ref": None,
                    "transcript_ref": None,
                    "artifact_refs": [],
                    "restricted": True,
                    "safe_projection": True,
                    "reason": redact_text(str(payload.get("reason") or ""))[0] or None,
                    "delib_report_ref": (
                        f"artifact://workflow/{run.workflow_id}/delib.report"
                        if run.workflow_id
                        else None
                    ),
                }
            )
            return payload
        if not full_summary:
            text, truncated = _bounded_content(payload["summary"])
            payload["summary"] = text
            payload["summary_truncated"] = truncated
        return payload

    def _require_session(self, subagent_id: str) -> SubagentSessionRecord:
        session = self._sessions.get(subagent_id)
        if session is None:
            raise KeyError(f"unknown subagent_id: {subagent_id}")
        return session

    def _find_run(
        self,
        session: SubagentSessionRecord,
        run_id: str | None,
    ) -> SubagentRunRecord:
        if run_id is None:
            if not session.runs:
                raise KeyError(f"subagent {session.subagent_id} has no runs")
            return session.runs[-1]
        for run in session.runs:
            if run.run_id == run_id:
                return run
        raise KeyError(f"unknown run_id: {run_id}")

    def _clamp_mode(self, requested: AgentMode) -> AgentMode:
        parent_mode = self._parent_mode()
        order = {
            AgentMode.READ_ONLY: 0,
            AgentMode.PLAN: 0,
            AgentMode.BUILD: 1,
            AgentMode.BYPASS: 2,
        }
        if order[requested] > order[parent_mode]:
            return parent_mode
        return requested

    def _parent_mode(self) -> AgentMode:
        """The mode clamp's upper bound for the current execution unit.

        Prefers the execution-context ceiling (installed at the run start and
        narrowed at the scheduler dispatch point) so concurrent nodes and nested
        spawns each carry their own bound. Falls back to the **static**
        ``parent_mode`` when the context carries none — a conservative lower
        bound, never "unbounded" (issue #255 / change O3).
        """
        ceiling = current_mode_ceiling()
        if ceiling is not None:
            return ceiling
        return self.parent_mode

    def mode_ceiling(self) -> AgentMode:
        """Public read of the current mode ceiling (the "session mode channel").

        This is the channel the scheduler and the workflow-asset path read
        (``workflow-asset-persistence``, issue #245). It never returns an
        "unbounded" value: when no ceiling is installed it falls back to the
        conservative static ``parent_mode``.
        """
        return self._parent_mode()

    def effective_mode(self, declared: str | AgentMode | None) -> AgentMode:
        """``min(declared mode, current ceiling)`` for one workflow node.

        ``declared=None`` (a node with no explicit ``mode``) resolves to the
        ceiling itself. The result is always ``<=`` the ceiling, so installing
        it as the context bound for a dispatch narrows and never widens.
        """
        ceiling = self._parent_mode()
        if declared is None:
            return ceiling
        requested = declared if isinstance(declared, AgentMode) else parse_agent_mode(declared)
        return self._clamp_mode(requested)

    def _check_admission(self, *, check_daily_budget: bool = True) -> None:
        """Fail-fast admission layer before any run record exists (decision D2).

        Instantaneous concurrency is *not* checked here — saturation queues
        instead (bounded by ``max_queued_runs``). What still rejects a spawn
        outright:

        - nesting depth beyond ``max_depth`` (defensive: the depth gate in
          ``_build_subagent_loop`` already withdraws the spawn tools),
        - the per-orchestration cumulative spawn budget ``max_spawns``.

        Called before the run record is created so a rejected spawn leaves no
        trace in the session.
        """
        # 全局 USD 日预算准入（change supervisor-s1-cost-gates）：已耗尽/无可预扣
        # 余额时在创建 run record 之前拒绝，异常携带结构化原因（used/reserved/limit）。
        # 已持有调用方预扣时跳过此处的 0 金额检查，避免预扣本身把剩余额度压到 0
        # 后被误判为「已耗尽」。
        if check_daily_budget:
            self.check_daily_budget(label="subagent")
        depth = current_spawn_depth() + 1
        if depth > self.max_depth:
            raise RuntimeError(
                f"subagent nesting depth limit exceeded: depth {depth} > "
                f"max_depth {self.max_depth}"
            )
        self._check_spawn_budget()

    def _check_spawn_budget(self) -> None:
        workflow_id = current_workflow_id()
        if workflow_id is None:
            # 无 workflow 的主 loop：沿用 C1 的 manager 生命周期保守语义
            # （Q6 已确认「每 turn 复位」归后续 change）。
            if self._spawn_count >= self.max_spawns:
                self._count_rejection("spawn_budget")
                raise RuntimeError(
                    f"subagent spawn budget exceeded: {self._spawn_count} spawns >= "
                    f"max_spawns {self.max_spawns} (per orchestration)"
                )
            return
        used = self._workflow_spawn_counts.get(workflow_id, 0)
        limit = self._workflow_spawn_limits.get(workflow_id, self.max_spawns)
        if used >= limit:
            self._count_rejection("spawn_budget")
            raise RuntimeError(
                f"subagent spawn budget exceeded: {used} spawns >= "
                f"max_spawns {limit} (workflow {workflow_id})"
            )

    def _count_spawn(self) -> None:
        """Cumulative spawn accounting (decision D5; D8 workflow bucket).

        Both ``create_subagent`` and every run launch count once, so empty
        session creation cannot bypass the cap. With a workflow in context the
        count lands in that workflow run's bucket (two ``foreach`` nodes share
        one bucket; a nested workflow gets its own); without one it falls back
        to the manager-lifetime counter.
        """
        workflow_id = current_workflow_id()
        if workflow_id is None:
            self._spawn_count += 1
            return
        self._workflow_spawn_counts[workflow_id] = (
            self._workflow_spawn_counts.get(workflow_id, 0) + 1
        )
