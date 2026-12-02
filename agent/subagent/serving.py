"""Workflow-aware serving metadata derivation (change ``agentic-serving-schedule``).

The workflow scheduler has an explicit DAG (``ExecutionPlan``) but no duration
model. This module derives a **hop-count structural proxy** over the data
edges and turns it into request-serving metadata:

- ``upstream_depth``: longest data-edge path from a node with no data incoming
  edge (route targets therefore become the root of a new data subgraph) to the
  node;
- ``downstream_hops``: longest data-edge path from the node to a data sink
  (``terminal`` in the DAG sense) — route *control* edges never count;
- ``slack_proxy = critical_len - (upstream_depth + downstream_hops)`` where
  ``critical_len`` is the maximum over the whole graph.

Priority is ``base + (critical_bonus if slack == 0) + min(upstream, depth_cap)``
clamped to ``[0, 9]``. This is deliberately *not* a duration-predicting critical
path and never consumes ``critical_path_s`` / ``WorkflowNode.deadline_s``.

The second half is the client-side transport adapter: A owns the canonical
``x-asterwynd-*`` headers and the single ``serving.emit_metadata_headers`` gate.
C only installs a run-scoped :class:`WorkflowServingOverrides` value into A's
``MetadataOverrides`` ContextVar. The value is protocol-compatible with
``agent.request_trace.MetadataOverrides`` and exposes ``deadline_ms`` as a
property, so A's per-request metadata snapshot recomputes the relative TTL from
the absolute monotonic workflow deadline at send time (``<= 0`` becomes the
1 ms "approximately expired" approximation; 0 keeps its canonical "no
deadline" meaning and is never sent for an expired deadline).
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, Sequence

#: Priority derived on the client is clamped to the configured top band. The
#: engine keeps the raw value (C's spec derives 0–9 for workflow requests).
MAX_DERIVED_PRIORITY = 9

#: Defaults mirror ``subagents.workflow.serving.*`` (config remains the source
#: of truth; these are the pure-function fallbacks used by tests/callers that
#: do not pass a config).
DEFAULT_BASE_PRIORITY = 0
DEFAULT_CRITICAL_BONUS = 3
DEFAULT_DEPTH_CAP = 6


class _GraphNode(Protocol):
    id: str
    kind: str


class _GraphEdge(Protocol):
    source: str
    target: str


class _Graph(Protocol):
    nodes: Sequence[_GraphNode]
    edges: Sequence[_GraphEdge]


@dataclass(frozen=True)
class StructuralMetrics:
    """Hop-count structural position of one node in the data-edge DAG."""

    upstream_depth: int
    downstream_hops: int
    slack_proxy: int


@dataclass(frozen=True)
class NodeServingPlan:
    """Derived serving priority plus the structural evidence behind it."""

    priority: int
    upstream_depth: int
    downstream_hops: int
    slack_proxy: int


def _data_edges(graph: _Graph) -> list[tuple[str, str]]:
    """Data edges only: an edge sourced by a ``route`` node is a control edge."""
    control_sources = {
        node.id for node in graph.nodes if getattr(node, "kind", None) == "route"
    }
    return [
        (edge.source, edge.target)
        for edge in graph.edges
        if edge.source not in control_sources
    ]


def _bounded_relaxation(
    node_ids: Sequence[str],
    pairs: Sequence[tuple[str, str]],
    *,
    reverse: bool,
) -> dict[str, int]:
    """Longest-path fixed point bounded by ``len(nodes) + 1`` passes.

    Workflow validation rejects pure data-edge cycles, and route control edges
    are excluded above, so this always converges; the bound exists so a route
    cycle in the declared graph can never make the proxy diverge (the data
    subgraph simply stops at the route node).
    """
    distance = {node_id: 0 for node_id in node_ids}
    for _ in range(len(node_ids) + 1):
        changed = False
        for source, target in pairs:
            if reverse:
                candidate = distance.get(target, 0) + 1
                current = distance.get(source, 0)
                if candidate > current:
                    distance[source] = candidate
                    changed = True
            else:
                candidate = distance.get(source, 0) + 1
                current = distance.get(target, 0)
                if candidate > current:
                    distance[target] = candidate
                    changed = True
        if not changed:
            break
    return distance


def upstream_depths(graph: _Graph) -> dict[str, int]:
    """Longest data-edge hops from a no-data-incoming root to each node."""
    node_ids = [node.id for node in graph.nodes]
    return _bounded_relaxation(node_ids, _data_edges(graph), reverse=False)


def downstream_hops(graph: _Graph) -> dict[str, int]:
    """Longest data-edge hops from each node to a data sink."""
    node_ids = [node.id for node in graph.nodes]
    return _bounded_relaxation(node_ids, _data_edges(graph), reverse=True)


def structural_metrics(graph: _Graph) -> dict[str, StructuralMetrics]:
    """Compute ``upstream_depth`` / ``downstream_hops`` / ``slack_proxy``."""
    node_ids = [node.id for node in graph.nodes]
    upstream = upstream_depths(graph)
    downstream = downstream_hops(graph)
    through = {
        node_id: upstream.get(node_id, 0) + downstream.get(node_id, 0)
        for node_id in node_ids
    }
    critical_len = max(through.values(), default=0)
    return {
        node_id: StructuralMetrics(
            upstream_depth=upstream.get(node_id, 0),
            downstream_hops=downstream.get(node_id, 0),
            slack_proxy=critical_len - through[node_id],
        )
        for node_id in node_ids
    }


def derive_priority(
    metrics: StructuralMetrics,
    *,
    base_priority: int = DEFAULT_BASE_PRIORITY,
    critical_bonus: int = DEFAULT_CRITICAL_BONUS,
    depth_cap: int = DEFAULT_DEPTH_CAP,
) -> int:
    """``clamp(base + critical_bonus(if on critical path) + min(depth, cap))``."""
    score = min(metrics.upstream_depth, max(0, depth_cap))
    if metrics.slack_proxy == 0:
        score += critical_bonus
    return max(0, min(MAX_DERIVED_PRIORITY, base_priority + score))


def serving_plan(
    graph: _Graph,
    *,
    base_priority: int = DEFAULT_BASE_PRIORITY,
    critical_bonus: int = DEFAULT_CRITICAL_BONUS,
    depth_cap: int = DEFAULT_DEPTH_CAP,
) -> dict[str, NodeServingPlan]:
    """Derive per-node priorities for a workflow execution graph."""
    return {
        node_id: NodeServingPlan(
            priority=derive_priority(
                metrics,
                base_priority=base_priority,
                critical_bonus=critical_bonus,
                depth_cap=depth_cap,
            ),
            upstream_depth=metrics.upstream_depth,
            downstream_hops=metrics.downstream_hops,
            slack_proxy=metrics.slack_proxy,
        )
        for node_id, metrics in structural_metrics(graph).items()
    }


def remaining_deadline_ms(
    deadline_at: float | None, now: float | None = None
) -> int | None:
    """Relative TTL in ms for an absolute monotonic deadline.

    ``None`` deadline → ``None`` (header omitted). A depleted deadline sends
    ``1`` (approximate expiry) because canonical ``0`` means "no deadline".
    """
    if deadline_at is None:
        return None
    current = time.monotonic() if now is None else now
    remaining_s = deadline_at - current
    if remaining_s <= 0:
        return 1
    return max(1, math.ceil(remaining_s * 1000.0))


@dataclass(frozen=True)
class WorkflowServingOverrides:
    """Run-scoped, A-compatible ``MetadataOverrides`` view written by C.

    Fields intentionally match ``agent.request_trace.MetadataOverrides``
    (``prefix_epoch`` / ``priority`` / ``deadline_ms``) so A's
    ``_begin_serving_request`` can snapshot it without any C-specific branch.
    ``deadline_ms`` is a property rather than a stored int: A reads it once per
    LLM request, which is exactly when the relative TTL must be recomputed.
    """

    priority: int
    deadline_at: float | None = None
    prefix_epoch: int | None = None
    clock: Callable[[], float] = field(
        default=time.monotonic, repr=False, compare=False
    )

    @property
    def deadline_ms(self) -> int | None:
        return remaining_deadline_ms(self.deadline_at, self.clock())


def overrides_for_node(
    node_priority: int,
    *,
    deadline_at: float | None,
    existing_overrides: Any | None = None,
    clock: Callable[[], float] | None = None,
) -> WorkflowServingOverrides:
    """Build the C override value, preserving B's prefix epoch when present.

    C and B share A's run-scoped ``MetadataOverrides`` ContextVar. C owns
    priority/deadline; when a B-owned value is already installed, C keeps its
    ``prefix_epoch`` instead of resetting it. The returned value is installed
    and reset by the scheduler around the run enqueue, never on a shared LLM
    object.
    """
    kwargs: dict[str, Any] = {
        "priority": node_priority,
        "deadline_at": deadline_at,
        "prefix_epoch": getattr(existing_overrides, "prefix_epoch", None),
    }
    if clock is not None:
        kwargs["clock"] = clock
    return WorkflowServingOverrides(**kwargs)
