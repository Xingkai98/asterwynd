from __future__ import annotations

from pathlib import Path

import pytest

from agent.config import RsiConfig
from agent.context.protocol import BuildContext
from agent.message import Message, TextBlock
from agent.rsi.context import PlaybookSource, load_active_playbook
from agent.rsi.model import Playbook, PlaybookEntry, default_root_playbook
from agent.rsi.store import EvolutionStore
from agent.run_config import AgentMode
from tests.support.llm_harness import ScriptedLLM


def governed_playbook() -> Playbook:
    root = default_root_playbook()
    return Playbook(
        entries=(
            *root.entries,
            PlaybookEntry(
                id="b-verify",
                section="verification",
                text="Run the validation command after editing.",
                evidence_ids=("exp-1",),
            ),
        )
    )


def make_ctx() -> BuildContext:
    return BuildContext(
        cwd="/tmp/project",
        mode=AgentMode.BUILD,
        context_window=100_000,
        total_budget=20_000,
    )


@pytest.mark.asyncio
async def test_playbook_source_properties_and_render():
    source = PlaybookSource(governed_playbook(), max_total_chars=1000)
    assert source.name == "Playbook"
    assert source.priority == 2
    assert source.cacheable is True
    assert source.static is True
    assert source.critical is False
    rendered = await source.render(make_ctx())
    assert rendered.startswith("## Active Playbook (evolved guidance)")
    assert "Task instructions and workspace safety take precedence." in rendered
    assert "### safety" in rendered
    assert "### verification" in rendered
    assert "Run the validation command after editing." in rendered
    assert "exp-1" not in rendered
    assert PlaybookSource(Playbook(entries=()), max_total_chars=100).render is not None
    empty = PlaybookSource(Playbook(entries=()), max_total_chars=100)
    assert await empty.render(make_ctx()) == ""


def test_playbook_source_rejects_too_small_render_budget():
    playbook = governed_playbook()
    with pytest.raises(ValueError, match="max_total_chars"):
        PlaybookSource(playbook, max_total_chars=playbook.min_render_chars() - 1)
    with pytest.raises(ValueError, match="positive integer"):
        PlaybookSource(playbook, max_total_chars=True)


def test_agent_loop_registers_playbook_after_memory_before_dynamic_sources():
    from agent.loop import AgentLoop
    from agent.tools.registry import ToolRegistry

    loop = AgentLoop(
        llm=ScriptedLLM(),
        tool_registry=ToolRegistry(),
        playbook=governed_playbook(),
        playbook_max_chars=1000,
    )
    sources = loop.context_builder._sources
    names = [source.name for source in sources]
    assert "Playbook" in names
    assert names.index("MemoryIndex") < names.index("Playbook")
    assert names.index("Playbook") < names.index("WorkflowAssetIndex")
    assert names.index("WorkflowAssetIndex") < names.index("Todo")
    playbook_source = sources[names.index("Playbook")]
    assert isinstance(playbook_source, PlaybookSource)
    assert playbook_source.max_total_chars == 1000
    # Cacheable sources stay a contiguous prefix (WorkflowAssetIndex/Todo are
    # non-cacheable and must not be covered by the cache breakpoint).
    cache_flags = [bool(getattr(source, "cacheable", False)) for source in sources]
    first_non_cacheable = cache_flags.index(False)
    assert all(not flag for flag in cache_flags[first_non_cacheable:])


def test_agent_loop_without_playbook_keeps_existing_sources():
    from agent.loop import AgentLoop
    from agent.tools.registry import ToolRegistry

    baseline = AgentLoop(llm=ScriptedLLM(), tool_registry=ToolRegistry())
    baseline_names = [source.name for source in baseline.context_builder._sources]
    assert "Playbook" not in baseline_names

    custom_builder = AgentLoop(
        llm=ScriptedLLM(),
        tool_registry=ToolRegistry(),
        playbook=governed_playbook(),
        context_builder=baseline.context_builder,
    )
    assert custom_builder.context_builder is baseline.context_builder
    assert not any(
        isinstance(getattr(source, "playbook", None), Playbook)
        for source in custom_builder.context_builder._sources
    )


@pytest.mark.asyncio
async def test_agent_loop_messages_include_playbook_but_not_conversation_messages():
    from agent.loop import AgentLoop
    from agent.tools.registry import ToolRegistry

    loop = AgentLoop(
        llm=ScriptedLLM(),
        tool_registry=ToolRegistry(),
        playbook=governed_playbook(),
        playbook_max_chars=1000,
    )
    messages = [Message(role="user", content="hello")]
    with_context = await loop._messages_with_run_context(messages)
    assert with_context[0].role == "system"
    blocks = with_context[0].content
    assert isinstance(blocks, list)
    texts = [block.text for block in blocks if isinstance(block, TextBlock)]
    joined = "\n".join(texts)
    assert "## Active Playbook (evolved guidance)" in joined
    assert "Run the validation command after editing." in joined
    playbook_idx = next(
        i for i, text in enumerate(texts) if text.startswith("## Active Playbook")
    )
    assert blocks[playbook_idx].cache is True
    # No cacheable block after a non-cacheable block.
    cache_flags = [block.cache for block in blocks if isinstance(block, TextBlock)]
    if False in cache_flags:
        assert not any(cache_flags[cache_flags.index(False) :])
    user_messages = [m for m in with_context if m.role == "user"]
    assert len(user_messages) == 1 and user_messages[0].content == "hello"


def test_load_active_playbook_missing_corrupt_and_valid(tmp_path):
    disabled = RsiConfig(enabled=False)
    assert load_active_playbook(tmp_path, config=disabled) is None

    store_dir = tmp_path / "rsi"
    cfg = RsiConfig(enabled=True, store_dir=store_dir)
    assert load_active_playbook(tmp_path, config=cfg) is None

    store = EvolutionStore(store_dir)
    store.ensure_root()
    # Root playbook returns.
    loaded = load_active_playbook(tmp_path, config=cfg)
    assert loaded is not None
    assert loaded.content_hash() == default_root_playbook().content_hash()

    # Corrupt state -> None (warning, no crash).
    store.state_path.write_text("{bad", encoding="utf-8")
    assert load_active_playbook(tmp_path, config=cfg) is None

    # Version mismatch -> None.
    store.state_path.write_text(
        '{"schema_version": 99, "active_candidate_id": "pb-x"}', encoding="utf-8"
    )
    assert load_active_playbook(tmp_path, config=cfg) is None


def test_load_active_playbook_uses_config_store_dir_and_workspace_scope(tmp_path):
    store = EvolutionStore.for_workspace(tmp_path)
    store.ensure_root()
    loaded = load_active_playbook(tmp_path)
    assert loaded is not None


def test_default_context_source_order_and_flags_unchanged_without_playbook():
    from agent.loop import AgentLoop
    from agent.tools.registry import ToolRegistry

    loop = AgentLoop(llm=ScriptedLLM(), tool_registry=ToolRegistry())
    sources = loop.context_builder._sources
    assert [source.name for source in sources] == [
        "SystemPrompt",
        "AsterMd",
        "MemoryIndex",
        "WorkflowAssetIndex",
        "Todo",
        "SkillIndex",
        "SkillActive",
        "PlanMode",
        "PlanningState",
    ]
    flags = [bool(getattr(source, "cacheable", False)) for source in sources]
    assert flags == [True, True, True, False, False, False, False, False, False]


def test_load_active_playbook_dangling_active_returns_none_with_warning(tmp_path, caplog):
    import logging

    store_dir = tmp_path / "rsi"
    store = EvolutionStore(store_dir)
    store.ensure_root()
    state = __import__("json").loads(store.state_path.read_text(encoding="utf-8"))
    state["active_candidate_id"] = "pb-deadbeefdeadbeef"
    store.state_path.write_text(__import__("json").dumps(state), encoding="utf-8")
    cfg = RsiConfig(enabled=True, store_dir=store_dir)
    with caplog.at_level(logging.WARNING, logger="asterwynd.rsi.context"):
        assert load_active_playbook(tmp_path, config=cfg) is None
    assert any("corrupt or has dangling state" in record.message for record in caplog.records)
