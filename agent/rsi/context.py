"""Context injection for the active evolved playbook."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent.context.protocol import BuildContext
from agent.rsi.model import DEFAULT_MAX_TOTAL_CHARS, Playbook

if TYPE_CHECKING:
    from agent.config import RsiConfig

logger = logging.getLogger("asterwynd.rsi.context")


class PlaybookSource:
    """P2 cacheable/static source that injects the active playbook guidance.

    Registration order in ``AgentLoop._make_default_context_builder`` is kept
    after MemoryIndex and before WorkflowAssetIndex/Todo so the cacheable
    prefix stays contiguous for ``_compute_cache_plan``.
    """

    name = "Playbook"
    priority = 2
    budget = 1800  # advisory metadata; max_total_chars is the real hard bound
    critical = False
    cacheable = True
    static = True

    def __init__(
        self,
        playbook: Playbook,
        *,
        max_total_chars: int | None = None,
    ) -> None:
        if max_total_chars is None:
            max_total_chars = DEFAULT_MAX_TOTAL_CHARS
        if (
            isinstance(max_total_chars, bool)
            or not isinstance(max_total_chars, int)
            or max_total_chars < 1
        ):
            raise ValueError("max_total_chars must be a positive integer")
        minimum = playbook.min_render_chars()
        if max_total_chars < minimum:
            raise ValueError(
                f"max_total_chars={max_total_chars} cannot hold playbook header and "
                f"pinned safety entries (needs at least {minimum})"
            )
        self.playbook = playbook
        self.max_total_chars = max_total_chars

    async def render(self, context: BuildContext) -> str:
        del context
        if not self.playbook.entries:
            return ""
        return self.playbook.render(self.max_total_chars)


def load_active_playbook(
    workspace_root: str | Path,
    *,
    config: "RsiConfig | None" = None,
    store_dir: str | Path | None = None,
) -> Playbook | None:
    """Best-effort runtime loader for the active playbook.

    Missing stores return ``None`` quietly (debug log). Corrupt/version/dangling
    stores log a distinct warning and return ``None`` so agent startup is not
    blocked; CLI/store operations remain fail-closed.
    """
    from agent.rsi.errors import StoreError, StoreVersionError
    from agent.rsi.store import EvolutionStore

    resolved_store_dir = store_dir
    if resolved_store_dir is None and config is not None:
        resolved_store_dir = getattr(config, "store_dir", None)
    store = EvolutionStore.for_workspace(workspace_root, store_dir=resolved_store_dir)
    if not store.exists():
        logger.debug("RSI store does not exist yet at %s", store.root)
        return None
    try:
        candidate = store.active_candidate()
    except StoreVersionError as exc:
        logger.warning(
            "RSI store at %s has incompatible version (%s); skipping playbook injection",
            store.root,
            exc,
        )
        return None
    except StoreError as exc:
        logger.warning(
            "RSI store at %s is corrupt or has dangling state (%s: %s); "
            "skipping playbook injection",
            store.root,
            exc.code,
            exc.message,
        )
        return None
    except Exception as exc:  # noqa: BLE001 - never block agent startup
        logger.warning(
            "Failed to load active RSI playbook from %s: %s", store.root, exc
        )
        return None
    if config is not None:
        max_total = getattr(config, "max_total_chars", None)
        if max_total is not None and candidate.playbook.min_render_chars() > max_total:
            logger.warning(
                "Active RSI playbook requires %d chars but rsi.max_total_chars=%d; "
                "skipping playbook injection",
                candidate.playbook.min_render_chars(),
                max_total,
            )
            return None
    return candidate.playbook
