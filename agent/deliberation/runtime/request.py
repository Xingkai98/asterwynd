"""Request parsing, input-root path authorization and input freezing."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from agent.deliberation.canonical import strict_json_loads
from agent.deliberation.models import Snapshot
from agent.deliberation.parsing import SchemaError, validate_segment
from agent.deliberation.policy import ProfileRegistry, ResolvedProfile, TrustedComponents
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.scope import DeliberationScope
from agent.deliberation_profiles.common import InputAdapterError
from agent.deliberation_profiles.loader import (
    ProfileLoadError,
    load_profiles_from_directory,
    strict_yaml_loads,
)

MAX_REQUEST_FILE_BYTES = 256 * 1024
_FORBIDDEN_TOP_KEYS = {
    "workspace", "state_root", "profile_dir", "input_roots", "models",
    "tools", "web", "deployment_limits", "api_key", "provider",
}
_TOP_ALLOWED = {"profile", "input", "participants", "analyst", "limits", "debate"}
_INPUT_ALLOWED = {"kind", "bundle", "base", "head", "paths", "context", "created_at"}
_INPUT_FORBIDDEN = {
    "workspace", "state_root", "profile_dir", "input_roots", "uri",
    "git_dir", "repo_path",
}


@dataclass(frozen=True)
class RequestConfig:
    profile_id: str
    profile_version: str | None
    input: Mapping[str, Any]
    participants: Any = None
    analyst: Any = None
    analyst_provided: bool = False
    limits: Any = None
    debate: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InputRequest:
    input: Mapping[str, Any]
    bundle_path: Path | None = None
    raw: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ReadScope:
    workspace: Path
    input_roots: tuple[Path, ...]


def parse_request_config(raw: Any) -> RequestConfig:
    if not isinstance(raw, Mapping):
        raise DeliberationError("invalid_config", "request config must be an object")
    data = dict(raw)
    forbidden = sorted(set(data) & _FORBIDDEN_TOP_KEYS)
    if forbidden:
        raise DeliberationError(
            "forbidden_config_field",
            f"request config cannot set deployment-fixed field(s): {', '.join(forbidden)}",
        )
    unknown = sorted(set(data) - _TOP_ALLOWED)
    if unknown:
        raise DeliberationError(
            "unknown_config_field",
            f"unknown request config field(s): {', '.join(unknown)}",
        )
    profile_raw = data.get("profile")
    if isinstance(profile_raw, str):
        profile_id = profile_raw.strip()
        profile_version = None
    elif isinstance(profile_raw, Mapping):
        unknown_profile = sorted(set(profile_raw) - {"id", "version"})
        if unknown_profile:
            raise DeliberationError(
                "unknown_config_field",
                f"unknown profile field(s): {', '.join(unknown_profile)}",
            )
        profile_id = profile_raw.get("id")
        profile_version = profile_raw.get("version")
    else:
        raise DeliberationError("missing_profile", "profile {id, version} is required")
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise DeliberationError("invalid_profile", "profile.id must be a non-empty string")
    try:
        profile_id = validate_segment(profile_id.strip(), "profile.id", label="profile id")
    except SchemaError as exc:
        raise DeliberationError("invalid_profile", str(exc)) from exc
    if profile_version is not None and (not isinstance(profile_version, str) or not profile_version.strip()):
        raise DeliberationError("invalid_profile", "profile.version must be a non-empty string")

    input_raw = data.get("input")
    if not isinstance(input_raw, Mapping):
        raise DeliberationError("missing_input", "input object is required")
    input_data = dict(input_raw)
    forbidden_input = sorted(set(input_data) & _INPUT_FORBIDDEN)
    if forbidden_input:
        raise DeliberationError(
            "forbidden_config_field",
            f"input cannot set deployment-fixed field(s): {', '.join(forbidden_input)}",
        )
    unknown_input = sorted(set(input_data) - _INPUT_ALLOWED)
    if unknown_input:
        raise DeliberationError(
            "unknown_config_field",
            f"unknown input field(s): {', '.join(unknown_input)}",
        )
    debate_raw = data.get("debate", {})
    if debate_raw is None:
        debate_raw = {}
    if not isinstance(debate_raw, Mapping):
        raise DeliberationError("invalid_debate", "debate must be an object")
    unknown_debate = sorted(set(debate_raw) - {"enabled"})
    if unknown_debate:
        raise DeliberationError(
            "unknown_config_field",
            f"unknown debate field(s): {', '.join(unknown_debate)}",
        )
    enabled = debate_raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise DeliberationError("invalid_debate", "debate.enabled must be a boolean")
    if enabled:
        raise DeliberationError(
            "debate_not_supported_phase1",
            "targeted debate is Phase 2 and is not available in this P1 delivery",
        )
    participants = data.get("participants")
    if participants is not None and not isinstance(participants, list):
        raise DeliberationError("invalid_participants", "participants must be a list")
    analyst_provided = "analyst" in data
    analyst = data.get("analyst")
    if analyst_provided and analyst is None:
        analyst = {"enabled": False}
    if analyst is not None and not isinstance(analyst, Mapping):
        raise DeliberationError("invalid_analyst", "analyst must be an object or null")
    return RequestConfig(
        profile_id=profile_id,
        profile_version=profile_version.strip() if isinstance(profile_version, str) else None,
        input=input_data,
        participants=participants,
        analyst=analyst,
        analyst_provided=analyst_provided,
        limits=data.get("limits"),
        debate=dict(debate_raw),
    )


def load_request_file(path: str | Path, *, max_bytes: int = MAX_REQUEST_FILE_BYTES) -> RequestConfig:
    file_path = Path(path)
    try:
        stat = file_path.stat()
    except OSError as exc:
        raise DeliberationError("config_unreadable", f"cannot read config {file_path}: {exc}", exit_code=2) from exc
    if stat.st_size > max_bytes:
        raise DeliberationError("config_too_large", f"config exceeds {max_bytes} bytes", exit_code=2)
    try:
        text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DeliberationError("config_unreadable", f"cannot read config {file_path}: {exc}", exit_code=2) from exc
    suffix = file_path.suffix.lower()
    try:
        if suffix == ".json":
            raw = strict_json_loads(text)
        else:
            raw = strict_yaml_loads(text, path=str(file_path))
    except Exception as exc:
        raise DeliberationError("invalid_config", f"config parse error: {exc}", exit_code=2) from exc
    return parse_request_config(raw)


def load_profile_dir_into_registry(
    scope: DeliberationScope,
    registry: ProfileRegistry,
    components: TrustedComponents,
) -> None:
    if scope.profile_dir is None:
        return
    try:
        load_profiles_from_directory(scope.profile_dir, registry, components)
    except ProfileLoadError as exc:
        raise DeliberationError(exc.code, exc.message, detail=exc.path, exit_code=2) from exc
    except ValueError as exc:
        raise DeliberationError("invalid_profile", str(exc), exit_code=2) from exc


def resolve_profile(registry: ProfileRegistry, request: RequestConfig) -> ResolvedProfile:
    if request.profile_version is not None:
        try:
            return registry.resolve(request.profile_id, request.profile_version)
        except KeyError as exc:
            raise DeliberationError(
                "unknown_profile",
                f"unknown profile {request.profile_id!r}@{request.profile_version!r}",
                exit_code=2,
            ) from exc
    matches = [
        entry
        for entry in registry.list_profiles()
        if entry["id"] == request.profile_id
    ]
    if not matches:
        raise DeliberationError(
            "unknown_profile", f"unknown profile {request.profile_id!r}", exit_code=2
        )
    if len(matches) > 1:
        raise DeliberationError(
            "profile_version_required",
            f"profile {request.profile_id!r} has multiple versions; specify version",
            exit_code=2,
        )
    return registry.resolve(matches[0]["id"], matches[0]["version"])


def resolve_input_path(raw_path: Any, scope: DeliberationScope) -> Path:
    """Resolve a request path strictly relative to deployment input_roots."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise DeliberationError("invalid_input_path", "bundle path must be a non-empty string")
    text = raw_path.strip()
    if "\x00" in text or "\\" in text:
        raise DeliberationError("invalid_input_path", f"invalid characters in input path: {text!r}")
    if "://" in text:
        raise DeliberationError("invalid_input_path", "URIs are not accepted for input paths")
    if text.startswith(("/", "~")) or os.path.isabs(text):
        raise DeliberationError("invalid_input_path", "absolute paths are not accepted for input paths")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise DeliberationError("invalid_input_path", "input path must not contain '..'")
    roots = scope.input_roots or (scope.workspace,)
    for root in roots:
        root_path = Path(root).resolve()
        candidate = root_path.joinpath(*parts)
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved == root_path or root_path not in resolved.parents:
            continue
        if not resolved.exists():
            # Keep searching other roots; if none exists report below.
            last_candidate = resolved
            continue
        if not resolved.is_file():
            raise DeliberationError("invalid_input_path", f"input path is not a file: {text!r}")
        return resolved
    raise DeliberationError(
        "input_not_found",
        f"input path {text!r} was not found under configured input_roots",
        detail={"path": text, "input_roots": [str(root) for root in roots]},
    )


def resolve_request_paths(request: RequestConfig, scope: DeliberationScope) -> tuple[dict[str, Any], Path | None]:
    input_cfg = dict(request.input)
    bundle = input_cfg.get("bundle")
    resolved_bundle: Path | None = None
    if isinstance(bundle, str):
        resolved_bundle = resolve_input_path(bundle, scope)
    elif bundle is not None and not isinstance(bundle, Mapping):
        raise DeliberationError(
            "invalid_input", "input.bundle must be a relative path or inline object"
        )
    return input_cfg, resolved_bundle


def freeze_input(
    resolved_profile: ResolvedProfile,
    components: TrustedComponents,
    request: RequestConfig,
    scope: DeliberationScope,
) -> tuple[Snapshot, dict[str, Any], Path | None]:
    input_cfg, bundle_path = resolve_request_paths(request, scope)
    spec = resolved_profile.spec
    adapter = components.input_adapters.get(spec.input_adapter)
    if adapter is None:
        raise DeliberationError(
            "adapter_not_registered",
            f"input adapter {spec.input_adapter!r} is not registered",
            exit_code=2,
        )
    read_scope = ReadScope(workspace=scope.workspace, input_roots=scope.input_roots)
    input_request = InputRequest(input=input_cfg, bundle_path=bundle_path, raw=request.input)
    try:
        if hasattr(adapter, "freeze"):
            snapshot = adapter.freeze(input_request, read_scope)
        elif callable(adapter):
            snapshot = adapter(input_request, read_scope)
        else:
            raise DeliberationError("adapter_not_registered", "input adapter has no freeze()")
    except InputAdapterError as exc:
        raise DeliberationError(exc.code, exc.message, detail=exc.path, exit_code=2) from exc
    except DeliberationError:
        raise
    except Exception as exc:
        raise DeliberationError(
            "input_freeze_failed",
            f"{type(exc).__name__}: {exc}",
            exit_code=2,
        ) from exc
    if not isinstance(snapshot, Snapshot):
        raise DeliberationError("adapter_invalid", "input adapter must return a Snapshot")
    if not snapshot.input_hash or not snapshot.input_hash.startswith("sha256:"):
        raise DeliberationError("adapter_invalid", "snapshot input_hash is missing/invalid")
    return snapshot, input_cfg, bundle_path


__all__ = [
    "InputRequest",
    "ReadScope",
    "RequestConfig",
    "freeze_input",
    "load_profile_dir_into_registry",
    "load_request_file",
    "parse_request_config",
    "resolve_input_path",
    "resolve_profile",
    "resolve_request_paths",
]
