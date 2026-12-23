"""Deployment/session-fixed deliberation scope and state factory wiring."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from agent.config import AsterwyndConfig, DeliberationLimitsConfig, DeliberationModelConfig
from agent.deliberation.runtime.errors import DeliberationError
from agent.state_store import StateStoreFactory, StateStoreError


@dataclass(frozen=True)
class DeliberationScope:
    workspace: Path
    state_root: Path
    input_roots: tuple[Path, ...]
    profile_dir: Path | None
    deployment_limits: DeliberationLimitsConfig
    models: Mapping[str, DeliberationModelConfig]
    tools_enabled: bool = False
    web_enabled: bool = False
    web_host: str = "127.0.0.1"
    web_auth_token_env: str = "ASTERWYND_DELIBERATION_TOKEN"
    web_auth_required_on_non_loopback: bool = True
    per_workspace_concurrency: int = 1
    rate_limit_per_min: int = 6
    system_budget: Mapping[str, Any] = field(default_factory=dict)
    structure_limits: Mapping[str, int] = field(default_factory=dict)
    entry_depth: int = 0

    def store_factory(self) -> StateStoreFactory:
        try:
            return StateStoreFactory(self.state_root, workspace_root=self.workspace)
        except StateStoreError as exc:
            raise DeliberationError(exc.code, exc.message, detail=exc.path) from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": str(self.workspace),
            "state_root": str(self.state_root),
            "input_roots": [str(item) for item in self.input_roots],
            "profile_dir": str(self.profile_dir) if self.profile_dir else None,
            "deployment_limits": {
                "max_participants": self.deployment_limits.max_participants,
                "max_total_cost_usd": self.deployment_limits.max_total_cost_usd,
                "max_total_runs": self.deployment_limits.max_total_runs,
                "max_wall_time_s": self.deployment_limits.max_wall_time_s,
                "max_concurrent_deliberations": self.deployment_limits.max_concurrent_deliberations,
                "max_total_tokens": self.deployment_limits.max_total_tokens,
            },
            "models": {
                key: {
                    "provider": item.provider,
                    "model": item.model,
                    "family": item.family,
                    "context_window": item.context_window,
                    "price_source": item.price_source,
                }
                for key, item in sorted(self.models.items())
            },
            "tools_enabled": self.tools_enabled,
            "web_enabled": self.web_enabled,
            "web_host": self.web_host,
            "per_workspace_concurrency": self.per_workspace_concurrency,
            "rate_limit_per_min": self.rate_limit_per_min,
            "entry_depth": self.entry_depth,
            "structure_limits": dict(self.structure_limits),
            "system_budget": dict(self.system_budget),
        }


def build_scope_from_config(
    config: AsterwyndConfig,
    *,
    workspace: str | Path | None = None,
    state_root: str | Path | None = None,
    entry_depth: int | None = None,
) -> DeliberationScope:
    delib = config.deliberation
    ws = Path(workspace).expanduser().resolve() if workspace is not None else Path.cwd().resolve()
    if state_root is not None:
        raw_state = Path(state_root).expanduser()
        if not raw_state.is_absolute():
            raw_state = ws / raw_state
        state = raw_state.absolute()
    elif delib.state_root is not None:
        state = Path(delib.state_root).expanduser().resolve()
    else:
        state = ws / ".asterwynd"
    input_roots = tuple(delib.input_roots) if delib.input_roots else (ws,)
    for root in input_roots:
        if not root.is_absolute():
            raise DeliberationError("invalid_input_root", f"input root must be absolute: {root}")
    if delib.profile_dir is not None and not delib.profile_dir.is_absolute():
        raise DeliberationError("invalid_profile_dir", "profile_dir must be absolute")
    models = {item.key: item for item in delib.models}
    workflow = getattr(getattr(config, "subagents", None), "workflow", None)
    system_budget = {}
    if workflow is not None:
        budget = getattr(workflow, "budget", None)
        if budget is not None:
            system_budget = {
                "max_total_tokens": getattr(budget, "max_total_tokens", 0),
                "max_total_cost_usd": getattr(budget, "max_total_cost_usd", 0.0),
                "max_total_runs": getattr(budget, "max_total_runs", 0),
                "max_wall_time_s": getattr(budget, "max_wall_time_s", 0.0),
            }
    structure_limits = {}
    if workflow is not None:
        structure_limits = {
            "recursion_limit": int(getattr(workflow, "recursion_limit", 100)),
            "max_nodes": int(getattr(workflow, "max_nodes", 200)),
            "max_runs": int(getattr(workflow, "max_runs", 300)),
        }
    if entry_depth is None:
        try:
            from agent.subagent.context import current_spawn_depth

            entry_depth = int(current_spawn_depth())
        except Exception:  # noqa: BLE001
            entry_depth = 0
    return DeliberationScope(
        workspace=ws,
        state_root=state,
        input_roots=input_roots,
        profile_dir=delib.profile_dir,
        deployment_limits=delib.limits,
        models=models,
        tools_enabled=delib.tools.enabled,
        web_enabled=delib.web.enabled,
        web_host=delib.web.host,
        web_auth_token_env=delib.web.auth_token_env,
        web_auth_required_on_non_loopback=delib.web.auth_required_on_non_loopback,
        per_workspace_concurrency=delib.web.per_workspace_concurrency,
        rate_limit_per_min=delib.web.rate_limit_per_min,
        system_budget=system_budget,
        structure_limits=structure_limits,
        entry_depth=max(int(entry_depth), 0),
    )


def _host_is_loopback(host: str) -> bool:
    normalized = (host or "").strip().lower().strip("[]")
    if normalized in ("localhost", "::1", "0:0:0:0:0:0:0:1"):
        return True
    import ipaddress

    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_web_exposure(scope: DeliberationScope) -> None:
    """Non-loopback Web exposure requires auth and rate limiting configured."""
    host = (scope.web_host or "").strip().lower()
    loopback = _host_is_loopback(host)
    if not loopback:
        if not scope.web_enabled:
            raise DeliberationError("web_disabled", "deliberation web entry is disabled")
        # Non-loopback exposure always requires an auth token; the config flag
        # cannot disable authentication on a public bind address. Reject an
        # explicit false instead of silently ignoring it.
        if not scope.web_auth_required_on_non_loopback:
            raise DeliberationError(
                "invalid_config",
                "non-loopback deliberation web exposure always requires authentication; "
                "auth_required_on_non_loopback cannot be false",
            )
        import os

        token = os.environ.get(scope.web_auth_token_env, "")
        if not token:
            raise DeliberationError(
                "web_auth_required",
                "non-loopback deliberation web exposure requires an auth token configured",
            )
        if scope.rate_limit_per_min <= 0:
            raise DeliberationError("rate_limit_required", "non-loopback web exposure requires rate limiting")


__all__ = [
    "DeliberationScope",
    "build_scope_from_config",
    "validate_web_exposure",
]
