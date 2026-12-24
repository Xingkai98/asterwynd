"""Per-run bound LLM wrapper: call counting and worst-case budget reservation."""
from __future__ import annotations

import inspect
import logging
from typing import Any, Callable

from agent.cost_tracker import compute_cost_cached
from agent.llm_budget import estimate_messages_tokens
from agent.subagent.budget import BudgetExceededError

logger = logging.getLogger("asterwynd.subagent.bound_llm")

# Provisional high per-call output cap for real DeepSeek end-to-end runs.
DEFAULT_CALL_OUTPUT_TOKENS = 32768


class BoundLLMWrapper:
    """Wrap one provider client for a restricted deliberation run.

    - counts every real provider invocation and enforces ``max_calls``;
    - reserves worst-case (non-cached input estimate + max output tokens)
      tokens/cost from the workflow budget before each call and releases the
      reservation on success, error or cancellation;
    - records the provider client version for the manifest.
    """

    def __init__(
        self,
        inner: Any,
        *,
        model_name: str,
        max_calls: int,
        per_call_output_tokens: int | None = None,
        reserve_call: Callable[..., str | None] | None = None,
        release_call: Callable[[str | None], None] | None = None,
    ) -> None:
        self._inner = inner
        self.model = model_name or str(getattr(inner, "model", "unknown"))
        self.max_calls = int(max_calls)
        self.per_call_output_tokens = per_call_output_tokens
        self._reserve_call = reserve_call
        self._release_call = release_call
        self.calls = 0
        self.reserved_calls = 0
        self.released_calls = 0
        self.call_log: list[dict[str, Any]] = []
        # Restricted runs are non-streaming so call counting and reservations
        # cover every provider invocation deterministically.  Never mutate the
        # potentially shared inner client: stream stays a wrapper property and
        # per-call output cap is passed explicitly when supported.
        self.stream = False
        self._usage_missing = False

    @property
    def context_window(self) -> int:
        return int(getattr(self._inner, "context_window", 100_000) or 100_000)

    @property
    def client_version(self) -> str:
        for attr in ("api_version", "__version__", "version"):
            value = getattr(self._inner, attr, None)
            if value:
                return str(value)
        return type(self._inner).__name__

    def _output_cap(self) -> int:
        if self.per_call_output_tokens:
            return int(self.per_call_output_tokens)
        value = getattr(self._inner, "max_tokens", None)
        if isinstance(value, int) and value > 0:
            return min(value, DEFAULT_CALL_OUTPUT_TOKENS)
        return DEFAULT_CALL_OUTPUT_TOKENS

    def _estimate_prompt_tokens(self, messages: Any, tools: Any) -> int:
        return estimate_messages_tokens(messages, tools)

    def _accepts_model_kwarg(self) -> bool:
        try:
            signature = inspect.signature(self._inner.chat)
        except (TypeError, ValueError):
            return False
        return "model" in signature.parameters

    def _accepts_max_tokens_kwarg(self) -> bool:
        try:
            signature = inspect.signature(self._inner.chat)
        except (TypeError, ValueError):
            return False
        params = signature.parameters
        if "max_tokens" in params:
            return True
        return any(
            item.kind == inspect.Parameter.VAR_KEYWORD for item in params.values()
        )

    async def chat(self, messages: Any, tools: Any = None, **kwargs: Any):
        if self._usage_missing:
            raise RuntimeError(
                "usage_missing_blocks_followup_call: previous provider response "
                "omitted usage; strict accounting stops further calls"
            )
        if self.calls >= self.max_calls:
            raise BudgetExceededError(
                "calls", used=self.calls + 1, limit=self.max_calls
            )
        prompt_tokens = self._estimate_prompt_tokens(messages, tools)
        output_cap = self._output_cap()
        estimated_cost = compute_cost_cached(
            self.model, prompt_tokens, 0, 0, output_cap
        ).cost
        reservation_id = None
        if self._reserve_call is not None:
            reservation_id = self._reserve_call(
                tokens=prompt_tokens + output_cap,
                cost_usd=estimated_cost,
            )
            self.reserved_calls += 1
        self.calls += 1
        call_meta = {
            "call": self.calls,
            "model": self.model,
            "estimated_prompt_tokens": prompt_tokens,
            "max_output_tokens": output_cap,
            "reserved_tokens": prompt_tokens + output_cap,
            "reserved_cost_usd": round(estimated_cost, 9),
        }
        self.call_log.append(call_meta)
        try:
            call_kwargs: dict[str, Any] = {"messages": messages, "tools": tools}
            for key, value in kwargs.items():
                call_kwargs[key] = value
            if "max_tokens" not in call_kwargs and self._accepts_max_tokens_kwarg():
                call_kwargs["max_tokens"] = output_cap
            response = await self._inner.chat(**call_kwargs)
            usage = getattr(response, "usage", None)
            call_meta["usage_present"] = usage is not None
            if usage is not None:
                call_meta["input_tokens"] = int(getattr(usage, "input_tokens", 0) or 0)
                call_meta["output_tokens"] = int(getattr(usage, "output_tokens", 0) or 0)
            else:
                call_meta["usage_missing"] = True
                self._usage_missing = True
            return response
        finally:
            if self._release_call is not None and reservation_id is not None:
                self._release_call(reservation_id)
                self.released_calls += 1

    async def stream_chat(self, messages: Any, tools: Any = None, **kwargs: Any):
        # Restricted loops force non-streaming; delegate defensively if a caller
        # invokes stream_chat directly with the same call accounting.
        self.stream = False
        response = await self.chat(messages=messages, tools=tools, **kwargs)
        if hasattr(response, "content"):
            async def _one():
                yield response
            return _one()
        return response

    async def aclose(self) -> None:
        closer = getattr(self._inner, "aclose", None)
        if callable(closer):
            await closer()


__all__ = ["BoundLLMWrapper", "DEFAULT_CALL_OUTPUT_TOKENS"]
