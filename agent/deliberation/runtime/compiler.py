"""Compile a frozen profile/snapshot/limits into a BoundPlan for workflow.v1."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping

from agent.cost_tracker import compute_cost_cached
from agent.deliberation.canonical import canonical_copy, canonical_digest, canonical_json
from agent.deliberation.models import (
    Limits,
    Participant,
    RequiredCheck,
    Snapshot,
)
from agent.deliberation.parsing import SchemaError
from agent.deliberation.policy import ResolvedProfile, TrustedComponents
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.handlers import (
    GATHER_HANDLER_ID,
    HANDLER_VERSION,
    INDEX_HANDLER_ID,
    OUT_HANDLER_ID,
    HandlerContext,
    HandlerIO,
    HandlerRegistry,
    default_handler_registry,
)
from agent.deliberation.runtime.limits import (
    EffectiveLimits,
    ResolvedLane,
    TimeBudget,
)
from agent.deliberation.runtime.tools import BoundRunContext
from agent.subagent.binding import (
    PLAN_SCHEMA_VERSION,
    ROUTE_ANALYZE_LABEL,
    ROUTE_STOP_LABEL,
    BindingLLM,
    BindingLimits,
    BoundCollectHandler,
    ExpectedNode,
    RunBinding,
)
from agent.subagent.workflow import (
    WorkflowEdge,
    WorkflowNode,
    WorkflowSpec,
    parse_workflow_spec,
)

DEFAULT_MAX_FAN_IN = 10
INDEX_BINDING_MAX_TOKENS = 1024
GATHER_BINDING_MAX_TOKENS = 512
ROUTE_BINDING_MAX_TOKENS = 128
OUT_BINDING_MAX_TOKENS = 1024
COLLECT_BINDING_MAX_TIME_S = 10.0


def estimate_structure(
    participant_count: int,
    analyst_enabled: bool,
    *,
    max_fan_in: int = DEFAULT_MAX_FAN_IN,
) -> dict[str, int]:
    remaining = participant_count
    gather_count = 0
    while remaining > max_fan_in:
        groups = math.ceil(remaining / max_fan_in)
        gather_count += groups
        remaining = groups
    base = 4 if analyst_enabled else 2
    return {
        "participant_count": participant_count,
        "gather_count": gather_count,
        "node_count": participant_count + base + gather_count,
        "run_count": participant_count + (1 if analyst_enabled else 0),
    }


def build_evidence_adapters(
    components: TrustedComponents,
    policy: Any,
) -> dict[str, Any]:
    adapters: dict[str, Any] = {}
    capability_for_check: dict[tuple[str, str], str] = {}
    for capability_id, spec in components.checker_specs.items():
        capability_for_check[(spec.check_id, spec.checker_version)] = capability_id
    text_reader = None
    if getattr(policy, "object_text_reader", None):
        text_reader = components.object_text_readers.get(policy.object_text_reader)
    search_scope = None
    if getattr(policy, "search_scope", None):
        search_scope = components.search_scopes.get(policy.search_scope)
    for checker in policy.checkers:
        key = (checker.check_id, checker.checker_version)
        capability_id = capability_for_check.get(key)
        if capability_id is None:
            capability_id = capability_for_check.get((checker.check_id, checker.checker_version))
        if capability_id is not None and capability_id in components.evidence_checkers:
            adapter = components.evidence_checkers[capability_id]
            # Generic core checkers receive the profile-registered reader/scope;
            # if the profile omitted them the adapter stays None and returns
            # denied(capability_not_registered).
            if type(adapter).__name__ == "GenericEvidenceAdapter":
                try:
                    adapter = type(adapter)(
                        capability_id,
                        text_reader=text_reader,
                        search_scope=search_scope,
                    )
                except Exception:  # noqa: BLE001
                    pass
            adapters[checker.check_id] = adapter
    return adapters


@dataclass(frozen=True)
class BoundPlan:
    workflow_id: str
    spec: WorkflowSpec
    bindings: Mapping[str, RunBinding]
    handlers: Mapping[str, BoundCollectHandler]
    expected_nodes: tuple[ExpectedNode, ...]
    effective_limits: EffectiveLimits
    deadline: TimeBudget
    roster: tuple[Participant, ...]
    analyst: Participant | None
    analyst_enabled: bool
    resolved_profile: ResolvedProfile
    snapshot: Snapshot
    snapshot_handle: str
    lanes: tuple[ResolvedLane, ...] = field(default_factory=tuple)
    analyst_lane: ResolvedLane | None = None
    handler_context: HandlerContext | None = None
    required_checks: tuple[RequiredCheck, ...] = ()
    oversubscription: tuple[dict[str, Any], ...] = ()
    components: Any = field(default=None, repr=False, compare=False)
    store_factory: Any = field(default=None, repr=False, compare=False)
    workspace: str | None = field(default=None, repr=False, compare=False)
    manifest_hash: str = ""
    schema_version: str = PLAN_SCHEMA_VERSION

    @property
    def spec_hash(self) -> str:
        return self.spec.spec_hash

    @property
    def bindings_hash(self) -> str:
        return canonical_digest(
            {
                node_id: binding.digest
                for node_id, binding in sorted(self.bindings.items())
            }
        )

    def summary_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "workflow_id": self.workflow_id,
            "spec_hash": self.spec.spec_hash,
            "bindings_hash": self.bindings_hash,
            "profile": {
                "id": self.resolved_profile.spec.id,
                "version": self.resolved_profile.spec.version,
                "digest": self.resolved_profile.spec.digest,
            },
            "snapshot": {
                "snapshot_id": self.snapshot.snapshot_id,
                "input_hash": self.snapshot.input_hash,
                "handle": self.snapshot_handle,
                "evidence_scope": self.snapshot.evidence_scope,
            },
            "bindings": {
                node_id: binding.to_dict()
                for node_id, binding in sorted(self.bindings.items())
            },
            "effective_limits": self.effective_limits.to_dict(),
            "deadline": self.deadline.to_dict(),
            "roster": [participant.to_dict() for participant in self.roster],
            "analyst": self.analyst.to_dict() if self.analyst is not None else None,
            "expected_nodes": [item.to_dict() for item in self.expected_nodes],
            "required_checks": [item.to_dict() for item in self.required_checks],
            "oversubscription": list(self.oversubscription),
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.summary_dict()
        data["manifest_hash"] = self.manifest_hash
        return data


def _derive_required_checks(snapshot: Snapshot) -> tuple[RequiredCheck, ...]:
    checks: list[RequiredCheck] = []
    seen: set[tuple[Any, ...]] = set()
    for criterion in snapshot.criteria:
        if not criterion.check_id:
            continue
        key = (criterion.check_id, criterion.id)
        if key in seen:
            continue
        seen.add(key)
        checks.append(
            RequiredCheck(
                check_id=criterion.check_id,
                required=True,
                criterion_id=criterion.id,
                reason=f"criterion:{criterion.id}",
            )
        )
    return tuple(checks)


def compile_deliberation(
    profile: ResolvedProfile,
    snapshot: Snapshot,
    limits: EffectiveLimits,
    *,
    workflow_id: str,
    lanes: tuple[ResolvedLane, ...],
    analyst_lane: ResolvedLane | None,
    time_budget: TimeBudget,
    components: TrustedComponents,
    store_factory: Any,
    handler_registry: HandlerRegistry | None = None,
    max_fan_in: int | None = None,
    workspace: str | None = None,
) -> BoundPlan:
    if not workflow_id or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for ch in workflow_id):
        raise DeliberationError("invalid_workflow_id", f"invalid workflow_id {workflow_id!r}")
    policy = profile.policy
    if max_fan_in is None:
        value = getattr(limits, "max_fan_in", DEFAULT_MAX_FAN_IN)
        if isinstance(value, bool) or not isinstance(value, int) or value < 2:
            value = DEFAULT_MAX_FAN_IN
        max_fan_in = value
    analyst_enabled = analyst_lane is not None
    snapshot_handle = f"snapshot:{snapshot.snapshot_id}"
    handler_registry = handler_registry or default_handler_registry()
    io = HandlerIO(workflow_id=workflow_id, _factory=store_factory)
    evidence_adapters = build_evidence_adapters(components, policy)
    node_participants = {lane.node_id: lane for lane in lanes}
    analyst_node_lane = analyst_lane
    if analyst_lane is not None:
        node_participants = {**node_participants, "analyst": analyst_lane}

    nodes: list[WorkflowNode] = []
    edges: list[WorkflowEdge] = []
    bindings: dict[str, RunBinding] = {}
    gather_upstreams: dict[str, tuple[str, ...]] = {}
    gather_nodes: dict[str, WorkflowNode] = {}
    participant_node_ids = [lane.node_id for lane in lanes]

    for lane in lanes:
        nodes.append(
            WorkflowNode(
                id=lane.node_id,
                kind="subagent",
                mode="read_only",
                task=(
                    f"Independent pass for participant {lane.participant_id} "
                    f"(role={lane.role}, focus={','.join(lane.focus) or '-'}). "
                    "Review the frozen snapshot and return one PassOutput JSON object."
                ),
                name=lane.participant_id,
                description=f"deliberation participant {lane.participant_id} ({lane.role})",
                outputs=("result",),
                max_tokens=None,
                max_time_s=lane.binding_limits.max_time_s,
            )
        )
        bindings[lane.node_id] = RunBinding(
            binding_id=f"b_{workflow_id}_{lane.node_id}",
            node_id=lane.node_id,
            kind="subagent",
            llm=BindingLLM(
                model_key=lane.model_key,
                provider=lane.provider,
                model=lane.model,
                family=lane.family,
                max_output_tokens=lane.max_output_tokens,
                temperature=None,
                seed=None,
            ),
            tool_profile="restricted_v1",
            context_profile="snapshot_only_v1",
            limits=lane.binding_limits,
            snapshot_handle=snapshot_handle,
            participant_id=lane.participant_id,
            role=lane.role,
        )

    current_level = list(participant_node_ids)
    layer_index = 0
    while len(current_level) > max_fan_in:
        groups = [
            current_level[i : i + max_fan_in]
            for i in range(0, len(current_level), max_fan_in)
        ]
        next_level: list[str] = []
        for group_index, group in enumerate(groups):
            node_id = f"gather_{layer_index}_{group_index}"
            join = "best_effort" if layer_index == 0 else "all_required"
            deadline_s = time_budget.gather_deadline_s if join == "best_effort" else None
            node = WorkflowNode(
                id=node_id,
                kind="aggregate",
                join=join,
                strategy="collect",
                deadline_s=deadline_s,
                outputs=("result",),
                name=f"trusted gather {layer_index}.{group_index}",
                description="trusted no-model collect layer for participant refs",
            )
            nodes.append(node)
            gather_nodes[node_id] = node
            gather_upstreams[node_id] = tuple(group)
            for source in group:
                edges.append(
                    WorkflowEdge(
                        source=source,
                        target=node_id,
                        channel="summary",
                        required=True,
                        reducer="concat",
                    )
                )
            bindings[node_id] = RunBinding(
                binding_id=f"b_{workflow_id}_{node_id}",
                node_id=node_id,
                kind="collect",
                limits=BindingLimits(
                    max_tokens=GATHER_BINDING_MAX_TOKENS,
                    max_time_s=COLLECT_BINDING_MAX_TIME_S,
                    max_calls=0,
                    per_call_output_tokens=None,
                ),
                snapshot_handle=snapshot_handle,
                collect_handler_id=GATHER_HANDLER_ID,
                collect_handler_version=HANDLER_VERSION,
            )
            next_level.append(node_id)
        current_level = next_level
        layer_index += 1

    layered = bool(gather_nodes)
    index_join = "all_required" if layered else "best_effort"
    index_deadline = None if layered else time_budget.index_deadline_s
    nodes.append(
        WorkflowNode(
            id="index",
            kind="aggregate",
            join=index_join,
            strategy="collect",
            deadline_s=index_deadline,
            outputs=("result",),
            name="trusted index collect",
            description="trusted no-model initial validation and anonymous packet",
        )
    )
    for source in current_level:
        edges.append(
            WorkflowEdge(
                source=source,
                target="index",
                channel="summary",
                required=True,
                reducer="concat",
            )
        )
    bindings["index"] = RunBinding(
        binding_id=f"b_{workflow_id}_index",
        node_id="index",
        kind="collect",
        limits=BindingLimits(
            max_tokens=INDEX_BINDING_MAX_TOKENS,
            max_time_s=COLLECT_BINDING_MAX_TIME_S,
            max_calls=0,
            per_call_output_tokens=None,
        ),
        snapshot_handle=snapshot_handle,
        collect_handler_id=INDEX_HANDLER_ID,
        collect_handler_version=HANDLER_VERSION,
    )

    entry_ids: list[str] = list(participant_node_ids)
    terminal_id = "out"
    if analyst_enabled and analyst_node_lane is not None:
        nodes.append(
            WorkflowNode(
                id="gate",
                kind="route",
                cases=(),
                default=None,
                max_routes=1,
                outputs=("result",),
                name="trusted analyst gate",
                description="closed-label route selecting the analyst branch",
            )
        )
        # Route cases must be attached after construction using parse spec raw
        # (WorkflowNode is frozen; construct the final spec from dict below).
        nodes.append(
            WorkflowNode(
                id="analyst",
                kind="subagent",
                mode="read_only",
                task=(
                    "Compare anonymized records using ReadPacket and return "
                    "AnalysisOutput JSON; never invent ids or claim verification."
                ),
                name=analyst_node_lane.participant_id,
                description=f"deliberation analyst {analyst_node_lane.participant_id}",
                outputs=("result",),
                max_tokens=None,
                max_time_s=analyst_node_lane.binding_limits.max_time_s,
            )
        )
        bindings["analyst"] = RunBinding(
            binding_id=f"b_{workflow_id}_analyst",
            node_id="analyst",
            kind="subagent",
            llm=BindingLLM(
                model_key=analyst_node_lane.model_key,
                provider=analyst_node_lane.provider,
                model=analyst_node_lane.model,
                family=analyst_node_lane.family,
                max_output_tokens=analyst_node_lane.max_output_tokens,
                temperature=None,
                seed=None,
            ),
            tool_profile="restricted_v1",
            context_profile="snapshot_only_v1",
            limits=analyst_node_lane.binding_limits,
            snapshot_handle=snapshot_handle,
            participant_id=analyst_node_lane.participant_id,
            role=analyst_node_lane.role,
        )
        bindings["gate"] = RunBinding(
            binding_id=f"b_{workflow_id}_gate",
            node_id="gate",
            kind="route",
            limits=BindingLimits(
                max_tokens=ROUTE_BINDING_MAX_TOKENS,
                max_time_s=5.0,
                max_calls=0,
                per_call_output_tokens=None,
            ),
            snapshot_handle=snapshot_handle,
        )
        edges.append(
            WorkflowEdge(
                source="index",
                target="gate",
                channel="summary",
                required=True,
                reducer="concat",
            )
        )
        edges.append(
            WorkflowEdge(
                source="index",
                target="analyst",
                channel="summary",
                required=True,
                reducer="concat",
            )
        )
        edges.append(
            WorkflowEdge(
                source="gate",
                target="analyst",
                channel="summary",
                required=True,
                reducer=None,
            )
        )

    nodes.append(
        WorkflowNode(
            id="out",
            kind="aggregate",
            join="all_required",
            strategy="collect",
            outputs=("result",),
            name="trusted terminal out",
            description="unique terminal collect writing safe status and deterministic refs",
        )
    )
    bindings["out"] = RunBinding(
        binding_id=f"b_{workflow_id}_out",
        node_id="out",
        kind="collect",
        limits=BindingLimits(
            max_tokens=OUT_BINDING_MAX_TOKENS,
            max_time_s=COLLECT_BINDING_MAX_TIME_S,
            max_calls=0,
            per_call_output_tokens=None,
        ),
        snapshot_handle=snapshot_handle,
        collect_handler_id=OUT_HANDLER_ID,
        collect_handler_version=HANDLER_VERSION,
    )
    edges.append(
        WorkflowEdge(
            source="index",
            target="out",
            channel="summary",
            required=True,
            reducer="concat",
        )
    )
    if analyst_enabled:
        edges.append(
            WorkflowEdge(
                source="analyst",
                target="out",
                channel="summary",
                required=True,
                reducer="concat",
            )
        )

    expected_nodes: list[ExpectedNode] = [
        ExpectedNode(
            node_id=lane.node_id,
            participant_id=lane.participant_id,
            role=lane.role,
            required=True,
        )
        for lane in lanes
    ]
    if analyst_node_lane is not None:
        expected_nodes.append(
            ExpectedNode(
                node_id="analyst",
                participant_id=analyst_node_lane.participant_id,
                role=analyst_node_lane.role,
                required=True,
            )
        )

    handler_context = HandlerContext(
        workflow_id=workflow_id,
        snapshot=snapshot,
        policy=policy,
        resolved_profile=profile,
        roster=tuple(lanes),
        analyst=analyst_lane,
        analyst_enabled=analyst_enabled,
        expected_nodes=tuple(expected_nodes),
        io=io,
        evidence_adapters=evidence_adapters,
        snapshot_handle=snapshot_handle,
        node_participants=node_participants,
        gather_upstreams=gather_upstreams,
    )

    raw_spec: dict[str, Any] = {
        "schema_version": "workflow.v1",
        "goal": f"Deliberation {profile.spec.id}@{profile.spec.version} over {snapshot.subject_id}",
        "entry": entry_ids,
        "terminal": [terminal_id],
        "nodes": [],
        "edges": [],
        "recursion_limit": limits.recursion_limit,
        "max_nodes": limits.max_nodes,
        "max_runs": limits.max_runs,
    }
    for node in nodes:
        node_dict = node.to_dict()
        if node.id == "gate":
            node_dict["cases"] = [{"when": ROUTE_ANALYZE_LABEL, "to": "analyst"}]
            node_dict.pop("default", None)
            node_dict["max_routes"] = 1
        raw_spec["nodes"].append(node_dict)
    raw_spec["edges"] = [edge.to_dict() for edge in edges]
    try:
        spec = parse_workflow_spec(
            raw_spec,
            default_recursion_limit=limits.recursion_limit,
            default_max_nodes=limits.max_nodes,
            default_max_runs=limits.max_runs,
        )
    except SchemaError as exc:
        raise DeliberationError("invalid_plan", str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise DeliberationError("invalid_plan", f"{type(exc).__name__}: {exc}") from exc

    handlers: dict[str, BoundCollectHandler] = {}
    for node in spec.nodes:
        if node.kind != "aggregate":
            continue
        binding = bindings[node.id]
        handler = handler_registry.create(
            binding.collect_handler_id or "",
            binding.collect_handler_version or "",
            node_id=node.id,
            context=handler_context,
            binding=binding,
            node=node,
        )
        handlers[node.id] = handler

    # Plan-level invariants (§3.2 / §5.1).
    if spec.terminal != ("out",) and list(spec.terminal) != ["out"]:
        raise DeliberationError("invalid_plan", "bound plan terminal must be exactly [out]")
    if analyst_enabled:
        gate = spec.node("gate")
        data_in = spec.data_incoming("gate")
        if len(data_in) != 1 or data_in[0].source != "index":
            raise DeliberationError("invalid_plan", "gate must have only index as data incoming edge")
        if gate.default is not None:
            raise DeliberationError("invalid_plan", "gate must not declare a default branch")
    for node in spec.nodes:
        if node.id not in bindings:
            raise DeliberationError("missing_binding", f"node {node.id!r} has no RunBinding")
        if node.kind == "subagent" and node.max_tokens is not None:
            raise DeliberationError("invalid_plan", f"node {node.id!r} must not declare max_tokens")
        if node.kind == "aggregate":
            binding = bindings[node.id]
            if binding.collect_handler_id not in (
                INDEX_HANDLER_ID,
                GATHER_HANDLER_ID,
                OUT_HANDLER_ID,
            ) or not handler_registry.has(
                binding.collect_handler_id, binding.collect_handler_version or ""
            ):
                raise DeliberationError(
                    "collect_handler_not_registered",
                    f"node {node.id!r} collect handler is not registered with matching version",
                )
            if node.id not in handlers:
                raise DeliberationError(
                    "collect_handler_not_registered",
                    f"node {node.id!r} collect handler is missing",
                )
    if set(bindings) != {node.id for node in spec.nodes}:
        raise DeliberationError("invalid_plan", "bindings node set does not match spec nodes")
    expected_count = estimate_structure(
        len(lanes), analyst_enabled, max_fan_in=max_fan_in
    )
    if len(spec.nodes) != expected_count["node_count"]:
        raise DeliberationError(
            "invalid_plan",
            f"compiled node count {len(spec.nodes)} != expected {expected_count['node_count']}",
        )

    required_checks = _derive_required_checks(snapshot)
    plan = BoundPlan(
        workflow_id=workflow_id,
        spec=spec,
        bindings=bindings,
        handlers=handlers,
        expected_nodes=tuple(expected_nodes),
        effective_limits=limits,
        deadline=time_budget,
        roster=tuple(lane.participant for lane in lanes),
        analyst=(
            analyst_node_lane.participant if analyst_node_lane is not None else None
        ),
        analyst_enabled=analyst_enabled,
        resolved_profile=profile,
        snapshot=snapshot,
        snapshot_handle=snapshot_handle,
        lanes=tuple(lanes),
        analyst_lane=analyst_node_lane,
        handler_context=handler_context,
        required_checks=required_checks,
        oversubscription=tuple(limits.oversubscription),
        components=components,
        store_factory=store_factory,
        workspace=str(workspace) if workspace is not None else None,
    )
    manifest_hash = canonical_digest(plan.summary_dict())
    return BoundPlan(
        workflow_id=plan.workflow_id,
        spec=plan.spec,
        bindings=plan.bindings,
        handlers=plan.handlers,
        expected_nodes=plan.expected_nodes,
        effective_limits=plan.effective_limits,
        deadline=plan.deadline,
        roster=plan.roster,
        analyst=plan.analyst,
        analyst_enabled=plan.analyst_enabled,
        resolved_profile=plan.resolved_profile,
        snapshot=plan.snapshot,
        snapshot_handle=plan.snapshot_handle,
        lanes=plan.lanes,
        analyst_lane=plan.analyst_lane,
        handler_context=plan.handler_context,
        required_checks=plan.required_checks,
        oversubscription=plan.oversubscription,
        components=plan.components,
        store_factory=plan.store_factory,
        workspace=plan.workspace,
        manifest_hash=manifest_hash,
    )


def register_plan_with_manager(manager: Any, plan: BoundPlan) -> None:
    manager.register_bindings(plan.bindings.values())
    context = BoundRunContext(
        workflow_id=plan.workflow_id,
        snapshot=plan.snapshot,
        policy=plan.resolved_profile.policy,
        resolved_profile=plan.resolved_profile,
        components=plan.components,
        roster=plan.lanes,
        analyst=plan.analyst_lane,
        analyst_enabled=plan.analyst_enabled,
        node_participants=(
            {**{lane.node_id: lane for lane in plan.lanes}}
            | ({"analyst": plan.analyst_lane} if plan.analyst_lane is not None else {})
        ),
        snapshot_handle=plan.snapshot_handle,
        packet_ref=f"artifact://workflow/{plan.workflow_id}/delib.packet",
        store_factory=plan.store_factory,
        expected_nodes=plan.expected_nodes,
        gather_upstreams=plan.handler_context.gather_upstreams if plan.handler_context else {},
        config=getattr(manager, "config", None),
        packet_progress=(
            plan.handler_context.packet_progress if plan.handler_context else None
        ),
    )
    manager.register_bound_context(plan.workflow_id, context)
    register_bound = getattr(manager, "register_bound_workflow", None)
    if callable(register_bound):
        try:
            register_bound(plan.workflow_id, store_factory=plan.store_factory)
        except TypeError:
            register_bound(plan.workflow_id)


def make_bound_scheduler(manager: Any, plan: BoundPlan, *, bus: Any = None):
    from agent.subagent.scheduler import WorkflowScheduler
    from agent.subagent.binding import parse_run_binding

    return WorkflowScheduler(
        manager,
        bus=bus,
        workflow_id=plan.workflow_id,
        bound=True,
        bindings={k: v for k, v in plan.bindings.items()},
        collect_handlers=dict(plan.handlers),
        expected_nodes=plan.expected_nodes,
        budget_config=plan.effective_limits,
        max_active_override=plan.effective_limits.max_active,
        dispatch_capacity_override=(
            plan.effective_limits.max_active + plan.effective_limits.max_queued_runs
        ),
        limit_ceiling={
            "recursion_limit": plan.effective_limits.recursion_limit,
            "max_nodes": plan.effective_limits.max_nodes,
            "max_runs": plan.effective_limits.max_runs,
        },
    )


def build_dry_run_info(
    *,
    scope: Any,
    profile: ResolvedProfile,
    snapshot: Snapshot,
    lanes: tuple[ResolvedLane, ...],
    analyst: ResolvedLane | None,
    limits: EffectiveLimits,
    deadline: TimeBudget,
    structure: Mapping[str, int],
    oversubscription: tuple[dict[str, Any], ...] = (),
    warnings: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Side-effect-free dry-run preview (no provider calls, no artifacts)."""
    policy = profile.policy
    snapshot_text_estimate = len(
        canonical_json(
            {
                "subject": snapshot.subject_id,
                "criteria": [c.to_dict() for c in snapshot.criteria],
                "objects": [o.to_dict() for o in snapshot.objects[:60]],
            }
        )
    ) // 4
    lane_previews: list[dict[str, Any]] = []
    total_estimated_cost = 0.0
    total_estimated_input = 0
    total_output_upper = 0

    def _preview(lane: ResolvedLane, lane_kind: str) -> dict[str, Any]:
        nonlocal total_estimated_cost, total_estimated_input, total_output_upper
        role_text = str(lane.prompt_id or "generic")
        per_call_input = max(
            1,
            (snapshot_text_estimate + len(role_text) + 128) + 512,
        )
        max_calls = lane.binding_limits.max_calls
        repeated_input = per_call_input * max_calls
        per_call_out = lane.binding_limits.per_call_output_tokens or 32768
        output_upper = min(lane.binding_limits.max_tokens, per_call_out * max_calls)
        estimate = compute_cost_cached(
            lane.model, repeated_input, 0, 0, output_upper
        )
        total_estimated_cost += estimate.cost
        total_estimated_input += repeated_input
        total_output_upper += output_upper
        return {
            "participant_id": lane.participant_id,
            "node_id": lane.node_id,
            "kind": lane_kind,
            "role": lane.role,
            "model_key": lane.model_key,
            "provider": lane.provider,
            "model": lane.model,
            "family": lane.family,
            "limits": lane.binding_limits.to_dict(),
            "estimated_input_tokens_repeated": repeated_input,
            "output_upper_tokens": output_upper,
            "estimated_cost_usd": round(estimate.cost, 9),
            "cost_known": estimate.known,
        }

    for lane in lanes:
        lane_previews.append(_preview(lane, "independent"))
    if analyst is not None:
        lane_previews.append(_preview(analyst, "analyst"))
    return {
        "schema_version": "deliberation.dry_run.v1",
        "profile": {
            "id": profile.spec.id,
            "version": profile.spec.version,
            "digest": profile.spec.digest,
        },
        "snapshot": {
            "snapshot_id": snapshot.snapshot_id,
            "input_hash": snapshot.input_hash,
            "subject_id": snapshot.subject_id,
            "revision": snapshot.revision,
            "evidence_scope": snapshot.evidence_scope,
            "objects": len(snapshot.objects),
            "criteria": len(snapshot.criteria),
            "omitted": len(snapshot.omitted),
            "redaction_events": len(snapshot.redactions),
        },
        "graph": {
            "node_count": structure["node_count"],
            "participant_count": structure["participant_count"],
            "gather_nodes": structure["gather_count"],
            "expected_runs": structure["run_count"],
            "structure_limits": {
                "max_nodes": limits.max_nodes,
                "max_runs": limits.max_runs,
                "recursion_limit": limits.recursion_limit,
            },
        },
        "permissions": {
            "mode": "read_only",
            "tool_profile": "restricted_v1",
            "context_profile": "snapshot_only_v1",
            "allowed_models": sorted(scope.models),
            "workspace": str(scope.workspace),
            "state_root": str(scope.state_root),
            "input_roots": [str(root) for root in scope.input_roots],
            "requires_state_root_write": True,
            "non_authorized_writes": "none",
        },
        "participants": lane_previews,
        "limits": limits.to_dict(),
        "deadline": deadline.to_dict(),
        "effective_spawn_bucket": limits.effective_spawn_bucket,
        "max_depth": limits.max_depth,
        "estimated": {
            "input_tokens_repeated_total": total_estimated_input,
            "output_upper_tokens_total": total_output_upper,
            "cost_usd": round(total_estimated_cost, 9),
            "cost_limit_usd": limits.max_total_cost_usd,
            "note": "estimates assume worst-case repeated prompt input up to max_calls",
        },
        "oversubscription": list(oversubscription),
        "warnings": list(warnings),
        "model_calls_made": 0,
        "artifacts_created": False,
    }


__all__ = [
    "BoundPlan",
    "DEFAULT_MAX_FAN_IN",
    "build_dry_run_info",
    "build_evidence_adapters",
    "compile_deliberation",
    "estimate_structure",
    "make_bound_scheduler",
    "register_plan_with_manager",
]
