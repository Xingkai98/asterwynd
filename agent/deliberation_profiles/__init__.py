"""Trusted profile packs for the deliberation framework.

``code_review`` and ``solution_design`` are product profiles; ``document_review``
is a configuration-only sample/fixture demonstrating core decoupling.
"""
from agent.deliberation_profiles.loader import (
    BuiltinProfiles,
    ProfileLoadError,
    build_trusted_components,
    load_builtin_registry,
    load_document_review_sample,
    load_profile_yaml,
    load_profiles_from_directory,
)

__all__ = [
    "BuiltinProfiles",
    "ProfileLoadError",
    "build_trusted_components",
    "load_builtin_registry",
    "load_document_review_sample",
    "load_profile_yaml",
    "load_profiles_from_directory",
]
