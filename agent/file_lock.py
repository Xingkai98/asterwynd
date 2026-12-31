"""Cross-process file lock + append-only JSONL sequence allocator.

Used by the cost ledger and workflow event log (issue #339 不可逆点 #2): one
process-local/asyncio queue is not enough when a CLI run and a Web server share
the same on-disk JSONL file.  Every append takes an exclusive advisory lock on
a sibling ``*.lock`` file and allocates the next ``seq`` by tail-reading the
existing file under that lock, so concurrent actors never reuse a sequence
number or interleave partial lines.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]


@contextmanager
def exclusive_file_lock(lock_path: str | Path) -> Iterator[None]:
    """Hold an exclusive inter-process lock on ``lock_path`` for the block."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover - Windows
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            handle.close()


def _seq_from_line(line: bytes, *, field: str) -> int | None:
    """Return a positive ``int`` seq from one JSON line.

    Missing/non-positive/legacy seq is reported as ``None`` so the tail scanner
    keeps walking backwards over legacy lines instead of treating the last
    legacy line as seq 0 and restarting numbering at 1 (which would collide
    with earlier sequenced records).
    """
    stripped = line.strip()
    if not stripped:
        return None
    try:
        doc = json.loads(stripped.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(doc, dict):
        return None
    value = doc.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value <= 0:
        return None
    return value


def last_jsonl_seq(path: str | Path, *, field: str = "seq") -> int:
    """Read the last complete JSONL record's ``seq`` (tail read, call under lock).

    A missing/empty file (or a file with only legacy lines without ``seq``)
    returns 0.  Trailing legacy lines without ``seq`` are skipped while scanning
    backwards so the last positively sequenced record still governs the next
    allocation; new appends always carry ``seq``.
    """
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        return 0
    if size <= 0:
        return 0
    chunk_size = 64 * 1024
    offset = size
    buffer = b""
    with p.open("rb") as handle:
        while offset > 0:
            step = min(chunk_size, offset)
            offset -= step
            handle.seek(offset)
            buffer = handle.read(step) + buffer
            lines = buffer.split(b"\n")
            # When we did not reach the file start, the first piece can be a
            # partial line; ignore it until we have the full prefix.
            candidates = lines if offset == 0 else lines[1:]
            for raw in reversed(candidates):
                if not raw.strip():
                    continue
                seq = _seq_from_line(raw, field=field)
                if seq is not None:
                    return seq
            if len(buffer) > 4 * 1024 * 1024:
                # Pathological line length: fail closed to 0 rather than read
                # an unbounded file into memory.
                return 0
    return 0


def append_jsonl_with_seq(
    path: str | Path,
    record: dict,
    *,
    seq_field: str = "seq",
    lock_path: str | Path | None = None,
) -> dict:
    """Append ``record`` (allocating ``seq`` under lock) and return the written dict."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lock = Path(lock_path) if lock_path is not None else p.with_name(p.name + ".lock")
    with exclusive_file_lock(lock):
        payload = dict(record)
        if seq_field not in payload or payload.get(seq_field) is None:
            payload[seq_field] = last_jsonl_seq(p, field=seq_field) + 1
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with p.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
    return payload
