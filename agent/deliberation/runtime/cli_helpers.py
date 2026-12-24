"""Helpers shared by the Typer ``asterwynd deliberate`` commands."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Mapping

from agent.deliberation.canonical import canonical_json, strict_json_loads
from agent.deliberation.parse import parse_replay_bundle
from agent.deliberation.render import render
from agent.deliberation.replay import (
    OBSERVATION_PROVENANCE_UNVERIFIED,
    replay,
)
from agent.deliberation.runtime.errors import DeliberationError, error_exit_code
from agent.deliberation.runtime.report_md import render_report_markdown
from agent.deliberation.runtime.service import DeliberationService
from agent.deliberation.runtime.views import sanitize_external
from agent.artifact_store import atomic_write


def exit_code_for_completeness(completeness: str | None) -> int:
    mapping = {
        "complete": 0,
        "partial": 3,
        "insufficient": 4,
        "cancelled": 130,
    }
    return mapping.get(str(completeness or ""), 4)


def error_code_for_exception(exc: DeliberationError) -> int:
    if exc.exit_code is not None:
        return int(exc.exit_code)
    return int(error_exit_code(exc.code))


def format_error(exc: DeliberationError, *, as_json: bool = False) -> str:
    data = exc.to_dict()
    data["exit_code"] = error_code_for_exception(exc)
    if as_json:
        return json.dumps(data, ensure_ascii=False, sort_keys=True)
    return f"Error [{data['error_code']}]: {data['message']}"


def run_and_wait(
    service: DeliberationService,
    request: Any,
    *,
    workflow_id: str | None = None,
    resolve_model: Any = None,
    manager: Any = None,
    registry: Any = None,
) -> Any:
    """Run one deliberation to terminal inside a fresh event loop."""

    async def _inner():
        handle = service.start(
            request,
            registry=registry,
            manager=manager,
            resolve_model=resolve_model,
            workflow_id=workflow_id,
        )
        try:
            return await service.wait(handle.workflow_id)
        finally:
            await service.shutdown()

    return asyncio.run(_inner())


def load_replay_bundle(path: str | Path) -> Any:
    bundle_path = Path(path)
    try:
        stat = bundle_path.stat()
    except OSError as exc:
        raise DeliberationError(
            "bundle_unreadable", f"cannot read bundle {bundle_path}: {exc}", exit_code=2
        ) from exc
    if stat.st_size > 32 * 1024 * 1024:
        raise DeliberationError("bundle_too_large", "replay bundle exceeds 32 MiB", exit_code=2)
    try:
        text = bundle_path.read_text(encoding="utf-8")
        raw = strict_json_loads(text)
    except Exception as exc:  # noqa: BLE001
        raise DeliberationError(
            "invalid_bundle", f"bundle parse error: {exc}", exit_code=2
        ) from exc
    try:
        return parse_replay_bundle(raw)
    except Exception as exc:  # noqa: BLE001
        raise DeliberationError(
            "invalid_bundle", f"bundle schema error: {exc}", exit_code=2
        ) from exc


def resolve_replay_profile(bundle: Any, *, profile_dir: str | Path | None = None) -> Any:
    """Resolve the trusted profile for an offline bundle before replay.

    Offline replay must validate profile-specific extension schemas and policy
    consistency; it never trusts a bundle's self-declared checkers/policy.
    """
    from agent.deliberation_profiles.loader import (
        build_trusted_components,
        load_builtin_registry,
        load_document_review_sample,
        load_profile_yaml,
        load_profiles_from_directory,
    )
    from agent.deliberation.policy import ProfileRegistry

    profile_id = bundle.policy.profile_id
    profile_version = bundle.policy.profile_version
    builtins = load_builtin_registry()
    registry = builtins.registry
    if profile_dir is not None:
        root = Path(profile_dir)
        if not root.is_absolute():
            root = (Path.cwd() / root).absolute()
        load_profiles_from_directory(root, registry, builtins.components)
    elif profile_id == "document_review":
        try:
            load_document_review_sample(registry, builtins.components)
        except Exception:
            pass
    try:
        return registry.resolve(profile_id, profile_version)
    except KeyError as exc:
        raise DeliberationError(
            "unknown_profile",
            f"offline replay cannot resolve trusted profile {profile_id!r}@{profile_version!r}",
            detail={"profile_id": profile_id, "profile_version": profile_version},
            exit_code=2,
        ) from exc


def replay_to_report(
    bundle: Any, *, profile_spec: Any = None, profile_dir: str | Path | None = None
) -> dict[str, Any]:
    resolved = profile_spec or resolve_replay_profile(bundle, profile_dir=profile_dir)
    try:
        decisions = replay(
            bundle,
            profile_spec=resolved,
            # Offline bundles are external input: never trust self-reported
            # trusted_checker/verified_material tiers without verifiable
            # provenance (none is currently verifiable, so fail closed).
            observation_provenance=OBSERVATION_PROVENANCE_UNVERIFIED,
        )
        report = render(decisions, bundle.policy)
    except DeliberationError:
        raise
    except ValueError as exc:
        raise DeliberationError(
            "invalid_bundle", f"replay validation failed: {exc}", exit_code=2
        ) from exc
    provenance = decisions.diagnostics.get("observation_provenance") or {}
    downgrades = provenance.get("downgrades") or []
    data = report.to_dict()
    data["offline_replay"] = {
        "mode": "offline_replay",
        "bundle_schema_version": bundle.schema_version,
        "published_as_workflow": False,
        "model_calls_made": 0,
        "observation_provenance": OBSERVATION_PROVENANCE_UNVERIFIED,
        "trusted_observations_downgraded": int(
            provenance.get("downgraded_count", 0) or 0
        ),
        "downgraded_observations": [
            {
                "observation_id": item.get("observation_id"),
                "claimed_source_tier": item.get("claimed_source_tier"),
                "effective_source_tier": item.get("effective_source_tier"),
                "reason": item.get("reason"),
            }
            for item in downgrades
        ],
        "limitations": [
            "offline bundle provenance is not verifiable; self-reported "
            "trusted_checker/verified_material observations are downgraded to "
            "user_supplied clue tier",
            "unverified offline observations cannot satisfy required checks or "
            "produce confirmed verification or must_fix/suggest_fix dispositions",
        ],
    }
    return data


def _check_out_path(path: Path) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = (Path.cwd() / candidate).absolute()
    current = Path(candidate.anchor or "/")
    for part in candidate.parts[1:]:
        current = current / part
        if current.exists() and current.is_symlink():
            raise DeliberationError(
                "invalid_output_path",
                f"output path traverses a symlink: {current}",
                exit_code=2,
            )
    return candidate


def write_replay_output(report: Mapping[str, Any], out_path: str | Path | None, *, format: str = "json") -> str | None:
    if format not in ("json", "markdown"):
        raise DeliberationError(
            "invalid_view_option", f"unsupported output format: {format!r}", exit_code=2
        )
    if out_path is None:
        return None
    target = _check_out_path(Path(out_path))
    safe = sanitize_external(report)
    if format == "markdown":
        text = render_report_markdown(safe, decisions=None, accounting=safe.get("accounting_status"))
    else:
        text = json.dumps(safe, ensure_ascii=False, sort_keys=True, indent=2)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, text)
    except OSError as exc:
        raise DeliberationError(
            "persistence_error", f"cannot write replay output {target}: {exc}", exit_code=4
        ) from exc
    return str(target)


__all__ = [
    "error_code_for_exception",
    "exit_code_for_completeness",
    "format_error",
    "load_replay_bundle",
    "replay_to_report",
    "run_and_wait",
    "write_replay_output",
]
