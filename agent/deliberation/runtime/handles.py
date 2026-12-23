"""Bounded handles returned by DeliberationService (§3.2, §10.2)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PREVIEW_MAX_CHARS = 1200
HANDLE_SCHEMA_VERSION = "deliberation.handle.v1"


def _preview(text: str) -> str:
    text = str(text or "")
    if len(text) <= PREVIEW_MAX_CHARS:
        return text
    return text[: PREVIEW_MAX_CHARS - 1] + "…"


@dataclass(frozen=True)
class DeliberationHandle:
    deliberation_id: str
    workflow_id: str
    status: str
    started_at: str
    owner_pid: int
    profile: dict[str, Any]
    participant_count: int
    preview: str = ""
    schema_version: str = HANDLE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        data = {
            "schema_version": self.schema_version,
            "deliberation_id": self.deliberation_id,
            "workflow_id": self.workflow_id,
            "status": self.status,
            "started_at": self.started_at,
            "owner_pid": self.owner_pid,
            "profile": dict(self.profile),
            "participant_count": self.participant_count,
            "preview": _preview(self.preview),
        }
        return data


@dataclass(frozen=True)
class ReportHandle:
    workflow_id: str
    workflow_status: str
    completeness: str
    report_ref: str
    manifest_ref: str
    counts: dict[str, Any] = field(default_factory=dict)
    missing_count: int = 0
    attribution_ref: str | None = None
    preview: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "workflow_status": self.workflow_status,
            "completeness": self.completeness,
            "counts": dict(self.counts),
            "missing_count": self.missing_count,
            "report_ref": self.report_ref,
            "manifest_ref": self.manifest_ref,
            "attribution_ref": self.attribution_ref,
            "preview": _preview(self.preview),
        }


__all__ = ["DeliberationHandle", "ReportHandle", "PREVIEW_MAX_CHARS", "HANDLE_SCHEMA_VERSION"]
