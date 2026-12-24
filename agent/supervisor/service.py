"""Supervisor S2 service: Bot + Thread + Fast/Slow routing + single Worker.

Responsibilities:
- Bot CRUD + persistent Bot session (``BotSession``) + home memory.
- Fast Path: thread hit direct dispatch, explicit mapping / rule route,
  ``(source, dedupe_key)`` dedupe, ``actor_run_id`` self-suppression, bounded
  queueing through ``SubAgentManager`` (active 5 / queued 20 / depth 3).
- Slow Path: construct a fresh ``SupervisorRouter`` per request (never persist
  ``router_state.json``).
- Worker: reuse ``SubAgentManager`` with ``worker_inbox_enabled=True``; write
  terminal results back to Thread as <=100-char summary + trace link, full
  detail via result_ref, and persist a replayable trace per run.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from agent.artifact_store import (
    AGENT_KIND,
    WORKFLOW_KIND,
    AgentArtifactStore,
    ArtifactRef,
    ArtifactResolver,
    DEFAULT_READ_LIMIT,
)
from agent.config import AsterwyndConfig
from agent.cost_tracker import CostLedger, DailyBudgetExceeded, default_ledger_path
from agent.question import FailClosedQuestionHandler, Question
from agent.run_config import AgentMode
from agent.run_identity import new_run_id
from agent.subagent.context import reset_mode_ceiling, set_mode_ceiling
from agent.subagent.manager import (
    SubagentRunRecord,
    SubagentSessionRecord,
    SubAgentManager,
)
from agent.supervisor import paths
from agent.supervisor.bot import BotSession, bot_home_memory
from agent.supervisor.models import Bot, SupervisorRequest, Thread
from agent.supervisor.router import SupervisorRouter, clone_llm_for_model
from agent.supervisor.store import SupervisorStore, atomic_write_text
from agent.supervisor.threads import ThreadManager, bounded_worker_summary
from agent.trace_recorder import bound_text
from agent.workspace_policy import WorkspacePolicy

logger = logging.getLogger("asterwynd.supervisor.service")

#: Fast Path explicit actions (unknown values are rejected, never silently dispatched).
ALLOWED_FAST_ACTIONS = ("dispatch", "steer", "cancel")


class SupervisorDisabledError(RuntimeError):
    """Raised when ``supervisor.enabled`` is false (rollback switch)."""


class SupervisorService:
    def __init__(
        self,
        *,
        workspace_root: Path | str,
        llm,
        config: AsterwyndConfig | None = None,
        cost_ledger: CostLedger | None = None,
        router_llm=None,
        worker_llm=None,
        question_handler=None,
    ) -> None:
        self.config = config or AsterwyndConfig()
        settings = getattr(self.config, "supervisor", None)
        if settings is None or not getattr(settings, "enabled", False):
            raise SupervisorDisabledError(
                "supervisor is disabled; set supervisor.enabled: true in config"
            )
        self.workspace_root = Path(workspace_root).resolve()
        self.llm = llm
        self.cost_ledger = cost_ledger or CostLedger(
            daily_usd_limit=self.config.cost_budget.daily_usd,
            reserve_usd_per_call=self.config.cost_budget.reserve_usd_per_call,
            ledger_path=default_ledger_path(),
        )
        worker_base = worker_llm if worker_llm is not None else llm
        self.router_llm = router_llm or clone_llm_for_model(
            worker_base, getattr(settings, "router_model", "")
        )
        self.question_handler = question_handler or FailClosedQuestionHandler()
        self.store = SupervisorStore(self.workspace_root)
        self.threads = ThreadManager(self.workspace_root)
        self.workspace_policy = WorkspacePolicy(
            workspace_root=self.workspace_root,
            command_denylist=self.config.tools.command_denylist,
            allowed_write_paths=self.config.tools.allowed_write_paths,
        )
        # Mount self-write capture on the shared Worker WorkspacePolicy at
        # service construction so Web/CLI supervisor send Worker Write/Edit
        # calls are recorded even when no TriggerRuntime exists in-process.
        self._self_writes = None
        self.self_write_registry()
        self.subagent_manager = SubAgentManager(
            llm=worker_base,
            config=self.config,
            workspace_policy=self.workspace_policy,
            parent_mode=self.config.agent.default_mode,
            cost_ledger=self.cost_ledger,
            worker_inbox_enabled=True,
            worker_inbox_max_size=getattr(settings, "max_inbox_items", 20),
        )
        self.subagent_manager.add_run_listener(self._on_worker_run_terminal)
        self._run_threads: dict[tuple[str, str], str] = {}
        self._subagent_threads: dict[str, str] = {}
        self._bot_sessions: dict[str, BotSession] = {}
        self._summary_chars = int(getattr(settings, "summary_chars", 100))

    def self_write_registry(self):
        """Return the workspace self-write registry mounted on the policy."""
        registry = getattr(self, "_self_writes", None)
        if registry is None:
            from agent.triggers.self_write import SelfWriteRegistry

            registry = SelfWriteRegistry(self.workspace_root)
            self._self_writes = registry
        if hasattr(self.workspace_policy, "add_write_observer"):
            self.workspace_policy.add_write_observer(registry.observe)
        return registry

    # ------------------------------------------------------------------
    # Bot identity / persistent session / home memory
    # ------------------------------------------------------------------

    def create_bot(self, *, name: str, persona: str = "", system_prompt: str = "") -> Bot:
        name = (name or "").strip()
        if not name:
            raise ValueError("bot name must be non-empty")
        bot = Bot(name=name, persona=persona or "", system_prompt=system_prompt or "")
        self.store.save_bot(bot)
        return bot

    def update_bot(self, bot_id: str, **fields) -> Bot:
        bot = self.store.get_bot(bot_id)
        if bot is None:
            raise KeyError(f"unknown bot: {bot_id}")
        for key in ("name", "persona", "system_prompt"):
            if key in fields and fields[key] is not None:
                setattr(bot, key, str(fields[key]))
        from agent.supervisor.models import _now_iso

        bot.updated_at = _now_iso()
        self.store.save_bot(bot)
        self._bot_sessions.pop(bot_id, None)
        return bot

    def get_bot(self, bot_id: str) -> Bot | None:
        return self.store.get_bot(bot_id)

    def list_bots(self) -> list[Bot]:
        return self.store.list_bots()

    def bot_memory(self, bot_id: str):
        if self.store.get_bot(bot_id) is None:
            raise KeyError(f"unknown bot: {bot_id}")
        return bot_home_memory(self.workspace_root, bot_id)

    def _bot_session(self, bot_id: str) -> BotSession:
        bot = self.store.get_bot(bot_id)
        if bot is None:
            raise KeyError(f"unknown bot: {bot_id}")
        session = self._bot_sessions.get(bot_id)
        if session is None:
            session = BotSession(self, bot)
            self._bot_sessions[bot_id] = session
        return session

    async def bot_chat(self, bot_id: str, text: str, *, source: str = "user") -> dict:
        if not (text or "").strip():
            raise ValueError("message must be non-empty")
        return await self._bot_session(bot_id).run(text, source=source)

    # ------------------------------------------------------------------
    # Thread payload helpers
    # ------------------------------------------------------------------

    def thread_activity(self, thread: Thread) -> dict:
        """Read-only derived liveness for a Thread (never persisted).

        Covers the inbox-promotion window: ``_complete_run`` flips the Thread
        to idle via the terminal listener before ``_promote_inbox_after_run``
        starts the follow-up run, so ``thread.status`` alone is not enough.
        """
        worker = thread.worker or {}
        subagent_id = worker.get("subagent_id")
        active_run_id = None
        inbox_size = 0
        subagent_exists = False
        if subagent_id and self.subagent_manager.get_subagent(subagent_id) is not None:
            subagent_exists = True
            active = self.subagent_manager.active_run(subagent_id)
            if active is not None:
                active_run_id = active.run_id
            inbox_size = self.subagent_manager.inbox_size(subagent_id)
        running = bool(active_run_id) or (
            thread.status == "running" and subagent_exists
        )
        return {
            "active_run_id": active_run_id,
            "running": running,
            "inbox_size": inbox_size,
            "queued": inbox_size > 0,
        }

    def list_threads_payload(self, *, bot_id: str | None = None, limit: int = 20) -> dict:
        threads = self.threads.list_threads(bot_id=bot_id)
        bounded = max(1, min(int(limit or 20), 100))
        items = []
        for t in threads[:bounded]:
            item = {
                "id": t.id,
                "bot_id": t.bot_id,
                "goal": t.goal,
                "gate": t.gate,
                "status": t.status,
                "route": t.route,
                "dedupe_key": t.dedupe_key,
                "subscriber_mode": t.subscriber_mode,
                "worker": t.worker,
                "budget": t.budget,
                "updated_at": t.updated_at,
            }
            item.update(self.thread_activity(t))
            items.append(item)
        return {
            "threads": items,
            "count": min(len(threads), bounded),
            "truncated": len(threads) > bounded,
        }

    def read_thread_payload(self, thread_id: str, *, limit: int = 24) -> dict:
        payload = self.threads.read_thread(thread_id, limit=limit)
        thread = self.threads.get_thread(thread_id)
        if thread is not None:
            payload["activity"] = self.thread_activity(thread)
        return payload

    def get_owned_thread(self, thread_id: str | None, bot_id: str):
        """Return ``(thread, error_payload)`` with Bot ownership enforced."""
        if not thread_id:
            return None, {"status": "error", "error": "missing_thread_id", "bot_id": bot_id}
        thread = self.threads.get_thread(thread_id)
        if thread is None:
            return None, {
                "status": "error",
                "error": "unknown_thread",
                "thread_id": thread_id,
                "bot_id": bot_id,
            }
        if bot_id is not None and thread.bot_id != bot_id:
            return None, {
                "status": "error",
                "error": "thread_not_owned",
                "thread_id": thread_id,
                "bot_id": bot_id,
            }
        return thread, None

    def run_owned_by_bot(self, run_id: str, bot_id: str) -> bool:
        for thread in self.threads.list_threads(bot_id=bot_id):
            worker = thread.worker or {}
            if run_id == worker.get("run_id") or run_id in (worker.get("run_ids") or []):
                return True
        return False

    def workflow_access_error(self, workflow_id: str, bot_id: str) -> dict | None:
        """Authorize Router GetWorkflow/artifact access to a workflow.

        Workflows carry no bot field; ownership is inferred from the Threads of
        the subagent ids recorded in the scheduler's node states.  This check
        is **fail-closed**: when the scheduler is unregistered (e.g. after a
        process restart) or no owner evidence is available, access is denied
        with an explicit ``workflow_ownership_unavailable`` error rather than
        silently allowing a cross-Bot read.
        """
        if not workflow_id:
            return {
                "error": "workflow_ownership_unavailable",
                "forbidden": True,
                "workflow_id": workflow_id,
                "bot_id": bot_id,
            }
        scheduler = self.subagent_manager.get_workflow(workflow_id)
        if scheduler is None:
            return {
                "error": "workflow_ownership_unavailable",
                "forbidden": True,
                "workflow_id": workflow_id,
                "bot_id": bot_id,
            }
        states = getattr(scheduler, "_states", None) or {}
        subagent_ids: set[str] = set()
        for state in states.values():
            if getattr(state, "subagent_id", None):
                subagent_ids.add(state.subagent_id)
            for sid in getattr(state, "subagent_ids", ()) or ():
                if sid:
                    subagent_ids.add(sid)
            for slot in getattr(state, "item_runs", ()) or ():
                sid = getattr(slot, "subagent_id", None)
                if sid:
                    subagent_ids.add(sid)
        if not subagent_ids:
            return {
                "error": "workflow_ownership_unavailable",
                "forbidden": True,
                "workflow_id": workflow_id,
                "bot_id": bot_id,
            }
        owners: set[str] = set()
        for sid in subagent_ids:
            thread = self._find_thread_for_subagent(sid)
            if thread is not None:
                owners.add(thread.bot_id)
        if not owners:
            return {
                "error": "workflow_ownership_unavailable",
                "forbidden": True,
                "workflow_id": workflow_id,
                "bot_id": bot_id,
            }
        if owners != {bot_id}:
            return {
                "error": "workflow_not_owned",
                "forbidden": True,
                "workflow_id": workflow_id,
                "bot_id": bot_id,
            }
        return None

    def _find_thread_for_subagent(self, subagent_id: str):
        thread = self.store.find_thread_for_worker(subagent_id)
        if thread is None and subagent_id in self._subagent_threads:
            thread = self.threads.get_thread(self._subagent_threads[subagent_id])
        return thread

    def resolve_owned_worker_target(
        self,
        *,
        thread_id: str | None,
        subagent_id: str | None,
        bot_id: str | None,
    ):
        """Resolve a Worker target with independent Bot ownership + binding checks.

        A caller may pass ``thread_id``, ``subagent_id``, or both.  Every
        supplied identifier is independently checked against the current Bot:
        a Bot-owned thread cannot be combined with another Bot's subagent to
        bypass ownership, and thread/subagent must belong to the same Thread.
        Returns ``(target_subagent_id, thread, error_payload)``.
        """
        thread = None
        if thread_id:
            thread, error = self.get_owned_thread(thread_id, bot_id)
            if error is not None:
                return None, None, error
        if subagent_id:
            owner_thread = self._find_thread_for_subagent(subagent_id)
            if owner_thread is None:
                return None, None, {
                    "status": "error",
                    "error": "unknown_worker",
                    "subagent_id": subagent_id,
                    "thread_id": thread.id if thread is not None else None,
                    "bot_id": bot_id,
                }
            if bot_id is not None and owner_thread.bot_id != bot_id:
                return None, None, {
                    "status": "error",
                    "error": "thread_not_owned",
                    "thread_id": owner_thread.id,
                    "subagent_id": subagent_id,
                    "bot_id": bot_id,
                }
            if thread is not None and owner_thread.id != thread.id:
                return None, None, {
                    "status": "error",
                    "error": "thread_subagent_mismatch",
                    "thread_id": thread.id,
                    "subagent_id": subagent_id,
                    "owner_thread_id": owner_thread.id,
                    "bot_id": bot_id,
                }
            if thread is None:
                thread = owner_thread
        if thread is None:
            return None, None, {
                "status": "error",
                "error": "missing_target",
                "bot_id": bot_id,
            }
        target = subagent_id or (thread.worker.get("subagent_id") if thread else None)
        if not target:
            return None, None, {
                "status": "error",
                "error": "unknown_worker",
                "thread_id": thread.id,
                "bot_id": bot_id,
            }
        target_owner = self._find_thread_for_subagent(target)
        if target_owner is None:
            return None, None, {
                "status": "error",
                "error": "unknown_worker",
                "thread_id": thread.id,
                "subagent_id": target,
                "bot_id": bot_id,
            }
        if bot_id is not None and target_owner.bot_id != bot_id:
            return None, None, {
                "status": "error",
                "error": "thread_not_owned",
                "thread_id": target_owner.id,
                "subagent_id": target,
                "bot_id": bot_id,
            }
        if target_owner.id != thread.id:
            return None, None, {
                "status": "error",
                "error": "thread_subagent_mismatch",
                "thread_id": thread.id,
                "subagent_id": target,
                "owner_thread_id": target_owner.id,
                "bot_id": bot_id,
            }
        return target, thread, None

    def artifact_owned_by_bot(self, scope_id: str, bot_id: str) -> bool:
        if scope_id == f"bot-{bot_id}":
            return True
        if scope_id.startswith("worker-"):
            return self.run_owned_by_bot(scope_id[len("worker-"):], bot_id)
        # AgentLoop sets artifact_scope_is_run=True for subagents, so a Worker's
        # tool-result spill artifacts are scoped by its run_id (no prefix).
        return self.run_owned_by_bot(scope_id, bot_id)

    def read_artifact(
        self,
        ref: str,
        *,
        offset: int = 0,
        limit: int = DEFAULT_READ_LIMIT,
        bot_id: str | None = None,
    ) -> dict:
        if bot_id is not None:
            try:
                parsed = ArtifactRef.parse(ref)
            except ValueError:
                parsed = None
            forbidden = False
            forbid_reason = "artifact_not_owned"
            if parsed is not None and parsed.kind == AGENT_KIND:
                forbidden = not self.artifact_owned_by_bot(parsed.scope_id, bot_id)
            elif parsed is not None and parsed.kind == WORKFLOW_KIND:
                wf_error = self.workflow_access_error(parsed.scope_id, bot_id)
                forbidden = wf_error is not None
                if wf_error is not None:
                    forbid_reason = str(
                        wf_error.get("error") or "workflow_ownership_unavailable"
                    )
            if parsed is not None and forbidden:
                return {
                    "ref": ref,
                    "missing": True,
                    "forbidden": True,
                    "error": "artifact_not_owned",
                    "offset": max(int(offset), 0),
                    "limit": limit,
                    "total_chars": 0,
                    "truncated": False,
                    "content": "",
                    "reason": forbid_reason,
                }
        resolver = ArtifactResolver(
            self.workspace_root,
            workflow_store=lambda wid: self.subagent_manager.workflow_store(wid, create=False),
        )
        try:
            return resolver.read(ref, offset=offset, limit=limit)
        except Exception as exc:  # noqa: BLE001 - return structured missing page
            return {
                "ref": ref,
                "missing": True,
                "offset": max(int(offset), 0),
                "limit": limit,
                "total_chars": 0,
                "truncated": False,
                "content": "",
                "reason": f"{type(exc).__name__}: {exc}",
            }

    # ------------------------------------------------------------------
    # Routing: Fast Path + Slow Path
    # ------------------------------------------------------------------

    def _parse_rule_route(
        self, text: str, thread_id: str | None
    ) -> tuple[str | None, str]:
        if thread_id:
            return thread_id, text
        stripped = text.strip()
        if stripped.startswith("/thread"):
            parts = stripped.split(None, 2)
            if parts and parts[0] == "/thread":
                if len(parts) < 2:
                    return None, text
                target = parts[1]
                body = parts[2] if len(parts) >= 3 else ""
                return target, body
        if stripped.startswith("@thread:"):
            rest = stripped[len("@thread:"):]
            parts = rest.split(None, 1)
            target = parts[0] if parts else ""
            body = parts[1] if len(parts) > 1 else ""
            if target:
                return target, body
        return None, text

    def _append_incoming(self, thread_id: str, text: str, source: str) -> None:
        self.threads.append_user(thread_id, text, source=source)

    def _attach_dedupe(self, thread: Thread, canonical: str | None) -> None:
        if not canonical:
            return
        if not thread.dedupe_key:
            thread.dedupe_key = canonical
        if canonical not in thread.dedupe_keys:
            thread.dedupe_keys.append(canonical)

    def knows_actor_run(self, bot_id: str, actor_run_id: str) -> bool:
        for thread in self.threads.list_threads(bot_id=bot_id):
            worker = thread.worker or {}
            if actor_run_id == worker.get("run_id") or actor_run_id in (worker.get("run_ids") or []):
                return True
        for (_, run_id) in self._run_threads:
            if run_id == actor_run_id:
                return True
        return False

    async def send_message(
        self,
        bot_id: str,
        text: str,
        *,
        source: str = "user",
        thread_id: str | None = None,
        dedupe_key: str | None = None,
        actor_run_id: str | None = None,
        explicit_action: str | None = None,
        wait: bool = False,
        timeout_s: float | None = None,
    ) -> dict:
        if not (text or "").strip():
            raise ValueError("message must be non-empty")
        if self.store.get_bot(bot_id) is None:
            raise KeyError(f"unknown bot: {bot_id}")
        if explicit_action is not None and explicit_action not in ALLOWED_FAST_ACTIONS:
            return {
                "status": "error",
                "error": "unknown_action",
                "action": explicit_action,
                "route": "fast",
                "bot_id": bot_id,
            }
        routed_thread_id, routed_text = self._parse_rule_route(text, thread_id)
        if routed_thread_id is not None and not routed_text.strip():
            return {
                "status": "error",
                "error": "empty_message",
                "route": "rule",
                "bot_id": bot_id,
                "thread_id": routed_thread_id,
            }
        if explicit_action is not None and not routed_thread_id:
            return {
                "status": "error",
                "error": "missing_thread_id",
                "action": explicit_action,
                "route": "fast",
                "bot_id": bot_id,
            }
        request = SupervisorRequest(
            bot_id=bot_id,
            text=routed_text,
            source=source or "user",
            thread_id=routed_thread_id,
            dedupe_key=dedupe_key,
            actor_run_id=actor_run_id,
            explicit_action=explicit_action,
        )
        canonical = ThreadManager.canonical_dedupe_key(request.source, dedupe_key)

        # 1) (source, dedupe_key) dedupe — persisted in Thread metadata.
        existing = self.threads.find_by_dedupe(bot_id, canonical)
        if existing is not None:
            return {
                "status": "duplicate",
                "deduplicated": True,
                "route": "dedupe",
                "bot_id": bot_id,
                "thread_id": existing.id,
                "dedupe_key": canonical,
            }

        # 2) actor_run_id self-stimulus suppression.
        if actor_run_id and self.knows_actor_run(bot_id, actor_run_id):
            return {
                "status": "suppressed",
                "reason": "actor_self_stimulus",
                "route": "suppression",
                "bot_id": bot_id,
                "actor_run_id": actor_run_id,
            }

        # 3) Fast Path: thread hit / explicit mapping / rule route.
        if request.thread_id:
            thread = self.threads.get_thread(request.thread_id)
            if thread is None:
                return {
                    "status": "unknown_thread",
                    "route": "fast",
                    "bot_id": bot_id,
                    "thread_id": request.thread_id,
                }
            if thread.bot_id != bot_id:
                return {
                    "status": "error",
                    "error": "thread_not_owned",
                    "route": "fast",
                    "bot_id": bot_id,
                    "thread_id": request.thread_id,
                }
            result = await self._fast_action(
                thread, request, canonical, timeout_s=timeout_s
            )
            result.setdefault("route", "fast")
        else:
            # 4) Slow Path: fresh per-request read-only Router.
            result = await SupervisorRouter(self, request).route()
            result.setdefault("bot_id", bot_id)

        if wait and result.get("thread_id") and result.get("status") not in {
            "duplicate",
            "suppressed",
            "unknown_thread",
            "budget_exceeded",
        }:
            waited = await self.wait_for_thread(result["thread_id"], timeout_s=timeout_s)
            result["waited"] = {
                "status": waited.get("status"),
                "thread_id": waited.get("thread_id"),
                "thread": waited.get("thread"),
                "entries": waited.get("entries"),
            }
        return result

    async def _fast_action(
        self,
        thread: Thread,
        request: SupervisorRequest,
        canonical: str | None,
        *,
        timeout_s: float | None = None,
    ) -> dict:
        action = request.explicit_action or "dispatch"
        if action not in ALLOWED_FAST_ACTIONS:
            return {
                "status": "error",
                "error": "unknown_action",
                "action": action,
                "route": "fast",
                "bot_id": request.bot_id,
                "thread_id": thread.id,
            }
        if action == "steer":
            self._append_incoming(thread.id, request.text, request.source)
            self._attach_dedupe(thread, canonical)
            self.threads.save_thread(thread)
            result = self.steer_worker(
                thread_id=thread.id,
                message=request.text,
                bot_id=request.bot_id,
            )
            result["route"] = "fast"
            return result
        if action == "cancel":
            self._append_incoming(thread.id, request.text, request.source)
            self._attach_dedupe(thread, canonical)
            self.threads.save_thread(thread)
            result = await self.cancel_run(
                thread_id=thread.id, bot_id=request.bot_id
            )
            result["route"] = "fast"
            return result
        self._append_incoming(thread.id, request.text, request.source)
        self._attach_dedupe(thread, canonical)
        thread.route = "fast"
        self.threads.save_thread(thread)
        return await self._dispatch_to_thread(
            thread,
            task=request.text,
            source=request.source,
            actor_run_id=request.actor_run_id,
            canonical_dedupe=canonical,
            log_text=None,
            timeout_s=timeout_s,
        )

    async def dispatch_worker_tool(
        self,
        *,
        context,
        task: str,
        thread_id: str | None = None,
        goal: str | None = None,
        timeout_s: float | None = None,
    ) -> dict:
        task = (task or "").strip()
        if not task:
            return {"status": "error", "error": "empty_task"}
        canonical = ThreadManager.canonical_dedupe_key(context.source, context.dedupe_key)
        if thread_id:
            thread, error = self.get_owned_thread(thread_id, context.bot_id)
            if error is not None:
                return error
        else:
            thread = self.threads.find_by_dedupe(context.bot_id, canonical)
            if thread is None:
                thread = self.threads.create_thread(
                    context.bot_id,
                    goal=(goal or context.origin_text or task).strip(),
                    dedupe_key=canonical,
                )
        context.thread_id = thread.id
        if thread.id not in context.logged_threads:
            log_text = context.origin_text or task
            self._append_incoming(thread.id, log_text, context.source)
            context.logged_threads.add(thread.id)
        self._attach_dedupe(thread, canonical)
        thread.route = "router"
        self.threads.save_thread(thread)
        result = await self._dispatch_to_thread(
            thread,
            task=task,
            source=context.source,
            actor_run_id=context.actor_run_id,
            canonical_dedupe=canonical,
            log_text=None,
            timeout_s=timeout_s,
        )
        result["route"] = "router"
        return result

    async def _dispatch_to_thread(
        self,
        thread: Thread,
        *,
        task: str,
        source: str,
        actor_run_id: str | None = None,
        canonical_dedupe: str | None = None,
        log_text: str | None = None,
        timeout_s: float | None = None,
    ) -> dict:
        if log_text is not None:
            self._append_incoming(thread.id, log_text, source)
        self._attach_dedupe(thread, canonical_dedupe)
        worker = thread.worker
        subagent_id = worker.get("subagent_id")
        created_new_worker = False
        if not subagent_id or self.subagent_manager.get_subagent(subagent_id) is None:
            # Dispatch outside any ambient Router read-only mode ceiling: the
            # Worker runs in the project with the manager's configured mode.
            ceiling_token = set_mode_ceiling(None)
            try:
                created = self.subagent_manager.create_subagent(
                    name=f"worker-{thread.id[-6:]}",
                    description=thread.goal,
                )
            finally:
                reset_mode_ceiling(ceiling_token)
            subagent_id = created["subagent_id"]
            created_new_worker = True
            worker["subagent_id"] = subagent_id
            worker["run_id"] = None
            self._subagent_threads[subagent_id] = thread.id
        thread.status = "running"
        self.threads.save_thread(thread)
        try:
            ceiling_token = set_mode_ceiling(None)
            try:
                result = await self.subagent_manager.run_subagent(
                    subagent_id=subagent_id,
                    task=task,
                    wait=False,
                    max_time_s=timeout_s,
                    source=source or "inbox",
                    thread_id=thread.id,
                    actor_run_id=actor_run_id,
                    dedupe_key=canonical_dedupe,
                )
            finally:
                reset_mode_ceiling(ceiling_token)
        except DailyBudgetExceeded as exc:
            if created_new_worker and self.subagent_manager._discard_empty_subagent(subagent_id):
                worker["subagent_id"] = None
                worker["run_id"] = None
                self._subagent_threads.pop(subagent_id, None)
            self.threads.append_system(
                thread.id, f"[budget_exceeded] {bounded_worker_summary(str(exc), 200)}"
            )
            thread.status = "idle"
            self.threads.save_thread(thread)
            return {
                "status": "budget_exceeded",
                "thread_id": thread.id,
                "subagent_id": subagent_id,
                "reason": exc.to_dict(),
                "message": str(exc),
                "queued": False,
            }
        except Exception as exc:  # noqa: BLE001 - return structured error to Router/API
            logger.warning("Supervisor dispatch failed", exc_info=True)
            if created_new_worker and self.subagent_manager._discard_empty_subagent(subagent_id):
                worker["subagent_id"] = None
                worker["run_id"] = None
                self._subagent_threads.pop(subagent_id, None)
            self.threads.append_system(
                thread.id,
                f"[dispatch_error] {bounded_worker_summary(f'{type(exc).__name__}: {exc}', 200)}",
            )
            thread.status = "idle"
            self.threads.save_thread(thread)
            return {
                "status": "error",
                "thread_id": thread.id,
                "subagent_id": subagent_id,
                "reason": f"{type(exc).__name__}: {exc}",
                "queued": False,
            }
        status = str(result.get("status") or "unknown")
        run_id = result.get("run_id")
        if run_id:
            worker["run_id"] = run_id
            worker["subagent_id"] = subagent_id
            run_ids = list(worker.get("run_ids") or [])
            if run_id not in run_ids:
                run_ids.append(run_id)
            worker["run_ids"] = run_ids
            self._run_threads[(subagent_id, run_id)] = thread.id
        queued = bool(result.get("queued") or status in {"queued", "inbox_queued"})
        if status not in {"running", "queued", "inbox_queued"}:
            if status == "queue_full":
                self.threads.append_system(
                    thread.id,
                    f"[queue_full] {bounded_worker_summary(str(result.get('reason') or 'queue full'), 200)}",
                )
                if created_new_worker:
                    if self.subagent_manager._discard_empty_subagent(subagent_id):
                        worker["subagent_id"] = None
                        worker["run_id"] = None
                        self._subagent_threads.pop(subagent_id, None)
            thread.status = "idle"
        self.threads.save_thread(thread)
        active_worker = self.subagent_manager.active_run(subagent_id)
        payload = {
            "status": status,
            "thread_id": thread.id,
            "subagent_id": subagent_id,
            "run_id": run_id,
            "active_run_id": result.get("active_run_id")
            or (active_worker.run_id if active_worker is not None else None),
            "queued": queued,
            "reason": result.get("reason"),
        }
        if result.get("inbox_item_id"):
            payload["inbox_item_id"] = result["inbox_item_id"]
        if result.get("inbox_position") is not None:
            payload["inbox_position"] = result["inbox_position"]
        return payload

    async def wait_for_thread(self, thread_id: str, *, timeout_s: float | None = None) -> dict:
        thread = self.threads.get_thread(thread_id)
        if thread is None:
            raise KeyError(f"unknown thread: {thread_id}")
        worker = thread.worker or {}
        subagent_id = worker.get("subagent_id")
        status = thread.status
        waited: set[str] = set()
        if (
            subagent_id
            and self.subagent_manager.get_subagent(subagent_id) is not None
        ):
            while True:
                active = self.subagent_manager.active_run(subagent_id)
                if active is not None:
                    target_run = active.run_id
                else:
                    refreshed = self.threads.get_thread(thread_id)
                    target_run = (
                        (refreshed.worker or {}).get("run_id") if refreshed else None
                    )
                    if not target_run or target_run in waited:
                        break
                if target_run in waited:
                    break
                waited.add(target_run)
                try:
                    envelope = await self.subagent_manager.get_subagent_run(
                        subagent_id=subagent_id,
                        run_id=target_run,
                        wait=True,
                        timeout_s=timeout_s,
                    )
                    status = envelope.get("status")
                except (KeyError, TimeoutError, ValueError):
                    break
                # If a terminal run promoted queued inbox items into a
                # follow-up run, loop to wait for that run as well.
        payload = self.read_thread_payload(thread_id)
        payload["thread_id"] = thread_id
        payload["status"] = status
        return payload

    # ------------------------------------------------------------------
    # Router-facing control APIs
    # ------------------------------------------------------------------

    def steer_worker(
        self,
        *,
        thread_id: str | None = None,
        subagent_id: str | None = None,
        message: str,
        bot_id: str | None = None,
    ) -> dict:
        if not (message or "").strip():
            return {"status": "error", "error": "empty_message"}
        target, thread, error = self.resolve_owned_worker_target(
            thread_id=thread_id, subagent_id=subagent_id, bot_id=bot_id
        )
        if error is not None:
            return error
        if self.subagent_manager.get_subagent(target) is None:
            return {"status": "unknown_worker", "subagent_id": target}
        active = self.subagent_manager.active_run(target)
        if active is None:
            return {"status": "no_active_run", "subagent_id": target, "thread_id": thread.id if thread else None}
        item = self.subagent_manager.enqueue_worker_inbox(
            target,
            message,
            source="inbox",
            thread_id=thread.id if thread else None,
        )
        if item is None:
            return {
                "status": "queue_full",
                "reason": "worker inbox is full",
                "subagent_id": target,
                "thread_id": thread.id if thread else None,
            }
        if thread is not None:
            self.threads.append_system(
                thread.id,
                f"[steer] {bounded_worker_summary(message, 100)}",
            )
        return {
            "status": "steered",
            "thread_id": thread.id if thread else None,
            "subagent_id": target,
            "run_id": active.run_id,
            "inbox_item_id": item.item_id,
            "inbox_position": self.subagent_manager.inbox_size(target),
        }

    async def cancel_run(
        self,
        *,
        thread_id: str | None = None,
        subagent_id: str | None = None,
        run_id: str | None = None,
        bot_id: str | None = None,
    ) -> dict:
        target, thread, error = self.resolve_owned_worker_target(
            thread_id=thread_id, subagent_id=subagent_id, bot_id=bot_id
        )
        if error is not None:
            return error
        subagent_id = target
        if run_id is None:
            active = (
                self.subagent_manager.active_run(subagent_id)
                if subagent_id and self.subagent_manager.get_subagent(subagent_id) is not None
                else None
            )
            run_id = active.run_id if active is not None else thread.worker.get("run_id")
        if self.subagent_manager.get_subagent(subagent_id) is None:
            return {"status": "unknown_worker", "subagent_id": subagent_id}
        try:
            envelope = await self.subagent_manager.cancel_subagent_run(
                subagent_id=subagent_id, run_id=run_id
            )
        except KeyError as exc:
            return {"status": "error", "error": str(exc), "subagent_id": subagent_id}
        return {
            "status": envelope.get("status"),
            "thread_id": thread.id if thread else None,
            "subagent_id": subagent_id,
            "run_id": envelope.get("run_id"),
            "reason": envelope.get("reason"),
        }

    async def ask_user(self, *, title: str, body: str, options: list[str] | None = None) -> dict:
        question = Question(
            question_id=str(uuid.uuid4()),
            title=(title or "")[:80],
            body=body or "",
            options=list(options or []),
        )
        answer = await self.question_handler.ask_question(question)
        return {
            "question_id": question.question_id,
            "title": question.title,
            "answer": answer.answer,
        }

    # ------------------------------------------------------------------
    # Worker terminal result -> Thread (summary <=100 + trace link)
    # ------------------------------------------------------------------

    def _normalize_worker_trace(
        self,
        trace_dict: dict | None,
        *,
        task: str,
        status: str,
        content: str,
        session_id: str,
        run_id: str,
        mode: str = "build",
    ) -> dict:
        data = dict(trace_dict or {})
        data.setdefault("schema_version", "1.1")
        data["task_id"] = data.get("task_id") or session_id
        data["session_id"] = session_id
        data["run_id"] = run_id
        data.setdefault("mode", mode)
        data.setdefault("full_trace", False)
        data.setdefault("duration_seconds", 0.0)
        raw_steps = [dict(step) for step in (data.get("steps") or []) if isinstance(step, dict)]
        header = [s for s in raw_steps if s.get("type") == "run_started"]
        user = [s for s in raw_steps if s.get("type") == "user_message"]
        completion = [s for s in raw_steps if s.get("type") == "completion"]
        middle = [
            s for s in raw_steps
            if s.get("type") not in {"run_started", "user_message", "completion"}
        ]
        if not header:
            header = [{
                "type": "run_started",
                "data": {"mode": mode, "session_id": session_id, "run_id": run_id},
                "timestamp": time.time(),
            }]
        if not user:
            user = [{
                "type": "user_message",
                "data": {"content": bound_text(task or ""), "image_count": 0},
                "timestamp": time.time(),
            }]
        completion_step = {
            "type": "completion",
            "data": {
                "status": status,
                "content": bound_text(content or ""),
                "duration_seconds": 0.0,
            },
            "timestamp": time.time(),
        }
        steps = [header[0], user[0], *middle, completion_step]
        for index, step in enumerate(steps, 1):
            step["step"] = index
            step.setdefault("timestamp", time.time())
            step.setdefault("data", {})
        data["steps"] = steps
        return data

    def _on_worker_run_terminal(
        self, session: SubagentSessionRecord, run: SubagentRunRecord
    ) -> None:
        thread_id = (
            self._run_threads.get((session.subagent_id, run.run_id))
            or self._subagent_threads.get(session.subagent_id)
        )
        if not thread_id:
            found = self.store.find_thread_for_worker(session.subagent_id, run.run_id)
            if found is not None:
                thread_id = found.id
        if not thread_id or self.threads.get_thread(thread_id) is None:
            return
        full_text = (
            run.summary
            if run.status == "completed" and run.summary
            else (run.reason or run.summary or run.status)
        )
        result_ref = run.result_ref
        if result_ref is None:
            try:
                store = AgentArtifactStore.for_workspace(
                    self.workspace_root, f"worker-{run.run_id}"
                )
                result_ref = store.save_result("result", full_text or "")
                run.result_ref = result_ref
            except Exception:  # noqa: BLE001 - artifact write must not break result writeback
                logger.warning("Failed to persist worker result artifact", exc_info=True)
        trace = self._normalize_worker_trace(
            run.trace,
            task=run.task,
            status=run.status,
            content=full_text,
            session_id=session.subagent_id,
            run_id=run.run_id,
            mode=session.mode.value,
        )
        run.trace = trace
        trace_path = None
        try:
            trace_path = paths.worker_trace_path(self.workspace_root, run.run_id)
            atomic_write_text(trace_path, json.dumps(trace, indent=2, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            logger.warning("Failed to persist worker trace run_id=%s", run.run_id, exc_info=True)
            trace_path = None
        trace_ref = (
            f".asterwynd/traces/{run.run_id}.json" if trace_path is not None else None
        )
        try:
            self.threads.append_worker_result(
                thread_id,
                subagent_id=session.subagent_id,
                run_id=run.run_id,
                status=run.status,
                summary=full_text or run.status,
                trace_ref=trace_ref,
                result_ref=result_ref,
                tokens=run.usage.total_tokens,
                summary_limit=self._summary_chars,
            )
        except Exception:  # noqa: BLE001 - listener must not break run lifecycle
            logger.warning("Failed to write worker result into thread", exc_info=True)
