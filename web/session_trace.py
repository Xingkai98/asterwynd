"""Web run trace persistence (change supervisor-s0-seams).

Each Web session run gets its own ``TraceRecorder`` identity (``session_id`` +
fresh ``run_id``). On terminal state (normal completion, error, cancellation)
the trace is atomically written to::

    <workspace_root>/.asterwynd/traces/<run_id>.json

Failure to persist a trace is isolated: it only logs a warning and never
affects the run's live events, ``last_turn`` or session persistence.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from agent.trace_recorder import TraceRecorder, bound_text

logger = logging.getLogger("asterwynd.web.session_trace")

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _is_windows_reserved_name(run_id: str) -> bool:
    stem = run_id.split(".", 1)[0].upper()
    return stem in _WINDOWS_RESERVED_NAMES


def run_trace_path(
    workspace_root: Path | str | None,
    run_id: str,
) -> Path:
    """Resolve ``<workspace>/.asterwynd/traces/<run_id>.json`` safely.

    The returned path is anchored to the resolved workspace root: both the
    ``.asterwynd/traces`` directory and the target file must stay inside it
    (rejecting symlink/junction escapes and Windows reserved device names).
    """
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"invalid run_id for trace: {run_id!r}")
    if _is_windows_reserved_name(run_id):
        raise ValueError(f"reserved run_id for trace: {run_id!r}")

    base = Path(workspace_root if workspace_root is not None else Path.cwd()).resolve()
    traces_dir = (base / ".asterwynd" / "traces").resolve()
    try:
        traces_dir.relative_to(base)
    except ValueError as exc:
        raise ValueError("trace directory escapes workspace root") from exc

    target = (traces_dir / f"{run_id}.json").resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError("trace path escapes workspace root") from exc
    if target.parent != traces_dir:
        raise ValueError("trace path escapes traces directory")
    return target


def _atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8", errors="replace")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(text)
            fh.flush()
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            logger.debug("failed to remove trace temp file %s", tmp_path, exc_info=True)
        raise


class WebRunTrace:
    """Per-run trace wrapper for a Web session run."""

    def __init__(
        self,
        *,
        workspace_root: Path | str | None,
        session_id: str,
        run_id: str,
        mode: str,
        user_message: str,
        image_count: int = 0,
    ) -> None:
        self._workspace_root = workspace_root
        self._run_id = run_id
        self._mode = mode
        self._user_message = user_message or ""
        self._image_count = int(image_count)
        self._trace = TraceRecorder(
            task_id=session_id,
            mode=mode,
            session_id=session_id,
            run_id=run_id,
        )
        self._finalized = False

    @property
    def trace_recorder(self) -> TraceRecorder:
        return self._trace

    @property
    def finalized(self) -> bool:
        return self._finalized

    def _has_step(self, step_type: str) -> bool:
        return any(step.type == step_type for step in self._trace.steps)

    def _ensure_user_step(self) -> None:
        if not self._has_step("user_message"):
            self._trace.record_user_message(self._user_message, self._image_count)

    def record_resume_header(self) -> None:
        """Record trace chain header for resume runs (no live run_started event)."""
        if not self._has_step("run_started"):
            self._trace.record_run_started(self._mode)
        self._ensure_user_step()

    def on_loop_event(self, event_type: str, data: dict[str, Any]) -> None:
        if event_type == "run_started":
            self._ensure_user_step()

    def _ensure_header_steps(self) -> None:
        if not self._has_step("run_started"):
            self._trace.record_run_started(self._mode)
        if not self._has_step("user_message"):
            self._trace.record_user_message(self._user_message, self._image_count)
        steps = self._trace.steps
        run_steps = [step for step in steps if step.type == "run_started"]
        user_steps = [step for step in steps if step.type == "user_message"]
        rest = [
            step for step in steps
            if step.type not in {"run_started", "user_message"}
        ]
        if not run_steps or not user_steps:
            return
        # Keep exactly one canonical header pair at the head of the chain.
        self._trace.steps = [run_steps[0], user_steps[0], *rest]
        for index, step in enumerate(self._trace.steps, 1):
            step.step = index

    def finalize(self, status: str, content: str = "") -> bool:
        """Append ``completion`` and atomically persist the trace.

        Idempotent (first call wins) and never raises. Returns True only when
        this call actually persisted the file.
        """
        if self._finalized:
            return False
        self._finalized = True
        try:
            self._ensure_header_steps()
            text = content or ""
            if text and not self._trace.full_trace:
                text = bound_text(text)
            self._trace.record_completion(status, text)
            target = run_trace_path(self._workspace_root, self._run_id)
            _atomic_write_text(target, self._trace.to_json() + "\n")
            return True
        except Exception:  # noqa: BLE001 - trace persistence must never affect a run
            logger.warning(
                "Failed to persist Web run trace run_id=%s",
                self._run_id,
                exc_info=True,
            )
            return False
