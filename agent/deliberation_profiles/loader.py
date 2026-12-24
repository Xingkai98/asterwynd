"""Strict profile loading and built-in trusted component assembly."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from agent.deliberation.canonical import ensure_finite, strict_json_loads
from agent.deliberation.checkers import register_generic_checkers
from agent.deliberation.policy import (
    DecisionPolicy,
    ProfileRegistry,
    ProfileSpec,
    TrustedComponents,
    parse_profile_spec,
)
from agent.deliberation_profiles import generic as generic_components
from agent.deliberation_profiles.code_review.adapter import (
    CodeReviewInputAdapter,
    CodeSnapshotSearchScope,
    CodeSpanReader,
)
from agent.deliberation_profiles.code_review.checkers import register_code_review_checkers
from agent.deliberation_profiles.code_review.grouping import GROUPING_POLICY as CODE_REVIEW_GROUPING
from agent.deliberation_profiles.code_review.prompts import CODE_REVIEW_PROMPTS
from agent.deliberation_profiles.common import InputAdapterError
from agent.deliberation_profiles.solution_design.adapter import (
    RequirementReader,
    RequirementSearchScope,
    SolutionDesignInputAdapter,
)
from agent.deliberation_profiles.solution_design.checkers import (
    register_solution_design_checkers,
)
from agent.deliberation_profiles.solution_design.prompts import SOLUTION_DESIGN_PROMPTS

MAX_PROFILE_FILE_BYTES = 256 * 1024
MAX_PROFILE_FILES = 64
MAX_YAML_DEPTH = 32
MAX_YAML_NODES = 4000


class ProfileLoadError(ValueError):
    """Structured profile loading error."""

    def __init__(self, code: str, message: str, *, path: str | None = None) -> None:
        self.code = code
        self.message = message
        self.path = path
        super().__init__(f"{code}: {message}")


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader: _UniqueKeyLoader, node, deep: bool = False):
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ProfileLoadError("duplicate_key", f"duplicate YAML key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


def strict_yaml_loads(text: str, *, path: str = "profile") -> Any:
    if not isinstance(text, str):
        raise ProfileLoadError("invalid_yaml", "input must be text", path=path)
    try:
        value = yaml.load(text, Loader=_UniqueKeyLoader)
    except ProfileLoadError:
        raise
    except yaml.YAMLError as exc:
        raise ProfileLoadError("invalid_yaml", str(exc), path=path) from exc
    try:
        ensure_finite(value)
    except ValueError as exc:
        raise ProfileLoadError("invalid_yaml", str(exc), path=path) from exc
    _check_yaml_limits(value, path=path)
    return value


def _check_yaml_limits(value: Any, *, path: str, depth: int = 0, budget: list[int] | None = None) -> None:
    if budget is None:
        budget = [MAX_YAML_NODES]
    budget[0] -= 1
    if budget[0] < 0:
        raise ProfileLoadError("yaml_too_large", "YAML document has too many nodes", path=path)
    if depth > MAX_YAML_DEPTH:
        raise ProfileLoadError("yaml_too_deep", "YAML document nesting is too deep", path=path)
    if isinstance(value, Mapping):
        for item in value.values():
            _check_yaml_limits(item, path=path, depth=depth + 1, budget=budget)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_yaml_limits(item, path=path, depth=depth + 1, budget=budget)


def build_trusted_components() -> TrustedComponents:
    """Assemble all trusted built-in components (generic + two product profiles)."""
    components = TrustedComponents()
    register_generic_checkers(components)
    register_code_review_checkers(components)
    register_solution_design_checkers(components)

    components.input_adapters.update(
        {
            "pr_snapshot_v1": CodeReviewInputAdapter(),
            "requirements_bundle_v1": SolutionDesignInputAdapter(),
            "text_bundle_v1": generic_components.TextBundleInputAdapter(),
        }
    )
    components.input_schemas.update(
        {
            "pr_snapshot_bundle_v1": {"type": "object"},
            "requirements_bundle_v1": {"type": "object"},
            "text_bundle_v1": {"type": "object"},
        }
    )
    components.output_schemas.update(
        {
            "claims_v1": {
                "schema_version": "deliberation.pass.v1",
                "required": ["schema_version", "coverage", "claims", "options", "questions"],
            }
        }
    )
    components.object_ref_schemas.update(
        {
            "code_span_v1": {"locator": "path", "span": {"start": "int", "end": "int", "side": "old|new"}},
            "requirement_ref_v1": {"kind": "requirement|constraint|interface|dependency|criterion"},
            "text_span_v1": {"span": {"unit": "paragraph"}},
        }
    )
    components.object_text_readers.update(
        {
            "code_span_reader_v1": CodeSpanReader(),
            "requirement_reader_v1": RequirementReader(),
            "text_span_reader_v1": generic_components.TextSpanReader(),
        }
    )
    components.search_scopes.update(
        {
            "code_snapshot_search_v1": CodeSnapshotSearchScope(),
            "requirement_search_scope_v1": RequirementSearchScope(),
            "text_search_scope_v1": generic_components.TextSearchScope(),
        }
    )
    components.report_templates.update(
        {
            "generic_decision_v1": "generic_decision_v1",
            "code_review_decision_v1": "code_review_decision_v1",
            "solution_design_decision_v1": "solution_design_decision_v1",
        }
    )
    components.grouping_policies["code_review.root_cause_display_v1"] = CODE_REVIEW_GROUPING
    components.decision_policies["evidence_first_v1"] = DecisionPolicy(
        id="evidence_first_v1",
        version="1.0.0",
        grants=(),
        fallback="pending_verification",
        human_disposition="human_decision",
        likely_false_dispositions=("pending_verification", "human_decision"),
        ignorable_dispositions=("verified_ignorable",),
        actions={
            "must_fix": "列出证据与未决项，由人决定",
            "suggest_fix": "列出补证动作与影响",
            "human_decision": "展示双方证据与需人决定的事项",
            "verified_ignorable": "明示被证伪的具体断言与范围",
            "pending_verification": "列出缺证原因与验证下一步",
        },
    )
    prompt_registry: dict[str, str] = {
        "generic.participant.v1": generic_components.GENERIC_PARTICIPANT_PROMPT,
        "generic.analyst.v1": generic_components.GENERIC_ANALYST_PROMPT,
        **CODE_REVIEW_PROMPTS,
        **SOLUTION_DESIGN_PROMPTS,
    }
    components.roles.update(prompt_registry)
    return components


def load_profile_yaml(
    path: Path,
    registry: ProfileRegistry,
    components: TrustedComponents,
    *,
    builtin: bool = False,
):
    path = Path(path)
    try:
        stat = path.stat()
    except OSError as exc:
        raise ProfileLoadError("profile_unreadable", str(exc), path=str(path)) from exc
    if stat.st_size > MAX_PROFILE_FILE_BYTES:
        raise ProfileLoadError(
            "profile_too_large",
            f"profile exceeds {MAX_PROFILE_FILE_BYTES} bytes",
            path=str(path),
        )
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ProfileLoadError("profile_unreadable", str(exc), path=str(path)) from exc
    raw = strict_yaml_loads(text, path=str(path))
    try:
        spec = parse_profile_spec(raw, path=f"profile[{path.name}]")
    except ValueError as exc:
        raise ProfileLoadError("invalid_profile", str(exc), path=str(path)) from exc
    try:
        resolved = registry.register(spec, components, builtin=builtin)
    except ValueError as exc:
        raise ProfileLoadError("profile_registration_failed", str(exc), path=str(path)) from exc
    return resolved


def load_profiles_from_directory(
    profile_dir: Path,
    registry: ProfileRegistry,
    components: TrustedComponents,
) -> list[Any]:
    """Load explicitly configured profile YAML files from ONE trusted directory."""
    root = Path(profile_dir)
    if not root.is_dir():
        raise ProfileLoadError("profile_dir_missing", f"not a directory: {root}", path=str(root))
    candidates: list[Path] = []
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if entry.is_symlink():
            continue
        if entry.is_file() and entry.suffix in (".yaml", ".yml"):
            candidates.append(entry)
        elif entry.is_dir() and (entry / "profile.yaml").is_file():
            candidates.append(entry / "profile.yaml")
        elif entry.is_dir() and (entry / "profile.yml").is_file():
            candidates.append(entry / "profile.yml")
    if len(candidates) > MAX_PROFILE_FILES:
        raise ProfileLoadError("too_many_profiles", f"directory has >{MAX_PROFILE_FILES} profiles")
    resolved = []
    for path in candidates:
        resolved.append(load_profile_yaml(path, registry, components))
    return resolved


_BUILTIN_ROOT = Path(__file__).resolve().parent


@dataclass
class BuiltinProfiles:
    registry: ProfileRegistry
    components: TrustedComponents


def load_builtin_registry() -> BuiltinProfiles:
    components = build_trusted_components()
    registry = ProfileRegistry()
    for profile_id in ("code_review", "solution_design"):
        profile_path = _BUILTIN_ROOT / profile_id / "profile.yaml"
        load_profile_yaml(profile_path, registry, components, builtin=True)
    return BuiltinProfiles(registry=registry, components=components)


def load_document_review_sample(registry: ProfileRegistry, components: TrustedComponents):
    return load_profile_yaml(
        _BUILTIN_ROOT / "document_review" / "profile.yaml",
        registry,
        components,
    )


def profile_file_digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()


__all__ = [
    "BuiltinProfiles",
    "ProfileLoadError",
    "build_trusted_components",
    "load_builtin_registry",
    "load_document_review_sample",
    "load_profile_yaml",
    "load_profiles_from_directory",
    "profile_file_digest",
    "strict_yaml_loads",
]
