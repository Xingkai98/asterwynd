"""File fingerprints shared by fs trigger snapshots and self-write registry."""
from __future__ import annotations

import hashlib
from pathlib import Path


def sha256_file(path: Path, *, chunk_size: int = 65536) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def file_fingerprint(path: Path) -> dict:
    """Return ``{size, mtime_ns, sha256}`` for an existing regular file."""
    stat = path.stat()
    return {
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
        "sha256": sha256_file(path),
    }


def fingerprint_changed(previous: dict | None, current: dict | None) -> bool:
    if previous is None or current is None:
        return previous is not current
    return any(
        previous.get(key) != current.get(key)
        for key in ("size", "mtime_ns", "sha256")
    )


def self_write_fingerprint_matches(stored: dict | None, current: dict | None) -> bool:
    """Compare content identity for self-write suppression.

    mtime is recorded for evidence but not part of the match: a metadata-only
    touch of a file written by the agent must not re-trigger it.
    """
    if not stored or not current:
        return False
    return (
        stored.get("sha256") == current.get("sha256")
        and int(stored.get("size", -1)) == int(current.get("size", -2))
    )
