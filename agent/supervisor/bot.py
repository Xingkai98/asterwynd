"""Bot-level persistent identity and session (Supervisor S2).

Each Bot has a persistent identity record (id/name/persona/system prompt), a
workspace-scoped home memory directory reused through ``PersistentMemory``, and
its own persistent conversation session stored via the existing ``SessionStore``
under ``<workspace>/.asterwynd/supervisor/bots/<id>/sessions/`` with id
``bot-<id>`` — distinct from project run sessions and Worker runs.

Memory injection uses the existing ``ContextBuilder``:
``BotIdentitySource`` (identity/persona/system prompt) + ``MemoryIndexSource``
(bot home memory summary) + bounded Thread log digest. ``SaveMemory`` /
``RecallMemory`` / ``SearchMemory`` tools are wired to the same bot home
``PersistentMemory``, so saves survive runs and process restarts.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from agent.config import AsterwyndConfig
from agent.context import ContextBuilder
from agent.context.sources import MemoryIndexSource
from agent.hooks.builtin import TracingHook
from agent.hooks.manager import HookManager
from agent.memory.manager import MemoryManager
from agent.memory.persistent import PersistentMemory
from agent.message import Message
from agent.run_config import AgentMode, AgentRunConfig, ModePolicy
from agent.run_identity import new_run_id
from agent.session import KIND_BOT_CHAT, SessionStore
from agent.supervisor import paths
from agent.supervisor.models import Bot
from agent.supervisor.threads import ThreadManager
from agent.team.paths import project_scope_string
from agent.tool_permissions import (
    READ_ONLY_CAPABILITIES,
    PermissionProfile,
    ToolRiskLevel,
)
from agent.tools.builtin.memory import (
    RecallMemoryTool,
    ResolveMemoryConflictTool,
    SaveMemoryTool,
    SearchMemoryTool,
)
from agent.tools.registry import ToolRegistry
from agent.workspace_policy import WorkspacePolicy


class BotIdentitySource:
    """P0 context source: persistent Bot identity / persona / system prompt."""

    name = "BotIdentity"
    priority = 0
    budget = 1200
    critical = True
    static = False
    cacheable = True

    def __init__(self, bot: Bot) -> None:
        self._bot = bot

    async def render(self, context) -> str:
        bot = self._bot
        lines = [
            "## Bot Identity",
            f"Name: {bot.name}",
            "You are a persistent personal agent. You own supervisor threads "
            "and delegate project work to your Worker; your memory persists "
            "across runs and restarts.",
        ]
        if bot.persona.strip():
            lines.append(f"Persona:\n{bot.persona.strip()}")
        if bot.system_prompt.strip():
            lines.append(f"Instructions:\n{bot.system_prompt.strip()}")
        return "\n".join(lines)


class ThreadDigestSource:
    """P3 context source: bounded Thread log digest (metadata + summaries/refs)."""

    name = "ThreadDigest"
    priority = 3
    budget = 2000
    critical = False
    static = False

    def __init__(self, threads: ThreadManager, bot_id: str, *, max_threads: int = 5) -> None:
        self._threads = threads
        self._bot_id = bot_id
        self._max_threads = max_threads

    async def render(self, context) -> str:
        threads = self._threads.list_threads(bot_id=self._bot_id)[: self._max_threads]
        if not threads:
            return ""
        lines = ["## Supervisor Threads (bounded log summaries)"]
        member = f"bot:{self._bot_id}"
        for thread in threads:
            lines.append(
                f"### Thread {thread.id} status={thread.status} gate={thread.gate} "
                f"goal={thread.goal or '(none)'}"
            )
            try:
                view = self._threads.build_injection(thread.id, member)
            except Exception:
                continue
            rendered = [
                part
                for part in (view["rendered"]["earlier"], view["rendered"]["current"])
                if part
            ]
            if rendered:
                lines.append("\n".join(rendered)[:800])
        return "\n".join(lines)


def bot_permission_profile() -> PermissionProfile:
    return PermissionProfile(
        name="supervisor_bot_read_only",
        allowed_capabilities=READ_ONLY_CAPABILITIES,
        auto_approve_max_risk=ToolRiskLevel.MEDIUM,
        approval_required_max_risk=ToolRiskLevel.MEDIUM,
        denied_tools=frozenset({"Bash", "Edit", "Write"}),
    )


def bot_home_memory(workspace_root: Path | str, bot_id: str) -> PersistentMemory:
    """PersistentMemory for a Bot's home scope (persisted under workspace)."""
    workspace = Path(workspace_root).resolve()
    scope = f"{project_scope_string(workspace)}:bot:{bot_id}"
    return PersistentMemory(
        workspace,
        memory_dir=paths.bot_home_memory_dir(workspace, bot_id),
        scope=scope,
        label="bot",
    )


class BotSession:
    """Persistent Bot-level conversation session (separate from project runs)."""

    def __init__(self, service, bot: Bot) -> None:
        self.service = service
        self.bot = bot
        self.session_id = f"bot-{bot.id}"
        self.store = SessionStore(str(paths.bot_sessions_dir(service.workspace_root, bot.id)))
        self.messages: list[Message] = []
        self.resume_snapshot = None
        # Per-Bot in-process serialization: concurrent chat calls on the same
        # Bot share ``messages``/``resume_snapshot`` and the on-disk SessionStore
        # snapshot, so runs must not interleave. Cross-process concurrency is
        # documented as a non-goal (single-writer snapshot last-write-wins).
        self._lock: asyncio.Lock | None = None
        snapshot = self.store.load(self.session_id)
        if snapshot is not None:
            self.resume_snapshot = snapshot

    def _build_registry(self, memory: PersistentMemory) -> ToolRegistry:
        run_config = AgentRunConfig(mode=AgentMode.READ_ONLY)
        policy = ModePolicy(
            run_config,
            permission_profiles_by_mode={
                AgentMode.READ_ONLY: bot_permission_profile(),
            },
        )
        registry = ToolRegistry(mode_policy=policy)
        registry.workspace_policy = WorkspacePolicy(workspace_root=self.service.workspace_root)
        for tool in (
            SaveMemoryTool(memory=memory),
            RecallMemoryTool(memory=memory),
            SearchMemoryTool(memory=memory),
            ResolveMemoryConflictTool(memory=memory),
        ):
            registry.register(tool)
        return registry

    def build_loop(self):
        from agent.loop import AgentLoop

        config: AsterwyndConfig = self.service.config
        memory = bot_home_memory(self.service.workspace_root, self.bot.id)
        registry = self._build_registry(memory)
        builder = ContextBuilder(total_budget=12_000)
        builder.register(BotIdentitySource(self.bot))
        builder.register(MemoryIndexSource(persistent_memory=memory))
        builder.register(ThreadDigestSource(self.service.threads, self.bot.id))
        return AgentLoop(
            llm=self.service.llm,
            tool_registry=registry,
            hooks=HookManager([TracingHook()]),
            memory=MemoryManager(max_tokens=80_000, cost_ledger=self.service.cost_ledger),
            persistent_memory=memory,
            run_config=AgentRunConfig(mode=AgentMode.READ_ONLY),
            context_builder=builder,
            session_store=self.store,
            cost_ledger=self.service.cost_ledger,
            ledger_tool_name="bot",
            include_workflow_asset_index=False,
            runtime_tool_defaults=False,
            expose_subagent_tools=False,
            expose_question_tool=False,
            session_kind=KIND_BOT_CHAT,
        )

    async def run(self, text: str, *, source: str = "user") -> dict:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            loop = self.build_loop()
            run_id = new_run_id()
            if self.resume_snapshot is not None:
                messages = [Message(role="user", content=text, source=source)]
                result = await loop.run(
                    messages,
                    session_id=self.session_id,
                    run_id=run_id,
                    resume_snapshot=self.resume_snapshot,
                )
                self.resume_snapshot = None
                self.messages = messages
            else:
                self.messages.append(Message(role="user", content=text, source=source))
                result = await loop.run(
                    self.messages,
                    session_id=self.session_id,
                    run_id=run_id,
                )
            return {
                "bot_id": self.bot.id,
                "session_id": self.session_id,
                "run_id": run_id,
                "content": result.content,
                "stop_reason": result.stop_reason.value,
                "message_count": len(self.messages),
                "session_dir": str(paths.bot_sessions_dir(self.service.workspace_root, self.bot.id)),
            }
