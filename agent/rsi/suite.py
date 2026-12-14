"""Three-way evaluation suite manifests and frozen task-tree snapshots."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.rsi.errors import SuiteError
from agent.rsi.model import (
    GATE_SPLIT,
    SEALED_SPLIT,
    SPLITS,
    TRAIN_SPLIT,
    sha256_canonical,
)

SUITE_SCHEMA_VERSION = 1


def _collect_task_files(tasks_dir: Path, task_id: str) -> list[tuple[str, Path]]:
    task_dir = tasks_dir / task_id
    if task_dir.is_symlink():
        raise SuiteError(f"task directory must not be a symlink: {task_id}")
    if not task_dir.is_dir():
        raise SuiteError(f"task directory not found: {task_id}")
    files: list[tuple[str, Path]] = []
    stack: list[Path] = [task_dir]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda entry: entry.name)
        except OSError as exc:
            raise SuiteError(f"cannot read task directory {current}: {exc}") from exc
        for entry in entries:
            path = Path(entry.path)
            try:
                if entry.is_symlink():
                    raise SuiteError(f"symlink not allowed in task tree: {path}")
                if entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    try:
                        rel = path.relative_to(tasks_dir).as_posix()
                    except ValueError as exc:
                        raise SuiteError(
                            f"task tree path escapes tasks_dir: {path}"
                        ) from exc
                    files.append((rel, path))
            except OSError as exc:
                raise SuiteError(f"cannot inspect task tree path {path}: {exc}") from exc
    files.sort(key=lambda item: item[0])
    return files


def compute_task_tree_hash(tasks_dir: Path, task_ids: list[str] | tuple[str, ...]) -> str:
    digest = hashlib.sha256()
    for task_id in sorted(set(task_ids)):
        for rel, path in _collect_task_files(tasks_dir, task_id):
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise SuiteError(f"cannot read task file {path}: {exc}") from exc
            digest.update(rel.encode("utf-8"))
            digest.update(b"\0")
            digest.update(data)
            digest.update(b"\0")
    return digest.hexdigest()


def compute_suite_hash(
    *,
    name: str,
    splits: dict[str, tuple[str, ...]],
    task_tree_hash: str,
) -> str:
    payload: dict[str, Any] = {
        "schema_version": SUITE_SCHEMA_VERSION,
        "name": name,
        "splits": {key: sorted(splits[key]) for key in SPLITS},
        "task_tree_hash": task_tree_hash,
    }
    return sha256_canonical(payload)


@dataclass(frozen=True)
class RsiSuite:
    schema_version: int
    name: str
    manifest_path: Path
    tasks_dir: Path
    train: tuple[str, ...]
    gate: tuple[str, ...]
    sealed: tuple[str, ...]
    task_tree_hash: str
    suite_hash: str

    def split_map(self) -> dict[str, tuple[str, ...]]:
        return {
            TRAIN_SPLIT: self.train,
            GATE_SPLIT: self.gate,
            SEALED_SPLIT: self.sealed,
        }

    def task_ids(self, split: str) -> tuple[str, ...]:
        mapping = self.split_map()
        if split not in mapping:
            raise SuiteError(f"unknown split: {split!r}")
        return mapping[split]

    def task_id_set(self, split: str) -> set[str]:
        return set(self.task_ids(split))

    def all_task_ids(self) -> set[str]:
        return set(self.train) | set(self.gate) | set(self.sealed)

    def excluded_from_reflection_task_ids(self) -> set[str]:
        """Task ids from gate/sealed that must never appear in train experiences."""
        return set(self.gate) | set(self.sealed)

    def recompute_task_tree_hash(self) -> str:
        return compute_task_tree_hash(self.tasks_dir, sorted(self.all_task_ids()))

    def recompute_hash(self) -> str:
        return compute_suite_hash(
            name=self.name,
            splits=self.split_map(),
            task_tree_hash=self.recompute_task_tree_hash(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "name": self.name,
            "tasks_dir": str(self.tasks_dir),
            "splits": {
                key: list(self.task_ids(key)) for key in SPLITS
            },
            "task_tree_hash": self.task_tree_hash,
            "suite_hash": self.suite_hash,
        }


def _parse_split(raw: Any, name: str, path: Path) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise SuiteError(f"{path}: split {name!r} must be a non-empty list of task ids")
    ids: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise SuiteError(f"{path}: split {name!r} task ids must be non-empty strings")
        item = item.strip()
        if (
            item in {".", ".."}
            or "/" in item
            or "\\" in item
            or "\x00" in item
            or Path(item).is_absolute()
        ):
            raise SuiteError(
                f"{path}: split {name!r} task id {item!r} must be a simple directory name"
            )
        if item in ids:
            raise SuiteError(f"{path}: duplicate task id {item!r} in split {name!r}")
        ids.append(item)
    return tuple(ids)


def load_suite(manifest_path: str | Path) -> RsiSuite:
    path = Path(manifest_path).expanduser().resolve()
    if not path.is_file():
        raise SuiteError(f"suite manifest not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SuiteError(f"invalid suite manifest {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise SuiteError(f"{path}: suite manifest must be a JSON object")
    if payload.get("schema_version") != SUITE_SCHEMA_VERSION:
        raise SuiteError(
            f"{path}: unsupported suite schema_version {payload.get('schema_version')!r}"
        )
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SuiteError(f"{path}: suite name must be a non-empty string")
    raw_tasks_dir = payload.get("tasks_dir")
    if not isinstance(raw_tasks_dir, str) or not raw_tasks_dir.strip():
        raise SuiteError(f"{path}: tasks_dir must be a non-empty string")
    tasks_dir_candidate = Path(raw_tasks_dir).expanduser()
    if not tasks_dir_candidate.is_absolute():
        tasks_dir_candidate = path.parent / tasks_dir_candidate
    tasks_dir = tasks_dir_candidate.resolve()
    if not tasks_dir.is_dir():
        raise SuiteError(f"{path}: tasks_dir is not a directory: {tasks_dir}")
    raw_splits = payload.get("splits")
    if not isinstance(raw_splits, dict):
        raise SuiteError(f"{path}: splits must be an object")
    unknown = set(raw_splits) - set(SPLITS)
    if unknown:
        raise SuiteError(f"{path}: unknown split(s): {sorted(unknown)}")
    missing = set(SPLITS) - set(raw_splits)
    if missing:
        raise SuiteError(f"{path}: missing split(s): {sorted(missing)}")
    parsed = {
        split: _parse_split(raw_splits[split], split, path)
        for split in SPLITS
    }
    seen: dict[str, str] = {}
    for split in SPLITS:
        for task_id in parsed[split]:
            if task_id in seen:
                raise SuiteError(
                    f"{path}: task id {task_id!r} appears in both {seen[task_id]} and {split}"
                )
            seen[task_id] = split
    # Every referenced task must exist and its task.json id must match the directory name.
    for split in SPLITS:
        for task_id in parsed[split]:
            task_dir = tasks_dir / task_id
            try:
                resolved_task_dir = task_dir.resolve(strict=False)
                resolved_task_dir.relative_to(tasks_dir)
            except (OSError, ValueError) as exc:
                raise SuiteError(
                    f"{path}: task id {task_id!r} escapes tasks_dir"
                ) from exc
            if task_dir.is_symlink() or not task_dir.is_dir():
                raise SuiteError(f"{path}: task directory missing for {task_id!r}")
            task_json = task_dir / "task.json"
            if not task_json.is_file():
                raise SuiteError(f"{path}: task.json missing for {task_id!r}")
            try:
                task_payload = json.loads(task_json.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise SuiteError(
                    f"{path}: invalid task.json for {task_id!r}: {exc}"
                ) from exc
            if not isinstance(task_payload, dict):
                raise SuiteError(f"{path}: task.json for {task_id!r} must be an object")
            if task_payload.get("id") != task_id:
                raise SuiteError(
                    f"{path}: task.json id {task_payload.get('id')!r} does not match "
                    f"directory name {task_id!r}"
                )
    task_tree_hash = compute_task_tree_hash(tasks_dir, sorted(seen))
    suite_hash = compute_suite_hash(
        name=name.strip(),
        splits=parsed,
        task_tree_hash=task_tree_hash,
    )
    return RsiSuite(
        schema_version=SUITE_SCHEMA_VERSION,
        name=name.strip(),
        manifest_path=path,
        tasks_dir=tasks_dir,
        train=parsed[TRAIN_SPLIT],
        gate=parsed[GATE_SPLIT],
        sealed=parsed[SEALED_SPLIT],
        task_tree_hash=task_tree_hash,
        suite_hash=suite_hash,
    )
