"""Deployment model allowlist resolution and side-effect-free LLM factory."""
from __future__ import annotations

import os
from typing import Any, Mapping

from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.scope import DeliberationScope

SUPPORTED_PROVIDERS = ("openai", "anthropic")


def resolve_model_entry(scope: DeliberationScope, model_key: str | None, *, lane: str = "participant"):
    if not model_key:
        if not scope.models:
            raise DeliberationError(
                "model_not_configured",
                f"{lane}: no deliberation.models allow-list is configured",
            )
        keys = sorted(scope.models)
        model_key = keys[0]
    entry = scope.models.get(model_key)
    if entry is None:
        raise DeliberationError(
            "model_not_allowed",
            f"{lane}: model_key {model_key!r} is not in the deployment allow-list",
            detail={"model_key": model_key, "allowed": sorted(scope.models)},
        )
    if entry.provider not in SUPPORTED_PROVIDERS:
        raise DeliberationError(
            "unknown_provider",
            f"provider {entry.provider!r} is not supported by the model factory",
        )
    return entry


def create_llm_for_model(entry, *, env: Mapping[str, str] | None = None, stream: bool = False):
    """Pure model factory shared by CLI/service (no typer echo / SystemExit)."""
    environment = os.environ if env is None else env
    provider = entry.provider
    if provider == "anthropic":
        from agent.anthropic_llm import AnthropicLLM

        api_key = environment.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise DeliberationError(
                "model_credentials_missing",
                "ANTHROPIC_API_KEY is not set",
            )
        llm = AnthropicLLM(
            api_key=api_key,
            base_url=environment.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
            model=entry.model,
            max_tokens=32768,
        )
        llm.stream = bool(stream)
        return llm
    if provider == "openai":
        from agent.openai_llm import OpenAILLM

        api_key = environment.get("OPENAI_API_KEY")
        if not api_key:
            raise DeliberationError("model_credentials_missing", "OPENAI_API_KEY is not set")
        llm = OpenAILLM(
            api_key=api_key,
            base_url=environment.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            model=entry.model,
        )
        llm.stream = bool(stream)
        return llm
    raise DeliberationError(
        "unknown_provider",
        f"provider {provider!r} is not supported by the model factory",
    )


class AllowlistModelResolver:
    """Resolve a model_key from the deployment allow-list on first use."""

    def __init__(self, scope: DeliberationScope, *, env: Mapping[str, str] | None = None) -> None:
        self.scope = scope
        self.env = env
        self._cache: dict[str, Any] = {}
        self.created: list[str] = []

    def __call__(self, model_key: str):
        entry = resolve_model_entry(self.scope, model_key)
        if entry.key in self._cache:
            return self._cache[entry.key]
        llm = create_llm_for_model(entry, env=self.env, stream=False)
        self._cache[entry.key] = llm
        self.created.append(entry.key)
        return llm


__all__ = [
    "SUPPORTED_PROVIDERS",
    "AllowlistModelResolver",
    "create_llm_for_model",
    "resolve_model_entry",
]
