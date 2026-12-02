"""Workflow serving metadata 的 ContextVar 传播、A 门控真值表与 TTL 语义。

覆盖 tasks 5.4–5.7：

- ``_launch_run`` 把 workflow 派生的 priority/deadline 写入 A 的 run-scoped
  ``MetadataOverrides`` ContextVar，并在 finally reset；
- 并发兄弟节点各持自己的值（不串味），无 workflow / 默认关闭时不填充；
- A 的 ``serving.emit_metadata_headers`` 是唯一传输门控（四种组合真值表）；
- deadline TTL 在每次请求读取时按 monotonic 剩余时间重算，耗尽后发 1 ms。
"""
from __future__ import annotations

import asyncio
import time

import pytest

from agent.config import (
    AsterwyndConfig,
    SubagentsConfig,
    WorkflowLimitsConfig,
    WorkflowServingConfig,
)
from agent.llm import LLMResponse
from agent.loop import AgentLoop
from agent.message import Message
from agent.openai_llm import OpenAILLM
from agent.request_trace import (
    current_metadata_overrides,
    current_request_metadata,
    reset_metadata_overrides,
    reset_request_metadata,
    set_metadata_overrides,
    set_request_metadata,
)
from agent.run_config import AgentMode
from agent.subagent.aggregation import AUTO_NODE_PREFIX
from agent.subagent.context import current_node_id, current_workflow_id
from agent.subagent.manager import SubAgentManager
from agent.subagent.scheduler import WorkflowScheduler
from agent.subagent.serving import WorkflowServingOverrides
from agent.subagent.workflow import parse_workflow_spec
from agent.tools.registry import ToolRegistry
from agent.workspace_policy import WorkspacePolicy


# ── helpers ──────────────────────────────────────────────────────────


class _CapturingLLM:
    """记录每次 chat 时当前 context 里的 serving 身份/值。"""

    provider_name = "fake"

    def __init__(self):
        self.seen: list[dict] = []

    async def chat(self, messages, tools=None, model="gpt-4"):
        # 让并发兄弟 run 真正交错：若 serving 值存在共享对象上，先 sleep 的
        # 调用会读到后一个 run 覆盖后的值。
        await asyncio.sleep(0.01)
        overrides = current_metadata_overrides()
        self.seen.append(
            {
                "workflow_id": current_workflow_id(),
                "node_id": current_node_id(),
                "priority": getattr(overrides, "priority", None),
                "deadline_at": getattr(overrides, "deadline_at", None),
                "deadline_ms": getattr(overrides, "deadline_ms", None),
            }
        )
        return LLMResponse(content="ok", stop_reason="end_turn")


class _LoopCapturingLLM:
    provider_name = "fake"
    emit_metadata_headers = True

    def __init__(self):
        self.deadline_ms: list[int | None] = []

    async def chat(self, messages, tools=None, model="gpt-4"):
        metadata = current_request_metadata()
        self.deadline_ms.append(metadata.deadline_ms if metadata is not None else None)
        return LLMResponse(content="ok", stop_reason="end_turn")


def _serving_config(**overrides) -> AsterwyndConfig:
    serving = WorkflowServingConfig(**overrides)
    return AsterwyndConfig(
        subagents=SubagentsConfig(
            workflow=WorkflowLimitsConfig(serving=serving)
        )
    )


def _manager(tmp_path, llm, config: AsterwyndConfig) -> SubAgentManager:
    return SubAgentManager(
        llm=llm,
        config=config,
        parent_mode=AgentMode.BUILD,
        workspace_policy=WorkspacePolicy(workspace_root=tmp_path),
    )


def _unequal_spec() -> dict:
    return {
        "goal": "g",
        "nodes": [
            {"id": "planner", "kind": "subagent", "task": "plan"},
            {"id": "a", "kind": "subagent", "task": "a"},
            {"id": "a1", "kind": "subagent", "task": "a1"},
            {"id": "b", "kind": "subagent", "task": "b"},
            {
                "id": "collect",
                "kind": "aggregate",
                "join": "all_required",
                "strategy": "collect",
            },
        ],
        "edges": [
            {"from": "planner", "to": "a"},
            {"from": "a", "to": "a1"},
            {"from": "planner", "to": "b"},
            {"from": "a1", "to": "collect", "reducer": "concat"},
            {"from": "b", "to": "collect", "reducer": "concat"},
        ],
    }


def _diamond_spec() -> dict:
    return {
        "goal": "g",
        "nodes": [
            {"id": "planner", "kind": "subagent", "task": "plan"},
            {"id": "a", "kind": "subagent", "task": "a"},
            {"id": "b", "kind": "subagent", "task": "b"},
            {
                "id": "collect",
                "kind": "aggregate",
                "join": "all_required",
                "strategy": "collect",
            },
        ],
        "edges": [
            {"from": "planner", "to": "a"},
            {"from": "planner", "to": "b"},
            {"from": "a", "to": "collect", "reducer": "concat"},
            {"from": "b", "to": "collect", "reducer": "concat"},
        ],
    }


async def _run(manager: SubAgentManager, spec: dict) -> dict:
    return await WorkflowScheduler(manager).run(parse_workflow_spec(spec))


# ── ContextVar 传播 / 默认关闭 / 并发隔离 ────────────────────────────


@pytest.mark.asyncio
async def test_default_off_does_not_install_serving_overrides(tmp_path):
    llm = _CapturingLLM()
    manager = _manager(tmp_path, llm, AsterwyndConfig())
    result = await _run(manager, _diamond_spec())

    assert result["status"] == "completed"
    assert llm.seen, "workflow nodes should have run"
    assert all(record["priority"] is None for record in llm.seen)
    assert all(record["deadline_at"] is None for record in llm.seen)
    assert current_metadata_overrides() is None


@pytest.mark.asyncio
async def test_enabled_propagates_derived_priority_and_deadline(tmp_path):
    llm = _CapturingLLM()
    manager = _manager(
        tmp_path,
        llm,
        _serving_config(enabled=True, workflow_deadline_s=10.0),
    )
    started_before = time.monotonic()
    result = await _run(manager, _unequal_spec())
    finished_after = time.monotonic()

    assert result["status"] == "completed"
    by_node = {record["node_id"]: record for record in llm.seen}
    assert set(by_node) == {"planner", "a", "a1", "b"}
    assert {node: record["priority"] for node, record in by_node.items()} == {
        "planner": 3,
        "a": 4,
        "a1": 5,
        "b": 1,
    }
    for record in by_node.values():
        assert record["workflow_id"] is not None
        assert record["workflow_id"] == by_node["planner"]["workflow_id"]
        assert record["deadline_at"] is not None
        assert started_before + 10.0 <= record["deadline_at"] <= finished_after + 10.0
        # 读取时按 monotonic 剩余时间换算：约 10s，且永不为 0。
        assert record["deadline_ms"] is not None
        assert 9_000 <= record["deadline_ms"] <= 10_000
    # scheduler 的 finally 必须恢复外层上下文。
    assert current_metadata_overrides() is None


@pytest.mark.asyncio
async def test_enabled_without_deadline_still_propagates_priority(tmp_path):
    llm = _CapturingLLM()
    manager = _manager(
        tmp_path,
        llm,
        _serving_config(enabled=True, workflow_deadline_s=None),
    )
    result = await _run(manager, _diamond_spec())

    assert result["status"] == "completed"
    assert {record["priority"] for record in llm.seen} == {3, 4}
    assert all(record["deadline_at"] is None for record in llm.seen)
    assert all(record["deadline_ms"] is None for record in llm.seen)


@pytest.mark.asyncio
async def test_concurrent_siblings_do_not_cross_talk(tmp_path):
    """并发节点必须携带**不同**派生值（F7：钻石图同值无法暴露串味）。"""
    llm = _CapturingLLM()
    manager = _manager(
        tmp_path,
        llm,
        _serving_config(enabled=True, workflow_deadline_s=30.0),
    )
    result = await _run(manager, _unequal_spec())

    assert result["status"] == "completed"
    by_node = {record["node_id"]: record for record in llm.seen}
    # a（关键路径，depth 1）与 b（off critical path，slack 1）并发且值不同。
    assert by_node["planner"]["priority"] == 3
    assert by_node["a"]["priority"] == 4
    assert by_node["b"]["priority"] == 1
    assert by_node["a1"]["priority"] == 5
    assert by_node["planner"]["workflow_id"] == by_node["a"]["workflow_id"]
    assert by_node["a"]["deadline_at"] == by_node["b"]["deadline_at"]


@pytest.mark.asyncio
async def test_foreach_expansion_invalidates_serving_priority_cache(tmp_path):
    """F2：foreach 展开后 plan 变化，缓存必须失效（声明节点与 auto 节点都重算）。"""
    llm = _CapturingLLM()
    manager = _manager(tmp_path, llm, _serving_config(enabled=True))
    items = [f"item-{index}" for index in range(20)]
    spec = {
        "goal": "g",
        "nodes": [
            {"id": "planner", "kind": "subagent", "task": "plan"},
            {
                "id": "fan",
                "kind": "foreach",
                "task": "work {item}",
                "items": items,
            },
            {
                "id": "collect",
                "kind": "aggregate",
                "join": "all_required",
                "strategy": "llm",
            },
        ],
        "edges": [
            {"from": "planner", "to": "fan"},
            {"from": "fan", "to": "collect", "reducer": "concat"},
        ],
    }
    result = await _run(manager, spec)

    assert result["status"] == "completed"
    priorities = {
        record["node_id"]: record["priority"] for record in llm.seen
    }
    auto_nodes = sorted(
        node_id for node_id in priorities if node_id.startswith(AUTO_NODE_PREFIX)
    )
    # 展开前 collect=5；展开后 collect=6，两个 auto aggregate =5。缓存失效后
    # auto 节点不得回退到 base_priority=0，collect 不得保留旧值 5。
    assert len(auto_nodes) == 2
    assert {priorities[node_id] for node_id in auto_nodes} == {5}
    assert priorities["collect"] == 6
    assert priorities["planner"] == 3
    assert priorities["fan"] == 4


# ── TTL 逐请求重算（A 每次请求快照 overrides）───────────────────────


@pytest.mark.asyncio
async def test_deadline_ttl_is_recomputed_per_llm_request():
    clock = {"now": 100.0}
    llm = _LoopCapturingLLM()
    loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
    token = set_metadata_overrides(
        WorkflowServingOverrides(
            priority=6,
            deadline_at=101.5,
            clock=lambda: clock["now"],
        )
    )
    try:
        await loop._call_llm([Message(role="user", content="first")])
        clock["now"] = 101.0
        await loop._call_llm([Message(role="user", content="second")])
        clock["now"] = 101.5  # 已耗尽
        await loop._call_llm([Message(role="user", content="third")])
    finally:
        reset_metadata_overrides(token)

    assert llm.deadline_ms == [1500, 500, 1]


# ── A 门控真值表（唯一传输门控）────────────────────────────────────


def _loop(llm: OpenAILLM) -> AgentLoop:
    return AgentLoop(llm=llm, tool_registry=ToolRegistry())


def _begin(loop: AgentLoop):
    return loop._begin_serving_request(
        [Message(role="user", content="hi")], None, False
    )


def test_gate_both_off_no_metadata_no_headers():
    llm = OpenAILLM(api_key="k", base_url="http://fake", emit_metadata_headers=False)
    loop = _loop(llm)
    metadata, trace = _begin(loop)
    assert metadata is None and trace is None
    assert llm._request_headers() is None


def test_gate_a_off_c_on_derives_but_does_not_transport():
    clock = {"now": 10.0}
    llm = OpenAILLM(api_key="k", base_url="http://fake", emit_metadata_headers=False)
    loop = _loop(llm)
    token = set_metadata_overrides(
        WorkflowServingOverrides(
            priority=5,
            deadline_at=12.0,
            clock=lambda: clock["now"],
        )
    )
    try:
        metadata, trace = _begin(loop)
        assert metadata is None and trace is None
        # C 的派生值仍在 run-scoped ContextVar 里，但 A 的传输门控关闭。
        assert current_metadata_overrides() is not None
        assert llm._request_headers() is None
    finally:
        reset_metadata_overrides(token)


def test_gate_a_on_c_off_emits_only_a_base_metadata():
    llm = OpenAILLM(api_key="k", base_url="http://fake", emit_metadata_headers=True)
    loop = _loop(llm)
    metadata, trace = _begin(loop)
    assert metadata is not None and trace is None
    assert metadata.priority is None
    assert metadata.deadline_ms is None

    token = set_request_metadata(metadata)
    try:
        headers = llm._request_headers()
    finally:
        reset_request_metadata(token)
    assert headers is not None
    assert "x-asterwynd-priority" not in headers
    assert "x-asterwynd-deadline-ms" not in headers


def test_gate_both_on_emits_canonical_headers_from_c_values():
    clock = {"now": 10.0}
    llm = OpenAILLM(api_key="k", base_url="http://fake", emit_metadata_headers=True)
    loop = _loop(llm)
    token = set_metadata_overrides(
        WorkflowServingOverrides(
            priority=7,
            deadline_at=11.5,
            clock=lambda: clock["now"],
        )
    )
    try:
        metadata, trace = _begin(loop)
        assert metadata is not None
        assert metadata.priority == 7
        assert metadata.deadline_ms == 1500

        request_token = set_request_metadata(metadata)
        try:
            headers = llm._request_headers()
        finally:
            reset_request_metadata(request_token)
        assert headers is not None
        assert headers["x-asterwynd-priority"] == "7"
        assert headers["x-asterwynd-deadline-ms"] == "1500"
        # C 不新增第二条 header 路径。
        assert not any(name.startswith("x-nanoserve-") for name in headers)
    finally:
        reset_metadata_overrides(token)


@pytest.mark.asyncio
async def test_no_workflow_root_loop_does_not_fill_workflow_fields():
    llm = _LoopCapturingLLM()
    loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
    await loop._call_llm([Message(role="user", content="root")])
    assert llm.deadline_ms == [None]
