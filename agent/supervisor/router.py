"""Supervisor Router — Slow Path, constructed per request (issue #339 S2).

No ``router_state.json`` is ever written: router state is reconstructible from
the Thread log. The router loop is ``read_only`` with a fresh ToolRegistry that
contains exactly the 9 whitelisted tools; Bash/Edit/Write are never registered.
"""
from __future__ import annotations

import copy
import json
import logging
from typing import TYPE_CHECKING

from agent.context import ContextBuilder
from agent.context.sources import SystemPromptSource
from agent.hooks.builtin import TracingHook
from agent.hooks.manager import HookManager
from agent.message import Message
from agent.run_config import AgentMode, AgentRunConfig, ModePolicy
from agent.supervisor.tools import (
    ROUTER_TOOL_NAMES,
    RouterContext,
    build_router_tools,
)
from agent.tool_permissions import (
    READ_ONLY_CAPABILITIES,
    PermissionProfile,
    ToolRiskLevel,
)
from agent.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from agent.llm import LLM
    from agent.supervisor.models import SupervisorRequest
    from agent.supervisor.service import SupervisorService

logger = logging.getLogger("asterwynd.supervisor.router")

ROUTER_SYSTEM_PROMPT = """You are the Supervisor Router for a personal agent.
You do not edit files or run shell commands. You only route requests using the
9 tools provided: ListThreads, ReadThread, DispatchWorker, SteerWorker,
CancelRun, AskUser, UpdateThread, GetWorkflow, ReadArtifact.

Rules:
1. For a new engineering task (free text, no thread_id), call DispatchWorker.
   Omit thread_id to create a new Thread; include goal and task.
2. If the request clearly reuses an existing thread, pass its thread_id to
   DispatchWorker (or ReadThread first when uncertain).
3. If the request is ambiguous, call AskUser instead of guessing.
4. Prefer the programmatic fast path when thread_id is already known; you are
   only invoked when routing needs judgment.
5. After tool actions, reply briefly with the routing decision. Keep state in
   the Thread log; never rely on any router state file.
"""


def clone_llm_for_model(base_llm: "LLM | None", model: str | None):
    """Return a lightweight LLM bound to ``supervisor.router_model`` (best effort)."""
    if base_llm is None or not model:
        return base_llm
    if getattr(base_llm, "model", None) == model:
        return base_llm
    try:
        clone = copy.copy(base_llm)
        clone.model = model
        return clone
    except Exception:  # noqa: BLE001 - model binding failure degrades to base model
        logger.warning("router model binding %r failed; using base LLM", model, exc_info=True)
        return base_llm


def router_permission_profile() -> PermissionProfile:
    """Read-only profile that still allows Router's AGENT_STATE tools."""
    return PermissionProfile(
        name="supervisor_router_read_only",
        allowed_capabilities=READ_ONLY_CAPABILITIES,
        auto_approve_max_risk=ToolRiskLevel.MEDIUM,
        approval_required_max_risk=ToolRiskLevel.MEDIUM,
        denied_tools=frozenset({"Bash", "Edit", "Write"}),
    )


class SupervisorRouter:
    """One-shot router bound to a single request (never persisted)."""

    def __init__(self, service: "SupervisorService", request: "SupervisorRequest") -> None:
        self.service = service
        self.request = request

    def build_context(self) -> RouterContext:
        return RouterContext(
            bot_id=self.request.bot_id,
            origin_text=self.request.text,
            source=self.request.source,
            dedupe_key=self.request.dedupe_key,
            actor_run_id=self.request.actor_run_id,
            thread_id=self.request.thread_id,
        )

    def build_registry(self, context: RouterContext) -> ToolRegistry:
        run_config = AgentRunConfig(mode=AgentMode.READ_ONLY)
        policy = ModePolicy(
            run_config,
            permission_profiles_by_mode={
                AgentMode.READ_ONLY: router_permission_profile(),
            },
        )
        registry = ToolRegistry(mode_policy=policy)
        tools = build_router_tools(self.service, context)
        assert tuple(tool.name for tool in tools) == ROUTER_TOOL_NAMES
        for tool in tools:
            registry.register(tool)
        return registry

    def build_loop(self, context: RouterContext):
        from agent.loop import AgentLoop
        from agent.memory.manager import MemoryManager

        config = self.service.config
        settings = getattr(config, "supervisor", None)
        max_iterations = getattr(settings, "router_max_iterations", 8)
        registry = self.build_registry(context)
        builder = ContextBuilder(total_budget=6000)
        builder.register(SystemPromptSource())
        loop = AgentLoop(
            llm=self.service.router_llm,
            tool_registry=registry,
            hooks=HookManager([TracingHook()]),
            memory=MemoryManager(max_tokens=60_000, cost_ledger=self.service.cost_ledger),
            run_config=AgentRunConfig(mode=AgentMode.READ_ONLY),
            max_iterations=max_iterations,
            context_builder=builder,
            cost_ledger=self.service.cost_ledger,
            ledger_tool_name="supervisor_router",
            include_workflow_asset_index=False,
            runtime_tool_defaults=False,
            expose_subagent_tools=False,
            expose_question_tool=False,
        )
        loop._user_system_prompt = ROUTER_SYSTEM_PROMPT
        return loop

    async def route(self) -> dict:
        context = self.build_context()
        loop = self.build_loop(context)
        threads = self.service.list_threads_payload(
            bot_id=self.request.bot_id, limit=20
        )
        payload = {
            "bot_id": self.request.bot_id,
            "text": self.request.text,
            "source": self.request.source,
            "thread_id": self.request.thread_id,
            "dedupe_key": self.request.dedupe_key,
            "actor_run_id": self.request.actor_run_id,
            "explicit_action": self.request.explicit_action,
            "recent_threads": threads["threads"],
        }
        messages = [
            Message(
                role="user",
                content=(
                    "Route this incoming request using the 9 supervisor tools. "
                    "Request JSON:\n" + json.dumps(payload, ensure_ascii=False)
                ),
                source=self.request.source,
            )
        ]
        try:
            result = await loop.run(
                messages,
                session_id=f"router:{self.request.bot_id}",
            )
        except Exception as exc:  # noqa: BLE001 - daily budget or provider failure
            from agent.cost_tracker import DailyBudgetExceeded

            if isinstance(exc, DailyBudgetExceeded):
                return {
                    "status": "budget_exceeded",
                    "route": "router",
                    "thread_id": context.thread_id,
                    "reason": exc.to_dict(),
                    "message": str(exc),
                    "actions": context.actions,
                }
            logger.warning("Supervisor router failed", exc_info=True)
            return {
                "status": "router_error",
                "route": "router",
                "thread_id": context.thread_id,
                "reason": f"{type(exc).__name__}: {exc}",
                "actions": context.actions,
            }
        status = "routed" if context.dispatched else "router_completed"
        if context.dispatched and context.dispatched.get("status") in {
            "budget_exceeded",
            "queue_full",
        }:
            status = context.dispatched.get("status")
        return {
            "status": status,
            "route": "router",
            "thread_id": context.thread_id,
            "dispatched": context.dispatched,
            "actions": context.actions,
            "router_response": result.content or "",
            "queued": bool(
                context.dispatched
                and (context.dispatched.get("queued") or context.dispatched.get("status") == "queued")
            ),
        }
