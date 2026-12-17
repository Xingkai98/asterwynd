"""Supervisor Router tool whitelist — exactly 9 tools (issue #339 S2).

Build path: ``SupervisorRouter`` constructs a fresh read-only registry per
request containing only :data:`ROUTER_TOOL_NAMES`; Bash / Edit / Write and all
coding tools are never registered. Tools are bound to a per-request
``RouterContext`` so actions reach the service and are visible to the route
result without any persistent router state file.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from agent.tool_permissions import AGENT_STATE_PERMISSION
from agent.tools.base import Tool, tool_parameters
from agent.tools.builtin.subagents import GetWorkflowTool

ROUTER_TOOL_NAMES = (
    "ListThreads",
    "ReadThread",
    "DispatchWorker",
    "SteerWorker",
    "CancelRun",
    "AskUser",
    "UpdateThread",
    "GetWorkflow",
    "ReadArtifact",
)


@dataclass
class RouterContext:
    bot_id: str
    origin_text: str = ""
    source: str = "user"
    dedupe_key: str | None = None
    actor_run_id: str | None = None
    thread_id: str | None = None
    actions: list[dict] = field(default_factory=list)
    dispatched: dict | None = None
    logged_threads: set[str] = field(default_factory=set)
    full_summary: str | None = None

    def record(self, action: str, **data: Any) -> None:
        self.actions.append({"action": action, **data})


@tool_parameters(
    name="ListThreads",
    description="List recent Supervisor threads (metadata only, no full messages).",
    parameters={
        "type": "object",
        "properties": {
            "bot_id": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        "required": [],
    },
)
class ListThreadsTool(Tool):
    read_only = True
    permission = AGENT_STATE_PERMISSION

    def __init__(self, service, context: RouterContext):
        self.service = service
        self.context = context

    async def execute(self, bot_id: str | None = None, limit: int = 20, **kwargs) -> str:
        if bot_id is not None and bot_id != self.context.bot_id:
            payload = {
                "error": "forbidden_bot",
                "bot_id": self.context.bot_id,
                "requested_bot_id": bot_id,
            }
            self.context.record("ListThreads", rejected="forbidden_bot")
            return json.dumps(payload, ensure_ascii=False)
        payload = self.service.list_threads_payload(
            bot_id=self.context.bot_id, limit=limit
        )
        self.context.record("ListThreads", count=len(payload["threads"]))
        return json.dumps(payload, ensure_ascii=False)


@tool_parameters(
    name="ReadThread",
    description="Read a thread's metadata plus bounded recent log entries (summaries/refs).",
    parameters={
        "type": "object",
        "properties": {
            "thread_id": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        "required": ["thread_id"],
    },
)
class ReadThreadTool(Tool):
    read_only = True
    permission = AGENT_STATE_PERMISSION

    def __init__(self, service, context: RouterContext):
        self.service = service
        self.context = context

    async def execute(self, thread_id: str, limit: int = 24, **kwargs) -> str:
        thread, error = self.service.get_owned_thread(thread_id, self.context.bot_id)
        if error is not None:
            self.context.record("ReadThread", rejected=error.get("error"))
            return json.dumps(error, ensure_ascii=False)
        try:
            payload = self.service.read_thread_payload(thread.id, limit=limit)
        except KeyError:
            return json.dumps({"error": "unknown_thread", "thread_id": thread_id})
        self.context.thread_id = thread.id
        self.context.record("ReadThread", thread_id=thread.id)
        return json.dumps(payload, ensure_ascii=False)


@tool_parameters(
    name="DispatchWorker",
    description=(
        "Dispatch a task to the single Worker for a thread. If thread_id is omitted "
        "a new thread is created (goal defaults to task). If the worker is busy the "
        "task is queued to its inbox for the next iteration."
    ),
    parameters={
        "type": "object",
        "properties": {
            "thread_id": {"type": "string"},
            "goal": {"type": "string"},
            "task": {"type": "string"},
            "timeout_s": {"type": "number"},
        },
        "required": ["task"],
    },
)
class DispatchWorkerTool(Tool):
    read_only = True
    permission = AGENT_STATE_PERMISSION

    def __init__(self, service, context: RouterContext):
        self.service = service
        self.context = context

    async def execute(
        self,
        task: str,
        thread_id: str | None = None,
        goal: str | None = None,
        timeout_s: float | None = None,
        **kwargs,
    ) -> str:
        result = await self.service.dispatch_worker_tool(
            context=self.context,
            task=task,
            thread_id=thread_id,
            goal=goal,
            timeout_s=timeout_s,
        )
        if result.get("thread_id"):
            self.context.thread_id = result["thread_id"]
        self.context.dispatched = result
        self.context.record(
            "DispatchWorker",
            thread_id=result.get("thread_id"),
            status=result.get("status"),
        )
        return json.dumps(result, ensure_ascii=False)


@tool_parameters(
    name="SteerWorker",
    description="Send a steering message to the active Worker's bounded inbox.",
    parameters={
        "type": "object",
        "properties": {
            "thread_id": {"type": "string"},
            "subagent_id": {"type": "string"},
            "message": {"type": "string"},
        },
        "required": ["message"],
    },
)
class SteerWorkerTool(Tool):
    read_only = True
    permission = AGENT_STATE_PERMISSION

    def __init__(self, service, context: RouterContext):
        self.service = service
        self.context = context

    async def execute(
        self,
        message: str,
        thread_id: str | None = None,
        subagent_id: str | None = None,
        **kwargs,
    ) -> str:
        result = self.service.steer_worker(
            thread_id=thread_id or self.context.thread_id,
            subagent_id=subagent_id,
            message=message,
            bot_id=self.context.bot_id,
        )
        self.context.record("SteerWorker", status=result.get("status"))
        return json.dumps(result, ensure_ascii=False)


@tool_parameters(
    name="CancelRun",
    description="Cancel the active Worker run for a thread / subagent / run id.",
    parameters={
        "type": "object",
        "properties": {
            "thread_id": {"type": "string"},
            "subagent_id": {"type": "string"},
            "run_id": {"type": "string"},
        },
        "required": [],
    },
)
class CancelRunTool(Tool):
    read_only = True
    permission = AGENT_STATE_PERMISSION

    def __init__(self, service, context: RouterContext):
        self.service = service
        self.context = context

    async def execute(
        self,
        thread_id: str | None = None,
        subagent_id: str | None = None,
        run_id: str | None = None,
        **kwargs,
    ) -> str:
        result = await self.service.cancel_run(
            thread_id=thread_id or self.context.thread_id,
            subagent_id=subagent_id,
            run_id=run_id,
            bot_id=self.context.bot_id,
        )
        self.context.record("CancelRun", status=result.get("status"))
        return json.dumps(result, ensure_ascii=False)


@tool_parameters(
    name="AskUser",
    description="Ask the user a clarifying question when routing is ambiguous.",
    parameters={
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "body": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["title", "body"],
    },
)
class AskUserTool(Tool):
    read_only = True
    permission = AGENT_STATE_PERMISSION

    def __init__(self, service, context: RouterContext):
        self.service = service
        self.context = context

    async def execute(
        self,
        title: str,
        body: str,
        options: list[str] | None = None,
        **kwargs,
    ) -> str:
        result = await self.service.ask_user(
            title=title, body=body, options=options or []
        )
        self.context.record("AskUser", title=title[:80])
        return json.dumps(result, ensure_ascii=False)


@tool_parameters(
    name="UpdateThread",
    description="Update Thread metadata (goal / gate / subscriber_mode / dedupe_key).",
    parameters={
        "type": "object",
        "properties": {
            "thread_id": {"type": "string"},
            "goal": {"type": "string"},
            "gate": {"type": "string", "enum": ["open", "blocked", "passed"]},
            "subscriber_mode": {"type": "string", "enum": ["digest", "live"]},
            "dedupe_key": {"type": "string"},
        },
        "required": ["thread_id"],
    },
)
class UpdateThreadTool(Tool):
    read_only = True
    permission = AGENT_STATE_PERMISSION

    def __init__(self, service, context: RouterContext):
        self.service = service
        self.context = context

    async def execute(self, thread_id: str, **kwargs) -> str:
        fields = {
            key: kwargs[key]
            for key in ("goal", "gate", "subscriber_mode", "dedupe_key")
            if kwargs.get(key) is not None
        }
        thread, error = self.service.get_owned_thread(thread_id, self.context.bot_id)
        if error is not None:
            self.context.record("UpdateThread", rejected=error.get("error"))
            return json.dumps(error, ensure_ascii=False)
        try:
            thread = self.service.threads.update_thread(thread.id, **fields)
        except (KeyError, ValueError) as exc:
            return json.dumps({"error": str(exc), "thread_id": thread_id})
        self.context.record("UpdateThread", thread_id=thread.id, fields=sorted(fields))
        return json.dumps({"thread_id": thread.id, "thread": thread.to_dict()}, ensure_ascii=False)


class GetWorkflowRouterTool(GetWorkflowTool):
    """Reuse the existing GetWorkflow implementation under the router whitelist."""

    permission = AGENT_STATE_PERMISSION

    def __init__(self, manager, service=None, context: RouterContext | None = None):
        super().__init__(manager)
        self.service = service
        self.context = context

    async def execute(self, **kwargs) -> str:
        if self.service is not None and self.context is not None:
            workflow_id = str(kwargs.get("workflow_id") or "")
            error = self.service.workflow_access_error(
                workflow_id, self.context.bot_id
            )
            if error is not None:
                return json.dumps(error, ensure_ascii=False)
        return await super().execute(**kwargs)


@tool_parameters(
    name="ReadArtifact",
    description=(
        "Read an artifact by ref (paged): worker result_ref or trace/agent refs. "
        "Use this to inspect full Worker output without flooding the parent context."
    ),
    parameters={
        "type": "object",
        "properties": {
            "ref": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1},
        },
        "required": ["ref"],
    },
)
class ReadArtifactTool(Tool):
    read_only = True
    permission = AGENT_STATE_PERMISSION

    def __init__(self, service, context: RouterContext):
        self.service = service
        self.context = context

    async def execute(
        self,
        ref: str,
        offset: int = 0,
        limit: int = 4000,
        **kwargs,
    ) -> str:
        payload = self.service.read_artifact(
            ref, offset=offset, limit=limit, bot_id=self.context.bot_id
        )
        self.context.record("ReadArtifact", ref=ref)
        return json.dumps(payload, ensure_ascii=False)


def build_router_tools(service, context: RouterContext) -> list[Tool]:
    """Return the exact 9-tool whitelist bound to one request context."""
    return [
        ListThreadsTool(service, context),
        ReadThreadTool(service, context),
        DispatchWorkerTool(service, context),
        SteerWorkerTool(service, context),
        CancelRunTool(service, context),
        AskUserTool(service, context),
        UpdateThreadTool(service, context),
        GetWorkflowRouterTool(service.subagent_manager, service, context),
        ReadArtifactTool(service, context),
    ]
