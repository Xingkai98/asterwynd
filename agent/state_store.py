"""Unified managed state-root factory and protected artifact store (§5.2/§9.1).

Covers WorkflowStore, SubagentSnapshotStore, AgentArtifactStore, ledger, trace,
events and event manifests under one deployment-fixed ``state_root``.  Writes
validate path segments and refuse symlink traversal/escapes.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from agent.artifact_store import (
    AgentArtifactStore,
    atomic_write,
    validate_segment,
)
from agent.subagent.snapshot import SubagentSnapshotStore
from agent.subagent.workflow_store import WorkflowStore

DEFAULT_STATE_DIRNAME = ".asterwynd"
PROTECTED_REF_PREFIX = "protected://deliberation/"
PROTECTED_SCHEMA_VERSION = "deliberation.protected.v1"


class StateStoreError(ValueError):
    def __init__(self, code: str, message: str, *, path: str | None = None) -> None:
        self.code = code
        self.message = message
        self.path = path
        super().__init__(f"{code}: {message}")


class PersistenceError(RuntimeError):
    """Required deliberation artifact could not be persisted."""

    code = "persistence_error"

    def __init__(self, message: str, *, key: str | None = None, path: str | None = None) -> None:
        self.key = key
        self.path = path
        super().__init__(f"persistence_error: {message}")


class ProtectedStoreError(ValueError):
    pass


def _check_no_symlink_components(path: Path, *, stop: Path | None = None) -> None:
    """Reject symlinks in a path (optionally only below ``stop``)."""
    candidate = Path(path)
    parts = candidate.parts
    if stop is not None:
        stop_parts = Path(stop).parts
        if parts[: len(stop_parts)] == stop_parts:
            parts = parts[len(stop_parts):]
            current = Path(stop)
        else:
            current = Path(parts[0])
            parts = parts[1:]
    else:
        current = Path(parts[0]) if parts else Path(".")
        parts = parts[1:]
    for part in parts:
        current = current / part
        try:
            if current.is_symlink():
                raise StateStoreError(
                    "symlink_escape",
                    f"state path traverses symlink: {current}",
                    path=str(current),
                )
        except OSError as exc:
            raise StateStoreError("state_path_unreadable", str(exc), path=str(current)) from exc


class ProtectedStore:
    """Trusted-only original artifact store (never exposed via artifact://)."""

    def __init__(self, root: Path, workflow_id: str) -> None:
        self._root = Path(root)
        self.workflow_id = validate_segment(workflow_id, "workflow_id")

    @property
    def root(self) -> Path:
        return self._root

    def _safe_path(self, key: str) -> Path:
        if not isinstance(key, str) or not key:
            raise ProtectedStoreError("protected key must be non-empty")
        segments = key.split("/")
        validated = [validate_segment(segment, "protected key segment") for segment in segments]
        target = self._root.joinpath(*validated)
        base = self._root.resolve() if self._root.exists() else self._root.absolute()
        try:
            _check_no_symlink_components(self._root)
            _check_no_symlink_components(target, stop=self._root)
        except StateStoreError as exc:
            raise ProtectedStoreError(str(exc)) from exc
        return target

    def ref_for(self, key: str) -> str:
        self._safe_path(key)
        return f"{PROTECTED_REF_PREFIX}{self.workflow_id}/{key}"

    def key_from_ref(self, ref: str) -> str:
        if not isinstance(ref, str) or not ref.startswith(PROTECTED_REF_PREFIX):
            raise ProtectedStoreError("invalid protected ref")
        rest = ref[len(PROTECTED_REF_PREFIX):]
        parts = rest.split("/", 1)
        if len(parts) != 2:
            raise ProtectedStoreError("malformed protected ref")
        wid, key = parts
        if wid != self.workflow_id:
            raise ProtectedStoreError("protected ref belongs to another workflow")
        self._safe_path(key)
        return key

    def write_artifact(self, key: str, text: str) -> str:
        path = self._safe_path(key)
        try:
            self._ensure_root()
            path.parent.mkdir(parents=True, exist_ok=True)
            _check_no_symlink_components(path, stop=self._root)
            atomic_write(path, text)
        except StateStoreError:
            raise
        except OSError as exc:
            raise PersistenceError(
                f"protected write failed for {key}: {exc}", key=key, path=str(path)
            ) from exc
        return self.ref_for(key)

    def write_json(self, key: str, value: Any) -> str:
        return self.write_artifact(
            key,
            json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2),
        )

    def read_artifact(self, key: str) -> str | None:
        path = self._safe_path(key)
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None

    def read_json(self, key: str) -> Any:
        text = self.read_artifact(key)
        if text is None:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ProtectedStoreError(f"invalid protected JSON for {key}: {exc}") from exc

    def read_ref(self, ref: str) -> str | None:
        key = self.key_from_ref(ref)
        return self.read_artifact(key)

    def read_json_ref(self, ref: str) -> Any:
        key = self.key_from_ref(ref)
        return self.read_json(key)

    def exists(self, key: str) -> bool:
        try:
            return self._safe_path(key).is_file()
        except ProtectedStoreError:
            return False

    # Compatibility aliases for trusted callers; internal file I/O lives in
    # write_artifact/read_artifact so static encoding hygiene stays unambiguous.
    read_text = read_artifact
    write_text = write_artifact

    def _ensure_root(self) -> None:
        parent = self._root.parent
        parent.mkdir(parents=True, exist_ok=True)
        _check_no_symlink_components(self._root)
        self._root.mkdir(parents=True, exist_ok=True)


class StateStoreFactory:
    """Resolve all deliberation workflow artifacts under one managed state root."""

    def __init__(
        self,
        state_root: str | Path,
        *,
        workspace_root: str | Path | None = None,
        create: bool = False,
    ) -> None:
        raw = Path(state_root).expanduser()
        if not raw.is_absolute():
            raw = (Path(workspace_root) if workspace_root is not None else Path.cwd()) / raw
        raw = raw.absolute()
        self._validate_state_root(raw)
        self.state_root = raw
        self.workspace_root = Path(workspace_root).resolve() if workspace_root is not None else None
        self._workflow_stores: dict[str, WorkflowStore] = {}
        if create:
            self.ensure_writable()

    @staticmethod
    def _validate_state_root(path: Path) -> None:
        _check_no_symlink_components(path)
        if path.exists() and not path.is_dir():
            raise StateStoreError(
                "state_root_not_directory", f"state_root is not a directory: {path}", path=str(path)
            )
        for parent in path.parents:
            if parent.exists() and parent.is_symlink():
                raise StateStoreError(
                    "symlink_escape",
                    f"state_root parent is a symlink: {parent}",
                    path=str(parent),
                )

    def ensure_writable(self) -> None:
        """Fail before model calls if no compliant state root can be written."""
        root = self.state_root
        try:
            self._validate_state_root(root)
            root.mkdir(parents=True, exist_ok=True)
            probe = root / f".write-probe-{os.getpid()}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except StateStoreError:
            raise
        except OSError as exc:
            raise StateStoreError(
                "no_writable_state_root",
                f"cannot write controlled state_root {root}: {exc}",
                path=str(root),
            ) from exc

    def _ensure_dir(self, path: Path) -> None:
        _check_no_symlink_components(path, stop=self.state_root)
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PersistenceError(f"cannot create directory {path}: {exc}", path=str(path)) from exc
        _check_no_symlink_components(path, stop=self.state_root)

    def workflow_store(self, workflow_id: str, *, create: bool = True) -> WorkflowStore:
        wid = validate_segment(workflow_id, "workflow_id")
        root = self.state_root / "workflows" / wid
        store = self._workflow_stores.get(wid)
        if store is None:
            if create:
                self._ensure_dir(root)
            else:
                # Read-only access must not create state directories as a side effect.
                _check_no_symlink_components(root, stop=self.state_root)
            store = WorkflowStore(root)
            self._workflow_stores[wid] = store
        elif create:
            self._ensure_dir(root)
        return store

    def workflow_dir(self, workflow_id: str) -> Path:
        wid = validate_segment(workflow_id, "workflow_id")
        return self.state_root / "workflows" / wid

    def protected_store(self, workflow_id: str) -> ProtectedStore:
        wid = validate_segment(workflow_id, "workflow_id")
        return ProtectedStore(
            self.state_root / "protected" / "deliberation" / wid, wid
        )

    def snapshot_store(self) -> SubagentSnapshotStore:
        root = self.state_root / "subagents"
        self._ensure_dir(root)
        return SubagentSnapshotStore(root)

    def agent_artifact_store(self, scope_id: str) -> AgentArtifactStore:
        sid = validate_segment(scope_id, "scope_id")
        root = self.state_root / "artifacts" / sid
        self._ensure_dir(root.parent)
        return AgentArtifactStore(root)

    def ledger_path(self) -> Path:
        return self.state_root / "ledger.jsonl"

    def trace_dir(self) -> Path:
        root = self.state_root / "traces"
        self._ensure_dir(root)
        return root

    def is_bound_workflow(self, workflow_id: str) -> bool:
        try:
            wid = validate_segment(workflow_id, "workflow_id")
        except ValueError:
            return True
        root = self.state_root / "workflows" / wid / "results"
        if root.is_dir():
            for name in ("delib.plan.txt", "delib.lease.txt", "delib.manifest.txt", "delib.report.txt"):
                if (root / name).exists():
                    return True
        protected = self.state_root / "protected" / "deliberation" / wid
        return protected.exists()

    def write_required(self, workflow_id: str, key: str, text: str) -> str:
        """Persist a required workflow artifact; raise PersistenceError on failure."""
        store = self.workflow_store(workflow_id)
        try:
            validate_segment(key, "result key")
            ref = store.ref(key)
            path = store.path_for(ref)
            _check_no_symlink_components(path, stop=self.state_root)
            path.parent.mkdir(parents=True, exist_ok=True)
            _check_no_symlink_components(path, stop=self.state_root)
            atomic_write(path, text)
            return ref
        except PersistenceError:
            raise
        except (OSError, ValueError, StateStoreError) as exc:
            raise PersistenceError(
                f"required artifact write failed for {workflow_id}/{key}: {exc}",
                key=key,
            ) from exc

    def write_required_json(self, workflow_id: str, key: str, value: Any) -> str:
        return self.write_required(
            workflow_id,
            key,
            json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2),
        )

    def write_optional(self, workflow_id: str, key: str, text: str) -> str | None:
        try:
            return self.write_required(workflow_id, key, text)
        except PersistenceError:
            return None

    def read_artifact(self, workflow_id: str, key: str) -> str | None:
        try:
            store = self.workflow_store(workflow_id, create=False)
            ref = store.ref(key)
            return store.path_for(ref).read_text(encoding="utf-8")
        except (OSError, ValueError, StateStoreError, PersistenceError):
            return None

    def read_artifact_json(self, workflow_id: str, key: str) -> Any:
        text = self.read_artifact(workflow_id, key)
        if text is None:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None

    def list_workflow_ids(self, *, workspace: Path | None = None) -> list[str]:
        root = self.state_root / "workflows"
        if not root.is_dir():
            return []
        ids: list[str] = []
        for entry in sorted(root.iterdir(), key=lambda item: item.name):
            if not entry.is_dir() or entry.is_symlink():
                continue
            try:
                validate_segment(entry.name, "workflow_id")
            except ValueError:
                continue
            if (entry / "results" / "delib.report.txt").exists() or (
                entry / "results" / "delib.lease.txt"
            ).exists() or (entry / "results" / "delib.manifest.txt").exists():
                ids.append(entry.name)
        return ids


__all__ = [
    "DEFAULT_STATE_DIRNAME",
    "PROTECTED_REF_PREFIX",
    "StateStoreError",
    "PersistenceError",
    "ProtectedStoreError",
    "ProtectedStore",
    "StateStoreFactory",
]
