"""Budget-aware wrapper for LLM calls made outside ``AgentLoop._run``.

Context compaction summarizers, memory review/dedup judges, workflow
aggregators and the message-bus summarizer all call ``llm.chat`` directly.
Without this wrapper they bypassed both the global daily USD budget (no
preflight/reserve) and the cost ledger (usage silently dropped).  The helper
applies the same reserve -> call -> record -> release sequence used by
``AgentLoop`` so every model call participates in the shared daily cap and
lands in the ledger.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agent.cost_tracker import estimate_call_reserve_usd

if TYPE_CHECKING:
    from agent.cost_tracker import CostLedger

_UNSET = object()


def estimate_messages_tokens(messages: list[Any] | None, tools: Any = None) -> int:
    """Cheap prompt-token estimate (chars/4) used for pre-call reservation."""
    total = 0
    for message in messages or []:
        content = getattr(message, "content", message)
        total += len(str(content)) // 4
    if tools:
        total += len(str(tools)) // 4
    return max(total, 1)


async def call_chat_with_budget(
    llm: Any,
    *,
    messages: list[Any],
    tools: Any = None,
    model: Any = _UNSET,
    cost_ledger: "CostLedger | None" = None,
    session_id: str = "unattributed",
    phase: str = "llm",
    tool_name: str | None = None,
    label: str | None = None,
):
    """Call ``llm.chat`` with daily-budget preflight/reserve and ledger recording.

    - ``daily_usd_limit > 0``: estimates prompt cost + ``reserve_usd_per_call``
      and reserves it before the provider call; ``DailyBudgetExceeded`` is
      raised before any provider invocation when the remaining budget is
      insufficient.  The reservation is always released in ``finally``.
    - Any configured ledger (even with limit 0) records ``response.usage`` so
      loop-external calls are attributable in ``cost_tracker`` / ``unattributed``.
    """
    ledger = cost_ledger
    effective_model = (
        model
        if isinstance(model, str) and model
        else getattr(llm, "model", None)
    )
    effective_model = str(effective_model or "unknown")
    reservation = None
    if ledger is not None:
        daily_limit = float(getattr(ledger, "daily_usd_limit", 0.0) or 0.0)
        reserver = getattr(ledger, "reserve_daily_usd", None)
        if daily_limit > 0 and callable(reserver):
            prompt_tokens = estimate_messages_tokens(messages, tools)
            amount = estimate_call_reserve_usd(
                effective_model,
                prompt_tokens,
                reserve_usd_per_call=float(
                    getattr(ledger, "reserve_usd_per_call", 0.0) or 0.0
                ),
            )
            reservation = reserver(
                amount,
                label=label or f"{phase}:{tool_name or 'llm'}",
            )
    call_kwargs: dict[str, Any] = {"messages": messages, "tools": tools}
    if model is not _UNSET:
        call_kwargs["model"] = model
    try:
        response = await llm.chat(**call_kwargs)
        if ledger is not None:
            usage = getattr(response, "usage", None)
            if usage is not None:
                recorder = getattr(ledger, "record", None)
                if callable(recorder):
                    recorder(
                        model=effective_model,
                        input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                        output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                        session_id=session_id,
                        phase=phase,
                        tool_name=tool_name,
                        cache_read_tokens=int(
                            getattr(usage, "cache_read_input_tokens", 0) or 0
                        ),
                        cache_write_tokens=int(
                            getattr(usage, "cache_creation_input_tokens", 0) or 0
                        ),
                    )
        return response
    finally:
        if reservation is not None and ledger is not None:
            releaser = getattr(ledger, "release_daily_reservation", None)
            if callable(releaser):
                releaser(reservation)
