"""Filesystem read-only trigger source (S3): snapshot diff + self-write suppression."""
from __future__ import annotations

import fnmatch
import logging
import os
import stat
from pathlib import Path

from agent.triggers.fingerprint import file_fingerprint, fingerprint_changed
from agent.triggers.models import TriggerEvent
from agent.triggers.sources.base import TriggerSource

logger = logging.getLogger("asterwynd.triggers.fs")

DEFAULT_FS_IGNORE_PATTERNS = (
    ".git",
    ".git/**",
    ".asterwynd",
    ".asterwynd/**",
    "__pycache__",
    "**/__pycache__/**",
    "*.pyc",
    ".venv",
    ".venv/**",
    "venv",
    "venv/**",
    "node_modules",
    "node_modules/**",
    "**/node_modules/**",
    ".pytest_cache",
    ".pytest_cache/**",
    ".mypy_cache",
    ".mypy_cache/**",
    ".ruff_cache",
    ".ruff_cache/**",
)


def _is_ignored(relative_path: str, name: str, patterns: tuple[str, ...]) -> bool:
    rel = relative_path.strip("/")
    for pattern in patterns:
        pat = str(pattern).strip().strip("/")
        if not pat:
            continue
        if "/" not in pat:
            if any(fnmatch.fnmatch(part, pat) for part in rel.split("/")):
                return True
            if fnmatch.fnmatch(name, pat):
                return True
            continue
        if pat.endswith("/**"):
            base = pat[:-3]
            if rel == base or rel.startswith(base + "/"):
                return True
        if fnmatch.fnmatch(rel, pat):
            return True
        if pat.startswith("**/") and fnmatch.fnmatch(rel, pat[3:]):
            return True
    return False


class FsTriggerSource(TriggerSource):
    kind = "fs"
    read_only = True
    implemented = True

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if not self.config.paths:
            raise ValueError("fs source requires at least one watch path")
        self._patterns = tuple(DEFAULT_FS_IGNORE_PATTERNS) + tuple(
            self.config.ignore_patterns
        )
        self._roots: list[tuple[Path, Path]] = []
        for raw in self.config.paths:
            watch = (self.workspace_root / raw).resolve()
            try:
                watch.relative_to(self.workspace_root)
            except ValueError as exc:
                raise ValueError(
                    f"fs watch path escapes workspace: {raw!r}"
                ) from exc
            # Keep the unresolved configured path too, to skip symlink roots.
            original = self.workspace_root / raw
            self._roots.append((original, watch))

    def _watch_rel(self, resolved: Path) -> str:
        try:
            return resolved.relative_to(self.workspace_root).as_posix()
        except ValueError:
            return "."

    @staticmethod
    def _is_under_watch_root(rel: str, errored_roots: set[str]) -> bool:
        for root in errored_roots:
            if root in ("", "."):
                return True
            normalized = root.rstrip("/")
            if rel == normalized or rel.startswith(normalized + "/"):
                return True
        return False

    def _iter_files(self, errored_files: set[str], errored_roots: set[str]):
        for original, resolved in self._roots:
            if original.is_symlink():
                continue
            watch_rel = self._watch_rel(resolved)
            try:
                root_stat = resolved.stat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.debug("fs root stat failed %s: %s", resolved, exc)
                errored_roots.add(watch_rel)
                continue
            if stat.S_ISREG(root_stat.st_mode):
                try:
                    rel = resolved.relative_to(self.workspace_root).as_posix()
                except ValueError:
                    continue
                if not _is_ignored(rel, resolved.name, self._patterns):
                    yield rel, resolved
                continue
            if not stat.S_ISDIR(root_stat.st_mode):
                continue
            walk_errors = False

            def _on_walk_error(exc: OSError) -> None:
                nonlocal walk_errors
                walk_errors = True
                logger.debug("fs walk error %s: %s", resolved, exc)

            for dirpath, dirnames, filenames in os.walk(
                resolved, onerror=_on_walk_error, followlinks=False
            ):
                current = Path(dirpath)
                kept_dirs: list[str] = []
                for dirname in sorted(dirnames):
                    candidate = current / dirname
                    try:
                        if candidate.is_symlink():
                            continue
                        rel_dir = candidate.relative_to(
                            self.workspace_root
                        ).as_posix()
                    except (OSError, ValueError):
                        continue
                    if _is_ignored(rel_dir, dirname, self._patterns):
                        continue
                    kept_dirs.append(dirname)
                dirnames[:] = kept_dirs
                for filename in sorted(filenames):
                    candidate = current / filename
                    try:
                        if candidate.is_symlink():
                            continue
                        rel = candidate.relative_to(self.workspace_root).as_posix()
                    except (OSError, ValueError):
                        continue
                    if _is_ignored(rel, filename, self._patterns):
                        continue
                    yield rel, candidate
            if walk_errors:
                errored_roots.add(watch_rel)

    def _scan(self) -> tuple[dict[str, dict], set[str], set[str]]:
        files: dict[str, dict] = {}
        errored_files: set[str] = set()
        errored_roots: set[str] = set()
        for rel, path in self._iter_files(errored_files, errored_roots):
            try:
                files[rel] = file_fingerprint(path)
            except OSError as exc:
                # A transient stat/read error must not look like a delete; the
                # poll loop preserves the previous fingerprint for these paths.
                logger.debug("fs scan skipped %s: %s", rel, exc)
                errored_files.add(rel)
        return dict(sorted(files.items())), errored_files, errored_roots

    def _self_write_event(
        self,
        *,
        op: str,
        rel: str,
        fingerprint: dict,
        matched: dict,
        now: float,
        change_seq: int,
    ) -> TriggerEvent:
        actor_run_id = matched.get("actor_run_id")
        return TriggerEvent(
            source="fs",
            source_id=self.source_id,
            event_type="fs_self_write",
            dedupe_key=(
                f"self-write:{op}:{rel}:"
                f"{str(fingerprint.get('sha256') or '')[:16]}:seq{change_seq}"
            ),
            text="",
            bot_id=self.bot_id,
            thread_id=self.thread_id,
            actor_run_id=actor_run_id,
            evidence={
                "read_only_source": True,
                "source_id": self.source_id,
                "op": op,
                "path": rel,
                "change_seq": change_seq,
                "fingerprint": fingerprint,
                "self_write": matched,
                "tool": matched.get("tool", ""),
                "actor_run_id": actor_run_id,
                "recorded_at": matched.get("recorded_at"),
            },
            suppressed=True,
            suppression_reason="self_write",
            created_at=now,
        )

    def poll(self, now: float) -> list[TriggerEvent]:
        timestamp = float(now)
        current, errored_files, errored_roots = self._scan()
        state = self.state_store.read_source_state(self.source_id)
        if not state.get("initialized"):
            # Baseline snapshot: drop any stale self-write markers matching
            # files already present at baseline init (they are ignored, not
            # suppressed-events), then persist the baseline.
            if self.self_writes is not None:
                for rel, fingerprint in current.items():
                    self.self_writes.consume_if_match(rel, fingerprint)
            self.state_store.save_source_state(
                self.source_id,
                {"initialized": True, "files": current, "seq": 0},
            )
            return []
        previous = state.get("files")
        if not isinstance(previous, dict):
            previous = {}
        # Preserve previous fingerprints for paths we could not scan/read this
        # round so a transient OSError never masquerades as deleted+created.
        for rel, old_fingerprint in previous.items():
            if rel in errored_files or self._is_under_watch_root(
                rel, errored_roots
            ):
                current[rel] = old_fingerprint
        current = dict(sorted(current.items()))
        change_seq = int(state.get("seq") or 0)
        events: list[TriggerEvent] = []
        changed = False
        for rel in sorted(set(previous) | set(current)):
            old = previous.get(rel)
            new = current.get(rel)
            if old is None and new is not None:
                op, fingerprint = "created", new
            elif old is not None and new is None:
                op, fingerprint = "deleted", old
            elif fingerprint_changed(old, new):
                op, fingerprint = "modified", new
            else:
                continue
            changed = True
            change_seq += 1
            if (
                op in ("created", "modified")
                and self.self_writes is not None
                and new is not None
            ):
                matched = self.self_writes.consume_if_match(rel, new)
                if matched is not None:
                    events.append(
                        self._self_write_event(
                            op=op,
                            rel=rel,
                            fingerprint=new,
                            matched=matched,
                            now=timestamp,
                            change_seq=change_seq,
                        )
                    )
                    continue
            digest = str((fingerprint or {}).get("sha256") or "")[:16]
            context = {
                "source": "fs",
                "source_id": self.source_id,
                "event_type": "fs_change",
                "op": op,
                "path": rel,
                "relpath": rel,
                "sha256": digest,
                "size": int((fingerprint or {}).get("size", 0)),
            }
            default_text = (
                f"[trigger:fs/{self.source_id}] {op} {rel}"
                + (f" (sha256={digest})" if digest else "")
            )
            text = self.render_text(context, default_text)
            events.append(
                TriggerEvent(
                    source="fs",
                    source_id=self.source_id,
                    event_type="fs_change",
                    dedupe_key=(
                        f"{op}:{rel}:{digest or 'deleted'}:seq{change_seq}"
                    ),
                    text=text,
                    bot_id=self.bot_id,
                    thread_id=self.thread_id,
                    evidence={
                        "read_only_source": True,
                        "source_id": self.source_id,
                        "op": op,
                        "path": rel,
                        "change_seq": change_seq,
                        "fingerprint": fingerprint,
                        "previous_fingerprint": old,
                        "watched_paths": list(self.config.paths),
                    },
                    created_at=timestamp,
                )
            )
        if changed:
            self.state_store.save_source_state(
                self.source_id,
                {"initialized": True, "files": current, "seq": change_seq},
            )
        return events
