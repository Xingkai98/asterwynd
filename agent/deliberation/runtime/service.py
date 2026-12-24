"""DeliberationService: shared orchestration for CLI, Agent tools and Web."""
from __future__ import annotations

import asyncio
import functools
import os
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from agent.config import AsterwyndConfig
from agent.cost_tracker import CostLedger
from agent.deliberation.canonical import canonical_digest
from agent.deliberation.models import Snapshot
from agent.deliberation.parsing import SchemaError, validate_segment
from agent.deliberation.policy import ProfileRegistry, ResolvedProfile, TrustedComponents
from agent.deliberation.runtime.compiler import (
    BoundPlan,
    build_dry_run_info,
    compile_deliberation,
    estimate_structure,
    make_bound_scheduler,
    register_plan_with_manager,
)
from agent.deliberation.runtime.errors import DeliberationError
from agent.file_lock import exclusive_file_lock
from agent.deliberation.runtime.finalize import (
    FinalizeError,
    RunIndex,
    compute_terminal_digest,
    finalize,
)
from agent.deliberation.runtime.handles import DeliberationHandle, ReportHandle
from agent.deliberation.runtime.limits import (
    EffectiveLimits,
    ResolvedLane,
    TimeBudget,
    resolve_effective_limits,
    resolve_lanes,
)
from agent.deliberation.runtime.models import AllowlistModelResolver
from agent.deliberation.runtime.request import (
    RequestConfig,
    freeze_input,
    load_profile_dir_into_registry,
    load_request_file,
    parse_request_config,
    resolve_profile,
)
from agent.deliberation.runtime.scope import (
    DeliberationScope,
    build_scope_from_config,
    validate_web_exposure,
)
from agent.deliberation.runtime.supervisor import (
    DeliberationSupervisor,
    iso_after,
    utc_now_iso,
)
from agent.deliberation.runtime.tools import (
    attach_restricted_loop_assertions,
    build_restricted_loop,
)
from agent.deliberation.runtime.views import (
    get_deliberation_detail,
    get_evidence,
    handle_from_state,
    list_deliberations,
    read_deliberation_state,
    read_report_view,
    report_handle_from_state,
    sanitize_external,
)
from agent.deliberation_profiles.loader import (
    BuiltinProfiles,
    build_trusted_components,
    load_builtin_registry,
)
from agent.state_store import PersistenceError, StateStoreFactory, StateStoreError
from agent.subagent.manager import SubAgentManager
from agent.workspace_policy import WorkspacePolicy


_DEPLOYMENT_START_LOCK = threading.RLock()
_TERMINAL_OUTCOME_LIMIT = 64


def _serialized_start(func):
    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        with _DEPLOYMENT_START_LOCK:
            if kwargs.get("dry_run"):
                return func(self, *args, **kwargs)
            lock_path: Path | None = None
            scope = kwargs.get("scope") or getattr(self, "scope", None)
            state_root = getattr(scope, "state_root", None) if scope is not None else None
            if state_root is None:
                supervisor = getattr(self, "supervisor", None)
                store_factory = getattr(supervisor, "store_factory", None)
                state_root = getattr(store_factory, "state_root", None)
            if state_root is not None:
                try:
                    target = Path(state_root)
                    lock_path = target / ".deliberation-start.lock"
                except Exception:  # noqa: BLE001
                    lock_path = None
            if lock_path is None:
                return func(self, *args, **kwargs)
            lock_cm = exclusive_file_lock(lock_path)
            try:
                lock_cm.__enter__()
            except OSError:
                return func(self, *args, **kwargs)
            try:
                return func(self, *args, **kwargs)
            finally:
                lock_cm.__exit__(None, None, None)
    return wrapper


@dataclass
class PreparedDeliberation:
    request: RequestConfig
    profile: ResolvedProfile
    snapshot: Snapshot
    lanes: tuple[ResolvedLane, ...]
    analyst_lane: ResolvedLane | None
    limits: EffectiveLimits
    deadline: TimeBudget
    structure: dict[str, int]
    components: TrustedComponents
    input_cfg: Mapping[str, Any]
    bundle_path: Path | None = None


@dataclass
class RunState:
    workflow_id: str
    plan: BoundPlan
    store: StateStoreFactory
    manager: Any
    supervisor: DeliberationSupervisor
    prepared: PreparedDeliberation
    scope: DeliberationScope
    started_at: str
    initial_handle: DeliberationHandle
    scheduler: Any = None
    listener: RunIndex | None = None
    scheduler_task: asyncio.Task | None = None
    task: asyncio.Task | None = None
    status: str = "starting"
    cancel_requested: bool = False
    cancel_reason: str | None = None
    stop_reason: str | None = None
    batch_deadline_fired: bool = False
    report_handle: ReportHandle | None = None
    error: DeliberationError | None = None
    runner_error: str | None = None
    lease: dict[str, Any] = field(default_factory=dict)


class DeliberationService:
    """Shared product service used by CLI, Agent tools and Web.

    Scope/state-root/allow-list are deployment or session fixed.  Model calls
    happen only inside restricted bound runs; collect/finalize/report paths are
    model-free.
    """

    def __init__(
        self,
        scope: DeliberationScope | None = None,
        *,
        config: AsterwyndConfig | None = None,
        registry: ProfileRegistry | BuiltinProfiles | None = None,
        components: TrustedComponents | None = None,
        manager: SubAgentManager | None = None,
        ledger: CostLedger | None = None,
        resolve_model: Callable[[str], Any] | None = None,
        env: Mapping[str, str] | None = None,
        supervisor: DeliberationSupervisor | None = None,
        lease_ttl_s: float = 30.0,
        clock: Callable[[], float] | None = None,
        bound_loop_builder: Callable[..., Any] | None = None,
    ) -> None:
        self.scope = scope
        self.config = config
        self.registry = registry
        self.components = components
        self.manager = manager
        self.ledger = ledger
        self.resolve_model = resolve_model
        self.env = env
        self.supervisor = supervisor
        self.lease_ttl_s = lease_ttl_s
        self.clock = clock
        self._bound_loop_builder = bound_loop_builder
        self._store: StateStoreFactory | None = None
        self._builtin: BuiltinProfiles | None = None
        self._loaded_profile_dirs: set[tuple[int, str]] = set()
        self._runs: dict[str, RunState] = {}
        # Bounded terminal metadata: enough for a late get()/wait()/cancel()
        # in the owner process; full persisted state lives in StateStoreFactory.
        self._terminal_outcomes: OrderedDict[str, tuple[str, Any]] = OrderedDict()

    @classmethod
    def from_config(
        cls,
        config: AsterwyndConfig,
        *,
        workspace: str | Path | None = None,
        state_root: str | Path | None = None,
        entry_depth: int | None = None,
        **kwargs: Any,
    ) -> "DeliberationService":
        scope = build_scope_from_config(
            config,
            workspace=workspace,
            state_root=state_root,
            entry_depth=entry_depth,
        )
        return cls(scope=scope, config=config, **kwargs)

    # -- shared read helpers -------------------------------------------------

    def _ensure_store(self, scope: DeliberationScope | None = None) -> StateStoreFactory:
        scope = scope or self.scope
        if scope is None:
            raise DeliberationError("missing_scope", "deliberation scope is not configured")
        if self._store is None:
            self._store = scope.store_factory()
        return self._store

    @property
    def store(self) -> StateStoreFactory:
        return self._ensure_store()

    def _assert_workspace_owner(self, workflow_id: str) -> None:
        """Central workspace ownership check for all by-id service methods."""
        if self.scope is None:
            return
        plan = self.store.read_artifact_json(workflow_id, "delib.plan") or {}
        input_doc = self.store.read_artifact_json(workflow_id, "delib.input") or {}
        owner = None
        if isinstance(plan, Mapping):
            owner = plan.get("workspace_root")
        if not owner and isinstance(input_doc, Mapping):
            owner = input_doc.get("workspace_root")
        if not owner:
            raise DeliberationError(
                "not_found",
                f"deliberation {workflow_id!r} was not found in this workspace",
                detail={"workflow_id": workflow_id},
                exit_code=4,
            )
        try:
            mismatch = Path(owner).resolve() != Path(self.scope.workspace).resolve()
        except Exception:  # noqa: BLE001
            mismatch = True
        if mismatch:
            raise DeliberationError(
                "not_found",
                f"deliberation {workflow_id!r} was not found in this workspace",
                detail={"workflow_id": workflow_id},
                exit_code=4,
            )

    def list_profiles(
        self,
        *,
        registry: ProfileRegistry | BuiltinProfiles | None = None,
        scope: DeliberationScope | None = None,
    ) -> list[dict[str, Any]]:
        reg, _components, _scope = self._resolve_registry_components(
            registry or self.registry, scope or self.scope
        )
        return reg.list_profiles()

    def list(
        self,
        *,
        workspace: Path | None = None,
        status: str | None = None,
        now: Any = None,
        process_alive: Any = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return list_deliberations(
            self.store,
            workspace=workspace,
            status=status,
            now=now,
            process_alive=process_alive,
            limit=limit,
        )

    def detail(
        self,
        deliberation_id: str,
        *,
        now: Any = None,
        process_alive: Any = None,
    ) -> dict[str, Any]:
        self._assert_workspace_owner(deliberation_id)
        return get_deliberation_detail(
            self.store,
            deliberation_id,
            now=now,
            process_alive=process_alive,
        )

    def report_view(
        self,
        deliberation_id: str,
        *,
        view: str = "report",
        offset: int = 0,
        limit: int = 4000,
        section: str | None = None,
        conclusion_id: str | None = None,
        evidence_id: str | None = None,
        now: Any = None,
        process_alive: Any = None,
    ) -> dict[str, Any]:
        self._assert_workspace_owner(deliberation_id)
        return read_report_view(
            self.store,
            deliberation_id,
            view=view,
            offset=offset,
            limit=limit,
            section=section,
            conclusion_id=conclusion_id,
            evidence_id=evidence_id,
            now=now,
            process_alive=process_alive,
        )

    def evidence(
        self,
        deliberation_id: str,
        evidence_id: str,
        *,
        now: Any = None,
        process_alive: Any = None,
    ) -> dict[str, Any]:
        self._assert_workspace_owner(deliberation_id)
        return get_evidence(
            self.store,
            deliberation_id,
            evidence_id,
            now=now,
            process_alive=process_alive,
        )

    def revoke_group(
        self,
        deliberation_id: str,
        group_id: str,
        *,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Revoke a revocable DisplayGroup at the read/display layer only."""
        wf = self._validate_workflow_id(deliberation_id)
        self._assert_workspace_owner(wf)
        state = read_deliberation_state(self.store, wf)
        if state.get("status") == "running":
            raise DeliberationError(
                "not_terminal",
                f"deliberation {wf!r} is still running; cannot revoke a group yet",
                exit_code=4,
            )
        report = state.get("report") if isinstance(state.get("report"), Mapping) else {}
        groups = report.get("groups") if isinstance(report, Mapping) else []
        target = None
        for group in groups or []:
            if isinstance(group, Mapping) and group.get("id") == group_id:
                target = group
                break
        if target is None:
            raise DeliberationError(
                "not_found",
                f"display group {group_id!r} was not found in deliberation {wf!r}",
                detail={"workflow_id": wf, "group_id": group_id},
                exit_code=4,
            )
        if target.get("revocable") is False:
            raise DeliberationError(
                "group_not_revocable",
                f"display group {group_id!r} is not revocable",
                detail={"workflow_id": wf, "group_id": group_id},
                exit_code=4,
            )
        existing = self.store.read_artifact_json(wf, "delib.group_revocations") or {}
        revoked_list = [
            str(item)
            for item in (
                existing.get("revoked_group_ids")
                if isinstance(existing, Mapping)
                else []
            ) or []
            if isinstance(item, str)
        ]
        if group_id not in revoked_list:
            revoked_list.append(group_id)
            revoked_list = sorted(set(revoked_list))
            try:
                self.store.write_required_json(
                    wf,
                    "delib.group_revocations",
                    {
                        "schema_version": "deliberation.group_revocations.v1",
                        "workflow_id": wf,
                        "revoked_group_ids": revoked_list,
                        "reasons": {
                            **(
                                dict(existing.get("reasons") or {})
                                if isinstance(existing, Mapping)
                                and isinstance(existing.get("reasons"), Mapping)
                                else {}
                            ),
                            group_id: str(reason or "user revoked"),
                        },
                    },
                )
                self.store.workflow_store(wf).append_event(
                    {
                        "type": "display_group_revoked",
                        "schema_version": "deliberation.event.v1",
                        "workflow_id": wf,
                        "stage": "resolve",
                        "claim_ids": list(target.get("members") or []),
                        "rule_id": target.get("grouping_policy") or target.get("origin"),
                        "status": "revoked",
                        "detail_ref": f"artifact://workflow/{wf}/delib.decisions",
                        "reason": str(reason or "user revoked"),
                    }
                )
            except PersistenceError as exc:
                raise DeliberationError(
                    "persistence_error",
                    str(exc),
                    detail={"key": exc.key, "path": exc.path},
                    exit_code=4,
                ) from exc
        return {
            "workflow_id": wf,
            "deliberation_id": wf,
            "group_id": group_id,
            "revoked": True,
            "revoked_group_ids": revoked_list,
        }

    def active_count(self) -> int:
        return len([state for state in self._runs.values() if state.status in ("starting", "running", "finalizing")])

    # -- registry/components -------------------------------------------------

    def _resolve_registry_components(
        self,
        registry: ProfileRegistry | BuiltinProfiles | None,
        scope: DeliberationScope | None,
    ) -> tuple[ProfileRegistry, TrustedComponents, DeliberationScope | None]:
        if isinstance(registry, BuiltinProfiles):
            reg = registry.registry
            components = registry.components
        elif registry is not None:
            reg = registry
            if self.components is not None:
                components = self.components
            else:
                components = build_trusted_components()
                self.components = components
        else:
            if self._builtin is None:
                self._builtin = load_builtin_registry()
            reg = self._builtin.registry
            components = self._builtin.components
        if scope is not None and scope.profile_dir is not None:
            key = (id(reg), str(scope.profile_dir))
            if key not in self._loaded_profile_dirs:
                load_profile_dir_into_registry(scope, reg, components)
                self._loaded_profile_dirs.add(key)
        return reg, components, scope

    # -- request preparation -------------------------------------------------

    def _parse_request(self, request: Any) -> RequestConfig:
        if isinstance(request, RequestConfig):
            return request
        if isinstance(request, (str, Path)):
            return load_request_file(request)
        return parse_request_config(request)

    def _prepare(
        self,
        request: Any,
        *,
        registry: ProfileRegistry | BuiltinProfiles | None,
        scope: DeliberationScope,
        store_factory: StateStoreFactory | None,
    ) -> tuple[PreparedDeliberation, ProfileRegistry, TrustedComponents]:
        reg, components, _ = self._resolve_registry_components(
            registry or self.registry, scope
        )
        req = self._parse_request(request)
        profile = resolve_profile(reg, req)
        snapshot, input_cfg, bundle_path = freeze_input(
            profile, components, req, scope
        )
        lanes, analyst_lane, lane_warnings = resolve_lanes(
            req.participants,
            req.analyst,
            profile,
            scope,
        )
        req_limits = req.limits if isinstance(req.limits, Mapping) else {}
        max_fan_in_raw = req_limits.get(
            "max_fan_in", profile.spec.limits.get("max_fan_in", 10)
        )
        max_fan_in = (
            int(max_fan_in_raw)
            if isinstance(max_fan_in_raw, int)
            and not isinstance(max_fan_in_raw, bool)
            and max_fan_in_raw >= 2
            else 10
        )
        structure = estimate_structure(
            len(lanes), analyst_lane is not None, max_fan_in=max_fan_in
        )
        limits, deadline = resolve_effective_limits(
            scope,
            profile.spec,
            lanes,
            analyst_lane,
            req.limits,
            structure_estimates=structure,
            entry_depth=scope.entry_depth,
            warnings=lane_warnings,
        )
        prepared = PreparedDeliberation(
            request=req,
            profile=profile,
            snapshot=snapshot,
            lanes=lanes,
            analyst_lane=analyst_lane,
            limits=limits,
            deadline=deadline,
            structure=structure,
            components=components,
            input_cfg=input_cfg,
            bundle_path=bundle_path,
        )
        return prepared, reg, components

    def _compile(
        self,
        prepared: PreparedDeliberation,
        *,
        workflow_id: str,
        store_factory: StateStoreFactory,
    ) -> BoundPlan:
        return compile_deliberation(
            prepared.profile,
            prepared.snapshot,
            prepared.limits,
            workflow_id=workflow_id,
            lanes=prepared.lanes,
            analyst_lane=prepared.analyst_lane,
            time_budget=prepared.deadline,
            components=prepared.components,
            store_factory=store_factory,
            workspace=str(self.scope.workspace) if self.scope is not None else None,
        )

    def _new_workflow_id(self, store: StateStoreFactory) -> str:
        for _ in range(5):
            candidate = f"wf_delib_{uuid.uuid4().hex[:12]}"
            if (
                store.read_artifact(candidate, "delib.lease") is None
                and store.read_artifact(candidate, "delib.plan") is None
                and store.read_artifact(candidate, "delib.manifest") is None
            ):
                return candidate
        raise DeliberationError("workflow_id_exhausted", "failed to allocate workflow_id")

    def _validate_workflow_id(self, workflow_id: str) -> str:
        try:
            return validate_segment(workflow_id, "workflow_id")
        except SchemaError as exc:
            raise DeliberationError("invalid_workflow_id", str(exc)) from exc

    # -- dry run -------------------------------------------------------------

    def dry_run(
        self,
        request: Any,
        *,
        registry: ProfileRegistry | BuiltinProfiles | None = None,
        scope: DeliberationScope | None = None,
    ) -> dict[str, Any]:
        active_scope = self._ensure_scope(scope)
        store_factory = self._ensure_store(active_scope)
        prepared, _reg, _components = self._prepare(
            request,
            registry=registry,
            scope=active_scope,
            store_factory=store_factory,
        )
        # Dry-run shares compile validation but does not register or write.
        self._compile(
            prepared,
            workflow_id=self._validate_workflow_id("dry-run"),
            store_factory=store_factory,
        )
        warnings = list(dict.fromkeys(prepared.limits.warnings))
        info = build_dry_run_info(
            scope=active_scope,
            profile=prepared.profile,
            snapshot=prepared.snapshot,
            lanes=prepared.lanes,
            analyst=prepared.analyst_lane,
            limits=prepared.limits,
            deadline=prepared.deadline,
            structure=prepared.structure,
            oversubscription=prepared.limits.oversubscription,
            warnings=tuple(warnings),
        )
        info["warnings"] = warnings
        info["request_limits"] = prepared.request.limits
        info["input"] = {
            "kind": prepared.input_cfg.get("kind"),
            "bundle_path": str(prepared.bundle_path) if prepared.bundle_path else None,
        }
        return info

    # -- start ---------------------------------------------------------------

    def _ensure_scope(self, scope: DeliberationScope | None) -> DeliberationScope:
        if scope is not None:
            if self.scope is None:
                self.scope = scope
            elif scope != self.scope:
                raise DeliberationError(
                    "scope_mismatch",
                    "scope is deployment/session fixed and cannot change between calls",
                )
        if self.scope is None:
            raise DeliberationError("missing_scope", "deliberation scope is not configured")
        return self.scope

    def _default_resolve_model(
        self,
        explicit: Callable[[str], Any] | None,
        manager: SubAgentManager,
        scope: DeliberationScope,
    ) -> Callable[[str], Any]:
        if explicit is not None:
            return explicit
        if self.resolve_model is not None:
            return self.resolve_model
        if manager.resolve_model is not None:
            return manager.resolve_model
        return AllowlistModelResolver(scope, env=self.env)

    def _make_bound_builder(self, manager: SubAgentManager):
        if self._bound_loop_builder is not None:
            custom = self._bound_loop_builder

            def builder(**kwargs: Any):
                root_llm = manager.llm
                loop = custom(**kwargs)
                if loop is not None:
                    attach_restricted_loop_assertions(loop, manager, root_llm)
                return loop

            return builder

        def builder(**kwargs: Any):
            root_llm = manager.llm
            loop = build_restricted_loop(**kwargs)
            attach_restricted_loop_assertions(loop, manager, root_llm)
            return loop

        return builder

    def _ensure_manager(
        self,
        *,
        manager: SubAgentManager | None,
        scope: DeliberationScope,
        plan: BoundPlan,
        store: StateStoreFactory,
    ) -> SubAgentManager:
        ledger = self.ledger
        if manager is None:
            manager = self.manager
        if manager is None:
            daily_limit = 0.0
            reserve_per_call = 0.0
            if self.config is not None:
                budget = getattr(self.config, "cost_budget", None)
                if budget is not None:
                    daily_limit = float(getattr(budget, "daily_usd", 0.0) or 0.0)
                    reserve_per_call = float(getattr(budget, "reserve_usd_per_call", 0.0) or 0.0)
            if ledger is None:
                ledger = CostLedger(
                    daily_usd_limit=daily_limit,
                    reserve_usd_per_call=reserve_per_call,
                    ledger_path=store.ledger_path(),
                )
            manager = SubAgentManager(
                llm=None,
                config=self.config,
                workspace_policy=WorkspacePolicy(workspace_root=scope.workspace),
                cost_ledger=ledger,
                max_active=max(1, plan.effective_limits.max_active),
                max_queued_runs=max(0, plan.effective_limits.max_queued_runs),
                max_spawns=max(1, plan.effective_limits.max_spawns),
                max_depth=max(1, plan.effective_limits.max_depth),
                worker_inbox_enabled=False,
                state_store_factory=store,
            )
            self.manager = manager
        if manager.cost_ledger is None:
            if ledger is None:
                daily_limit = 0.0
                reserve_per_call = 0.0
                if self.config is not None:
                    budget = getattr(self.config, "cost_budget", None)
                    if budget is not None:
                        daily_limit = float(getattr(budget, "daily_usd", 0.0) or 0.0)
                        reserve_per_call = float(getattr(budget, "reserve_usd_per_call", 0.0) or 0.0)
                ledger = CostLedger(
                    daily_usd_limit=daily_limit,
                    reserve_usd_per_call=reserve_per_call,
                    ledger_path=store.ledger_path(),
                )
            manager.cost_ledger = ledger
        return manager

    @_serialized_start
    def start(
        self,
        request: Any,
        *,
        registry: ProfileRegistry | BuiltinProfiles | None = None,
        manager: SubAgentManager | None = None,
        resolve_model: Callable[[str], Any] | None = None,
        scope: DeliberationScope | None = None,
        workflow_id: str | None = None,
        dry_run: bool = False,
        owner_pid: int | None = None,
        enforce_concurrency: bool = True,
    ) -> DeliberationHandle | dict[str, Any]:
        active_scope = self._ensure_scope(scope)
        if self.supervisor is not None and self.supervisor.store_factory is not None:
            store = self.supervisor.store_factory
            self._store = store
        else:
            store = self._ensure_store(active_scope)
        if dry_run:
            return self.dry_run(request, registry=registry, scope=active_scope)
        if enforce_concurrency:
            active_map = self._active_workflows_by_workspace(store)
            limit = int(active_scope.deployment_limits.max_concurrent_deliberations)
            active = len(active_map)
            if limit > 0 and active >= limit:
                raise DeliberationError(
                    "max_concurrent_deliberations_exceeded",
                    f"active deliberations {active} reached deployment limit {limit}",
                    detail={"active": active, "limit": limit},
                )
            ws_limit = int(getattr(active_scope, "per_workspace_concurrency", 0) or 0)
            if ws_limit > 0:
                ws_key = str(Path(active_scope.workspace).resolve())
                ws_active = 0
                for owner in active_map.values():
                    if not owner:
                        continue
                    try:
                        if str(Path(owner).resolve()) == ws_key:
                            ws_active += 1
                    except Exception:  # noqa: BLE001
                        continue
                if ws_active >= ws_limit:
                    raise DeliberationError(
                        "per_workspace_concurrency_exceeded",
                        f"workspace already has {ws_active} active deliberation(s) (limit {ws_limit})",
                        detail={"active": ws_active, "limit": ws_limit},
                    )
        # Fail before any model call when there is no compliant write location.
        try:
            store.ensure_writable()
        except StateStoreError as exc:
            raise DeliberationError(
                exc.code,
                exc.message,
                detail={"path": exc.path},
                exit_code=4,
            ) from exc
        prepared, _reg, components = self._prepare(
            request,
            registry=registry,
            scope=active_scope,
            store_factory=store,
        )
        wf = (
            self._validate_workflow_id(workflow_id)
            if workflow_id is not None
            else self._new_workflow_id(store)
        )
        if workflow_id is not None and (
            store.read_artifact(wf, "delib.plan") is not None
            or store.read_artifact(wf, "delib.manifest") is not None
            or store.read_artifact(wf, "delib.lease") is not None
        ):
            raise DeliberationError(
                "workflow_exists", f"workflow_id {wf!r} already exists in state_root"
            )
        plan = self._compile(prepared, workflow_id=wf, store_factory=store)
        manager_obj = self._ensure_manager(
            manager=manager, scope=active_scope, plan=plan, store=store
        )
        root_llm_before = manager_obj.llm
        resolver = self._default_resolve_model(resolve_model, manager_obj, active_scope)
        manager_obj.configure_bound_runtime(
            resolve_model=resolver,
            state_store_factory=store,
            bound_loop_builder=self._make_bound_builder(manager_obj),
        )
        register_plan_with_manager(manager_obj, plan)
        if manager_obj.llm is not root_llm_before:
            raise DeliberationError(
                "llm_mutation", "registering a bound plan must not mutate manager.llm"
            )
        scheduler = make_bound_scheduler(manager_obj, plan)
        try:
            scheduler.spec = plan.spec
        except Exception as exc:  # noqa: BLE001
            raise DeliberationError("invalid_plan", f"{type(exc).__name__}: {exc}") from exc
        supervisor = self.supervisor
        if supervisor is None:
            supervisor = DeliberationSupervisor(
                store,
                lease_ttl_s=self.lease_ttl_s,
                clock=self.clock,
            )
            self.supervisor = supervisor
        elif supervisor.store_factory is not store:
            supervisor = DeliberationSupervisor(
                store,
                lease_ttl_s=self.lease_ttl_s,
                clock=self.clock,
            )
            self.supervisor = supervisor

        now_iso = utc_now_iso(supervisor.clock)
        profile_obj = {
            "id": plan.resolved_profile.spec.id,
            "version": plan.resolved_profile.spec.version,
            "digest": plan.resolved_profile.spec.digest,
        }
        plan_doc = plan.to_dict()
        plan_doc.update(
            {
                "workflow_id": wf,
                "created_at": now_iso,
                "input_hash": plan.snapshot.input_hash,
                "snapshot_id": plan.snapshot.snapshot_id,
                "subject_id": plan.snapshot.subject_id,
                "evidence_scope": plan.snapshot.evidence_scope,
                "profile": profile_obj,
                "warnings": list(plan.effective_limits.warnings),
                "handler_ids": {
                    node_id: getattr(handler, "handler_id", None)
                    for node_id, handler in plan.handlers.items()
                },
                "graph_edges": [edge.to_dict() for edge in plan.spec.edges],
                "graph_nodes": [
                    {
                        "id": node.id,
                        "kind": node.kind,
                        "mode": getattr(node, "mode", None),
                    }
                    for node in plan.spec.nodes
                ],
                "workspace_root": str(active_scope.workspace),
            }
        )
        input_doc = {
            "schema_version": "deliberation.input.v1",
            "workflow_id": wf,
            "created_at": now_iso,
            "profile": profile_obj,
            "snapshot": plan.snapshot.to_dict(),
            "snapshot_id": plan.snapshot.snapshot_id,
            "input_hash": plan.snapshot.input_hash,
            "subject_id": plan.snapshot.subject_id,
            "revision": plan.snapshot.revision,
            "evidence_scope": plan.snapshot.evidence_scope,
            "expected_participants": [p.to_dict() for p in plan.roster],
            "analyst": plan.analyst.to_dict() if plan.analyst is not None else None,
            "required_checks": [c.to_dict() for c in plan.required_checks],
            "oversubscription": list(plan.oversubscription),
            "warnings": list(plan.effective_limits.warnings),
            "limits": plan.effective_limits.to_dict(),
            "deadline": plan.deadline.to_dict(),
            "bindings_hash": plan.bindings_hash,
            "spec_hash": plan.spec_hash,
            "manifest_hash": plan.manifest_hash,
            "workspace_root": str(active_scope.workspace),
        }
        initial_handle = DeliberationHandle(
            deliberation_id=wf,
            workflow_id=wf,
            status="running",
            started_at=now_iso,
            owner_pid=int(os.getpid() if owner_pid is None else owner_pid),
            profile=profile_obj,
            participant_count=len(plan.lanes),
            preview=(
                f"running profile={profile_obj['id']}@{profile_obj['version']} "
                f"participants={len(plan.lanes)} evidence_scope={plan.snapshot.evidence_scope}"
            ),
        )
        try:
            store.write_required_json(wf, "delib.input", input_doc)
            store.write_required_json(wf, "delib.plan", plan_doc)
            store.workflow_store(wf).append_event(
                {
                    "type": "frozen",
                    "schema_version": "deliberation.event.v1",
                    "workflow_id": wf,
                    "at": now_iso,
                    "stage": "freeze",
                    "participant_ids": [lane.participant_id for lane in plan.lanes],
                    "claim_ids": [],
                    "evidence_ids": [],
                    "status": "frozen",
                    "detail_ref": f"artifact://workflow/{wf}/delib.plan",
                }
            )
        except PersistenceError as exc:
            self._cleanup_registration(manager_obj, wf, plan=plan)
            raise DeliberationError(
                "persistence_error",
                str(exc),
                detail={"key": exc.key, "path": exc.path},
                exit_code=4,
            ) from exc
        except Exception as exc:  # noqa: BLE001
            self._cleanup_registration(manager_obj, wf, plan=plan)
            raise DeliberationError(
                "persistence_error",
                f"failed to persist initial deliberation artifacts: {exc}",
                exit_code=4,
            ) from exc
        try:
            lease = supervisor.create_lease(
                wf,
                owner_pid=initial_handle.owner_pid,
                started_at=now_iso,
                batch_deadline_s=float(plan.deadline.max_wall_time_s),
                profile=profile_obj,
                participant_count=len(plan.lanes),
            )
        except PersistenceError as exc:
            self._cleanup_registration(manager_obj, wf, plan=plan)
            raise DeliberationError(
                "persistence_error",
                str(exc),
                detail={"key": exc.key, "path": exc.path},
                exit_code=4,
            ) from exc
        run_index = RunIndex(
            workflow_id=wf, expected_nodes=plan.expected_nodes, plan=plan
        )
        manager_obj.add_run_listener(run_index.observe)
        state = RunState(
            workflow_id=wf,
            plan=plan,
            store=store,
            manager=manager_obj,
            supervisor=supervisor,
            prepared=prepared,
            scope=active_scope,
            started_at=now_iso,
            initial_handle=initial_handle,
            scheduler=scheduler,
            listener=run_index,
            lease=lease,
        )
        self._runs[wf] = state
        supervisor.register_controller(wf, state)
        supervisor.update_lease(wf, config_digest=canonical_digest(plan_doc.get("effective_limits", {})))
        try:
            managed = supervisor.start_task(wf, self._drive(state), lease=lease)
            state.task = managed.task
        except Exception as exc:  # noqa: BLE001
            try:
                manager_obj.remove_run_listener(run_index.observe)
            except Exception:  # noqa: BLE001
                pass
            self._cleanup_registration(manager_obj, wf, plan=plan)
            self._runs.pop(wf, None)
            state.status = "failed"
            state.error = DeliberationError(
                "start_failed", f"{type(exc).__name__}: {exc}", exit_code=4
            )
            try:
                supervisor.update_lease(
                    wf,
                    status="failed",
                    error_code="start_failed",
                    finished_at=utc_now_iso(supervisor.clock),
                )
            except Exception:  # noqa: BLE001
                pass
            try:
                supervisor.release_workflow(wf)
            except Exception:  # noqa: BLE001
                pass
            raise state.error from exc
        return initial_handle

    def _cleanup_registration(self, manager: Any, workflow_id: str, *, plan: Any = None) -> None:
        binding_ids = (
            [binding.binding_id for binding in plan.bindings.values()]
            if plan is not None and hasattr(plan, "bindings")
            else None
        )
        release = getattr(manager, "release_bound_workflow", None)
        if callable(release):
            try:
                release(workflow_id, binding_ids=binding_ids)
                return
            except TypeError:
                try:
                    release(workflow_id)
                    return
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                pass
        try:
            manager.remove_bound_context(workflow_id)
        except Exception:  # noqa: BLE001
            pass
        try:
            bound = getattr(manager, "_bound_workflows", None)
            if isinstance(bound, set):
                bound.discard(workflow_id)
        except Exception:  # noqa: BLE001
            pass

    def _active_lease_workspaces(self, store: StateStoreFactory) -> dict[str, str]:
        """Live leases on the shared state root (cross-service/process view)."""
        from datetime import datetime, timezone

        from agent.deliberation.runtime.views import _lease_live

        now_ts = self.clock() if callable(self.clock) else time.time()
        now_dt = datetime.fromtimestamp(float(now_ts), tz=timezone.utc)
        active: dict[str, str] = {}
        try:
            workflow_ids = store.list_workflow_ids()
        except Exception:  # noqa: BLE001
            workflow_ids = []
        for wid in workflow_ids:
            lease = store.read_artifact_json(wid, "delib.lease")
            live, _reason = _lease_live(lease, now=now_dt)
            if not live:
                continue
            owner = ""
            try:
                plan = store.read_artifact_json(wid, "delib.plan") or {}
                if isinstance(plan, Mapping):
                    owner = str(plan.get("workspace_root") or "")
                if not owner:
                    inp = store.read_artifact_json(wid, "delib.input") or {}
                    if isinstance(inp, Mapping):
                        owner = str(inp.get("workspace_root") or "")
            except Exception:  # noqa: BLE001
                owner = ""
            active[wid] = owner
        return active

    def _active_workflows_by_workspace(
        self, store: StateStoreFactory | None = None
    ) -> dict[str, str]:
        active: dict[str, str] = {}
        for wf, state in self._runs.items():
            if state.status in ("starting", "running", "finalizing"):
                try:
                    owner = str(Path(state.scope.workspace).resolve())
                except Exception:  # noqa: BLE001
                    owner = str(state.scope.workspace)
                active[wf] = owner
        if self.supervisor is not None:
            scope = self.scope or (next(iter(self._runs.values())).scope if self._runs else None)
            owner = str(Path(scope.workspace).resolve()) if scope is not None else ""
            for wf in self.supervisor.active_workflows():
                active.setdefault(wf, owner)
        target_store = store or self._store
        if target_store is not None:
            for wf, owner in self._active_lease_workspaces(target_store).items():
                active.setdefault(wf, owner)
        return active

    def _active_workflow_ids(self) -> set[str]:
        return set(self._active_workflows_by_workspace(self._store))

    # -- background driver ---------------------------------------------------

    def _stored_artifact_keys(self, store: StateStoreFactory, workflow_id: str) -> list[str]:
        results = store.workflow_dir(workflow_id) / "results"
        if not results.is_dir():
            return []
        try:
            return sorted(
                entry.name for entry in results.iterdir() if entry.is_file() and not entry.is_symlink()
            )
        except OSError:
            return []

    async def _drive(self, state: RunState) -> ReportHandle:
        try:
            return await self._drive_inner(state)
        finally:
            self._release_run_resources(state)

    def _release_run_resources(self, state: RunState) -> None:
        """Release per-run memory after terminal settlement (I2).

        Persisted report/manifest/lease remain in the StateStoreFactory; the
        process keeps only a bounded terminal outcome entry for late wait/get.
        """
        wf = state.workflow_id
        if state.report_handle is not None:
            outcome: tuple[str, Any] = ("ok", state.report_handle)
        else:
            error = state.error
            if error is None:
                error = DeliberationError(
                    "internal_error",
                    "deliberation ended without a report handle or error",
                    exit_code=4,
                )
            outcome = ("error", error)
        self._terminal_outcomes[wf] = outcome
        self._terminal_outcomes.move_to_end(wf)
        while len(self._terminal_outcomes) > _TERMINAL_OUTCOME_LIMIT:
            self._terminal_outcomes.popitem(last=False)
        if self._runs.get(wf) is state:
            self._runs.pop(wf, None)
        manager = state.manager
        if manager is not None:
            try:
                listener = state.listener
                if listener is not None:
                    manager.remove_run_listener(listener.observe)
            except Exception:  # noqa: BLE001
                pass
            self._cleanup_registration(manager, wf, plan=state.plan)
        supervisor = state.supervisor
        release = getattr(supervisor, "release_workflow", None)
        if callable(release):
            try:
                release(wf)
            except Exception:  # noqa: BLE001
                pass

    def _terminal_outcome(self, workflow_id: str) -> tuple[str, Any] | None:
        return self._terminal_outcomes.get(workflow_id)

    async def _drive_inner(self, state: RunState) -> ReportHandle:
        wf = state.workflow_id
        plan = state.plan
        store = state.store
        manager = state.manager
        supervisor = state.supervisor
        run_index = state.listener
        assert run_index is not None
        scheduler = state.scheduler
        state.status = "running"
        run_task: asyncio.Task | None = None
        deadline_task: asyncio.Task | None = None
        try:
            try:
                run_task = asyncio.ensure_future(scheduler.run(plan.spec))
                state.scheduler_task = run_task
                deadline_seconds = max(float(plan.deadline.max_wall_time_s), 0.001)
                deadline_task = asyncio.ensure_future(
                    self._batch_deadline_watch(state, deadline_seconds)
                )
                try:
                    envelope = await run_task
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    state.runner_error = f"{type(exc).__name__}: {exc}"
                    try:
                        envelope = scheduler.status()
                    except Exception:  # noqa: BLE001
                        envelope = {
                            "status": "failed",
                            "nodes": [],
                            "diagnostics": {"runner_error": state.runner_error},
                        }
                    if isinstance(envelope, dict):
                        if envelope.get("status") in (None, "running", "declared"):
                            envelope["status"] = "failed"
                        envelope.setdefault("diagnostics", {})[
                            "runner_error"
                        ] = state.runner_error
                finally:
                    if deadline_task is not None:
                        deadline_task.cancel()
                        try:
                            await deadline_task
                        except (asyncio.CancelledError, Exception):  # noqa: BLE001
                            pass
            finally:
                try:
                    manager.remove_run_listener(run_index.observe)
                except Exception:  # noqa: BLE001
                    pass
            if not isinstance(envelope, dict):
                envelope = scheduler.status()
            if not isinstance(envelope, dict):
                envelope = {"status": "failed", "nodes": [], "diagnostics": {}}
            if state.batch_deadline_fired:
                envelope.setdefault("diagnostics", {})["batch_deadline_fired"] = True
            if state.cancel_requested:
                envelope.setdefault("diagnostics", {})["cancel_requested"] = True
            persistence_error = (
                (envelope.get("diagnostics") or {}).get("persistence_error")
                if isinstance(envelope.get("diagnostics"), Mapping)
                else None
            )
            if isinstance(persistence_error, Mapping):
                try:
                    store.workflow_store(wf).append_event(
                        {
                            "type": "report_failed",
                            "schema_version": "deliberation.event.v1",
                            "workflow_id": wf,
                            "stage": "execute",
                            "status": "persistence_error",
                            "at": utc_now_iso(),
                            "reason": str(persistence_error.get("message") or "persistence_error"),
                        }
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise DeliberationError(
                    "persistence_error",
                    str(persistence_error.get("message") or "required artifact persistence failed"),
                    detail=dict(persistence_error),
                    exit_code=4,
                )
            # Determine stop reason and workflow status (kept separate).
            if state.cancel_requested:
                stop_reason = "cancelled"
            elif state.batch_deadline_fired:
                stop_reason = "batch_deadline"
            elif state.stop_reason is not None:
                stop_reason = state.stop_reason
            elif envelope.get("status") == "budget_exceeded":
                stop_reason = "budget_exceeded"
            elif envelope.get("status") == "graph_recursion_exceeded":
                stop_reason = "graph_recursion_exceeded"
            elif envelope.get("status") == "cancelled":
                stop_reason = "cancelled"
            elif envelope.get("status") == "failed":
                stop_reason = "workflow_error"
            else:
                stop_reason = None
            state.stop_reason = stop_reason
            workflow_status = str(envelope.get("status") or "unknown")
            run_index.workflow_status = workflow_status
            run_index.reconcile(
                envelope,
                listener_records=dict(run_index.records),
                stored_artifacts=self._stored_artifact_keys(store, wf),
                expected=plan.expected_nodes,
                run_lookup=manager.find_run,
            )
            finished_iso = utc_now_iso(supervisor.clock)
            terminal_key = compute_terminal_digest(run_index, plan, stop_reason)
            ledger = manager.cost_ledger or self.ledger
            state.status = "finalizing"

            def _do_finalize():
                return finalize(
                    run_index,
                    plan=plan,
                    store=store,
                    ledger=ledger,
                    scheduler_envelope=envelope,
                    stop_reason=stop_reason,
                    run_window=(state.started_at, finished_iso),
                    workflow_status=workflow_status,
                )

            try:
                result = await supervisor.finalize_once(wf, terminal_key, _do_finalize)
            except FinalizeError as exc:
                error = DeliberationError(
                    exc.code,
                    exc.message,
                    detail=exc.detail,
                    exit_code=exc.exit_code or 4,
                )
                state.error = error
                state.status = "failed"
                supervisor.update_lease(
                    wf,
                    status="failed",
                    error_code=error.code,
                    finished_at=finished_iso,
                )
                raise error from exc
            except PersistenceError as exc:
                error = DeliberationError(
                    "persistence_error",
                    str(exc),
                    detail={"key": exc.key, "path": exc.path},
                    exit_code=4,
                )
                state.error = error
                state.status = "failed"
                supervisor.update_lease(
                    wf,
                    status="failed",
                    error_code="persistence_error",
                    finished_at=finished_iso,
                )
                raise error from exc
            handle = result.get("handle") if isinstance(result, dict) else result
            if not isinstance(handle, ReportHandle):
                raise DeliberationError(
                    "finalize_invalid", "finalize did not return a ReportHandle", exit_code=4
                )
            state.report_handle = handle
            state.status = "terminal"
            supervisor.update_lease(
                wf,
                status=handle.completeness,
                workflow_status=handle.workflow_status,
                finished_at=finished_iso,
                manifest_published=True,
                accounting_incomplete=False,
            )
            return handle
        except asyncio.CancelledError:
            error = DeliberationError(
                "cancelled", "deliberation background task was cancelled", exit_code=130
            )
            state.error = error
            state.status = "failed"
            try:
                supervisor.update_lease(
                    wf,
                    status="failed",
                    error_code="cancelled",
                    finished_at=utc_now_iso(supervisor.clock),
                )
            except Exception:  # noqa: BLE001
                pass
            raise
        except DeliberationError as exc:
            state.error = exc
            if state.status != "failed":
                state.status = "failed"
                try:
                    supervisor.update_lease(
                        wf,
                        status="failed",
                        error_code=exc.code,
                        finished_at=utc_now_iso(supervisor.clock),
                    )
                except Exception:  # noqa: BLE001
                    pass
            raise
        except BaseException as exc:  # noqa: BLE001
            error = DeliberationError(
                "internal_error",
                f"{type(exc).__name__}: {exc}",
                exit_code=4,
            )
            state.error = error
            state.status = "failed"
            try:
                supervisor.update_lease(
                    wf,
                    status="failed",
                    error_code="internal_error",
                    finished_at=utc_now_iso(supervisor.clock),
                )
            except Exception:  # noqa: BLE001
                pass
            raise error from exc

    async def _batch_deadline_watch(self, state: RunState, seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        if state.status in ("terminal", "failed") or state.report_handle is not None:
            return
        if state.cancel_requested:
            return
        state.batch_deadline_fired = True
        state.stop_reason = "batch_deadline"
        try:
            state.supervisor.update_lease(
                state.workflow_id,
                batch_deadline_fired=True,
            )
        except Exception:  # noqa: BLE001
            pass
        scheduler = state.scheduler
        if scheduler is not None:
            try:
                scheduler.cancel("cancelled: batch deadline", include_pending=True)
            except Exception:  # noqa: BLE001
                pass

    # -- get / cancel / wait -------------------------------------------------

    def _running_handle(self, state: RunState) -> DeliberationHandle:
        base = state.initial_handle
        preview = base.preview
        if state.cancel_requested:
            preview = f"cancel requested ({state.cancel_reason}); awaiting finalize"
        elif state.status == "finalizing":
            preview = "finalizing no-model report"
        return DeliberationHandle(
            deliberation_id=base.deliberation_id,
            workflow_id=base.workflow_id,
            status="running",
            started_at=base.started_at,
            owner_pid=base.owner_pid,
            profile=base.profile,
            participant_count=base.participant_count,
            preview=preview,
        )

    def _handle_from_state_dict(self, state: Mapping[str, Any]) -> DeliberationHandle:
        data = handle_from_state(state)
        return DeliberationHandle(
            deliberation_id=data["deliberation_id"],
            workflow_id=data["workflow_id"],
            status=data["status"],
            started_at=data["started_at"],
            owner_pid=data["owner_pid"],
            profile=data["profile"],
            participant_count=data["participant_count"],
            preview=data["preview"],
        )

    def get(self, deliberation_id: str, *, now: Any = None, process_alive: Any = None) -> DeliberationHandle | ReportHandle:
        wf = deliberation_id
        local = self._runs.get(wf)
        if local is not None:
            managed = local.supervisor.get_managed(wf)
            if managed is not None and not managed.task.done():
                return self._running_handle(local)
            if local.error is not None:
                raise local.error
            if local.report_handle is not None:
                return local.report_handle
            if managed is not None and managed.result is not None:
                return managed.result
            if local.status in ("starting", "running", "finalizing"):
                return self._running_handle(local)
        outcome = self._terminal_outcome(wf)
        if outcome is not None:
            status, value = outcome
            if status == "ok":
                return value
            raise value
        self._assert_workspace_owner(wf)
        state = read_deliberation_state(
            self.store, wf, now=now, process_alive=process_alive
        )
        if state.get("published"):
            return report_handle_from_state(state)
        return self._handle_from_state_dict(state)

    def cancel(
        self,
        deliberation_id: str,
        *,
        reason: str = "user requested",
        now: Any = None,
        process_alive: Any = None,
    ) -> DeliberationHandle:
        wf = deliberation_id
        local = self._runs.get(wf)
        if local is not None:
            managed = local.supervisor.get_managed(wf)
            if managed is not None and managed.task.done():
                if local.error is not None:
                    raise local.error
                if local.report_handle is not None:
                    raise DeliberationError(
                        "already_terminal",
                        f"deliberation {wf!r} is already terminal",
                        detail={"workflow_id": wf, "completeness": local.report_handle.completeness},
                        exit_code=4,
                    )
            if local.status not in ("starting", "running", "finalizing", "terminal", "failed"):
                pass
            if local.status in ("terminal", "failed"):
                raise DeliberationError(
                    "already_terminal",
                    f"deliberation {wf!r} is already terminal",
                    detail={"workflow_id": wf, "status": local.status},
                    exit_code=4,
                )
            if not local.cancel_requested:
                reason_text = str(reason or "user requested").strip() or "user requested"
                cancel_reason = (
                    reason_text if reason_text.lower().startswith("cancelled")
                    else f"cancelled: {reason_text}"
                )
                local.cancel_requested = True
                local.cancel_reason = cancel_reason
                local.stop_reason = "cancelled"
                try:
                    local.supervisor.update_lease(
                        wf,
                        cancel_requested=True,
                        cancel_reason=cancel_reason,
                    )
                except Exception:  # noqa: BLE001
                    pass
                scheduler = local.scheduler
                if scheduler is not None:
                    try:
                        scheduler.cancel(cancel_reason, include_pending=True)
                    except Exception:  # noqa: BLE001
                        pass
            return self._running_handle(local)
        outcome = self._terminal_outcome(wf)
        if outcome is not None:
            status, value = outcome
            detail: dict[str, Any] = {"workflow_id": wf}
            if status == "ok" and isinstance(value, ReportHandle):
                detail["completeness"] = value.completeness
            else:
                detail["status"] = "failed"
            raise DeliberationError(
                "already_terminal",
                f"deliberation {wf!r} is already terminal",
                detail=detail,
                exit_code=4,
            )
        self._assert_workspace_owner(wf)
        state = read_deliberation_state(
            self.store, wf, now=now, process_alive=process_alive
        )
        if state.get("published"):
            raise DeliberationError(
                "already_terminal",
                f"deliberation {wf!r} is already terminal",
                detail={
                    "workflow_id": wf,
                    "workflow_status": state.get("workflow_status"),
                    "completeness": state.get("completeness"),
                },
                exit_code=4,
            )
        if state.get("orphaned") or state.get("status") != "running":
            raise DeliberationError(
                "orphaned",
                f"deliberation {wf!r} is orphaned or incomplete and cannot be cancelled",
                detail={"workflow_id": wf, "reason": state.get("reason")},
                exit_code=4,
            )
        lease = state.get("lease") if isinstance(state.get("lease"), Mapping) else None
        if isinstance(lease, Mapping) and lease.get("owner_pid") != os.getpid():
            raise DeliberationError(
                "not_owner",
                f"deliberation {wf!r} is owned by pid {lease.get('owner_pid')}",
                detail={"workflow_id": wf, "owner_pid": lease.get("owner_pid")},
                exit_code=4,
            )
        # Same pid but no controller in this service instance.
        raise DeliberationError(
            "not_owner",
            f"deliberation {wf!r} is running in another owner instance",
            detail={"workflow_id": wf, "owner_pid": os.getpid()},
            exit_code=4,
        )

    async def wait(
        self,
        deliberation_id: str,
        *,
        now: Any = None,
        process_alive: Any = None,
    ) -> ReportHandle:
        wf = deliberation_id
        local = self._runs.get(wf)
        if local is not None:
            if local.report_handle is not None:
                return local.report_handle
            if local.error is not None and (
                local.task is None or local.task.done()
            ):
                raise local.error
            try:
                result = await local.supervisor.wait(wf)
            except DeliberationError as exc:
                # The run may have settled and released its supervisor entry
                # between the local lookup and supervisor.wait (I2 cleanup).
                outcome = self._terminal_outcome(wf)
                if outcome is not None:
                    status, value = outcome
                    if status == "ok":
                        local.report_handle = value
                        return value
                    raise value from exc
                if local.report_handle is not None:
                    return local.report_handle
                if local.error is not None:
                    raise local.error from exc
                raise
            except Exception as exc:  # noqa: BLE001
                if local.error is not None:
                    raise local.error from exc
                raise DeliberationError(
                    "internal_error", f"{type(exc).__name__}: {exc}", exit_code=4
                ) from exc
            if local.error is not None:
                raise local.error
            if isinstance(result, ReportHandle):
                local.report_handle = result
                return result
            if local.report_handle is not None:
                return local.report_handle
            raise DeliberationError(
                "finalize_invalid", "background task returned no ReportHandle", exit_code=4
            )
        outcome = self._terminal_outcome(wf)
        if outcome is not None:
            status, value = outcome
            if status == "ok":
                return value
            raise value
        # Cross-process / persisted wait.
        while True:
            state = read_deliberation_state(
                self.store, wf, now=now, process_alive=process_alive
            )
            if state.get("published"):
                return report_handle_from_state(state)
            if state.get("status") == "running":
                await asyncio.sleep(0.1)
                continue
            if state.get("orphaned"):
                raise DeliberationError(
                    "orphaned",
                    f"deliberation {wf!r} is orphaned/incomplete (manifest unpublished)",
                    detail={"workflow_id": wf, "reason": state.get("reason")},
                    exit_code=4,
                )
            raise DeliberationError(
                "incomplete",
                f"deliberation {wf!r} is incomplete (manifest unpublished)",
                detail={"workflow_id": wf},
                exit_code=4,
            )

    async def shutdown(self) -> None:
        if self.supervisor is not None:
            await self.supervisor.shutdown()

    def status_snapshot(self, deliberation_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.detail(deliberation_id, **kwargs)

    def safe_workflow_graph(self, deliberation_id: str) -> dict[str, Any]:
        """Safe workflow graph/node status projection for Web (no raw summary/refs)."""
        wf = deliberation_id
        self._assert_workspace_owner(wf)
        local = self._runs.get(wf)
        scheduler = local.scheduler if local is not None else None
        participants_map: dict[str, str] = {}
        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        workflow_status = None
        if scheduler is not None:
            try:
                envelope = scheduler.parent_envelope()
            except Exception:  # noqa: BLE001
                envelope = {}
            workflow_status = envelope.get("status")
            for node in envelope.get("nodes") or []:
                if not isinstance(node, Mapping):
                    continue
                nodes.append(
                    {
                        "id": node.get("id"),
                        "kind": node.get("kind"),
                        "status": node.get("status"),
                        "runs": node.get("runs"),
                        "reason": _safe_reason(node.get("reason")),
                    }
                )
            nodes.sort(key=lambda item: str(item.get("id") or ""))
            edges: list[dict[str, Any]] = []
            graph = getattr(scheduler, "workflow_graph_snapshot", None)
            if callable(graph):
                try:
                    snapshot = graph()
                    for edge in snapshot.get("edges") or []:
                        if not isinstance(edge, Mapping):
                            continue
                        edges.append(
                            {
                                "source": edge.get("from") or edge.get("source"),
                                "target": edge.get("to") or edge.get("target"),
                                "channel": edge.get("channel"),
                                "required": bool(edge.get("required", True)),
                                "kind": edge.get("kind"),
                                "status": edge.get("status"),
                            }
                        )
                except Exception:  # noqa: BLE001
                    edges = []
        try:
            detail = self.detail(wf)
        except DeliberationError:
            if not nodes:
                raise
            detail = {}
        participants_map = detail.get("participant_node_map") or {}
        if not nodes:
            events = []
            try:
                from agent.deliberation.runtime.views import read_safe_events

                events = read_safe_events(
                    self.store,
                    wf,
                    limit=500,
                    include_workflow_node_events=True,
                )
            except Exception:  # noqa: BLE001
                events = []
            node_map: dict[str, dict[str, Any]] = {}
            for event in events:
                if event.get("type") == "node_terminal" and event.get("node_id"):
                    nid = str(event["node_id"])
                    node_map[nid] = {
                        "id": nid,
                        "kind": node_map.get(nid, {}).get("kind"),
                        "status": event.get("status"),
                        "reason": _safe_reason(event.get("reason")),
                    }
            runs = (detail.get("workflow") or {}).get("nodes") or {}
            plan_doc = self.store.read_artifact_json(wf, "delib.plan") or {}
            if isinstance(plan_doc, Mapping):
                for gnode in plan_doc.get("graph_nodes") or []:
                    if not isinstance(gnode, Mapping) or not gnode.get("id"):
                        continue
                    nid = str(gnode["id"])
                    entry = node_map.setdefault(nid, {"id": nid, "kind": gnode.get("kind")})
                    entry["kind"] = entry.get("kind") or gnode.get("kind")
                for edge in plan_doc.get("graph_edges") or []:
                    if not isinstance(edge, Mapping):
                        continue
                    edges.append(
                        {
                            "source": edge.get("source") or edge.get("from"),
                            "target": edge.get("target") or edge.get("to"),
                            "channel": edge.get("channel"),
                            "required": bool(edge.get("required", True)),
                            "kind": edge.get("kind"),
                            "status": edge.get("status"),
                        }
                    )
            if isinstance(runs, Mapping):
                for nid, info in runs.items():
                    if not isinstance(info, Mapping):
                        continue
                    entry = node_map.setdefault(str(nid), {"id": str(nid), "kind": "subagent"})
                    entry["status"] = info.get("status") or entry.get("status")
                    entry["run_id"] = info.get("run_id")
            nodes = [node_map[key] for key in sorted(node_map)]
            workflow_status = detail.get("workflow_status")
        return {
            "schema_version": "deliberation.workflow_graph.v1",
            "workflow_id": wf,
            "deliberation_id": wf,
            "status": detail.get("status") if detail else None,
            "workflow_status": workflow_status or (detail.get("workflow_status") if detail else None),
            "completeness": detail.get("completeness") if detail else None,
            "nodes": sanitize_external(nodes),
            "edges": sanitize_external(edges),
            "participant_node_map": sanitize_external(participants_map),
            "refs": detail.get("refs") if detail else None,
            "boundary": "safe_workflow_projection_no_raw_outputs",
        }


def _safe_reason(reason: Any) -> Any:
    if reason is None:
        return None
    if not isinstance(reason, str):
        return str(reason)
    from agent.redaction import redact_text

    cleaned, _ = redact_text(reason)
    return cleaned[:400]


def create_service_from_config(
    config: AsterwyndConfig,
    *,
    workspace: str | Path | None = None,
    state_root: str | Path | None = None,
    manager: SubAgentManager | None = None,
    entry_depth: int | None = None,
    **kwargs: Any,
) -> DeliberationService:
    return DeliberationService.from_config(
        config,
        workspace=workspace,
        state_root=state_root,
        manager=manager,
        entry_depth=entry_depth,
        **kwargs,
    )


__all__ = [
    "DeliberationService",
    "PreparedDeliberation",
    "RunState",
    "create_service_from_config",
]
