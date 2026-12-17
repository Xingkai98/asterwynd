"""Session-level in-memory FIFO queue for follow-up user messages.

S0 seam (Super-agent roadmap #339/#340): messages arriving while a Web
session already has an active run are queued instead of being dropped or
rejected, then drained one by one under the session run lock.

The queue has a hard total-length upper bound of ``max_size + 1``:

- normal follow-ups are admitted while ``len(queue) < max_size``;
- the lock-free ``run_session`` caller's own message may be admitted with
  ``capacity_exempt=True`` while ``len(queue) < max_size + 1``.

Capacity is computed from the total number of waiting entries only; there is
no exemption counter to convert, so repeated cancellations can never grow the
queue past ``max_size + 1``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class PendingUserMessage:
    """A normalized user message waiting in the session follow-up queue."""

    content: str
    images: tuple[dict, ...] = ()


class FollowupQueue:
    """Bounded in-memory FIFO queue (bound: ``max_size + 1`` entries)."""

    def __init__(self, max_size: int) -> None:
        if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 1:
            raise ValueError("followup queue max_size must be a positive integer")
        self._max_size = max_size
        self._items: deque[PendingUserMessage] = deque()

    @property
    def max_size(self) -> int:
        return self._max_size

    def __len__(self) -> int:
        return len(self._items)

    def enqueue(
        self,
        message: PendingUserMessage,
        *,
        capacity_exempt: bool = False,
    ) -> bool:
        """Append ``message`` when capacity allows; return False if full.

        A rejected enqueue leaves the queue untouched. ``capacity_exempt`` is
        reserved for the lock-free ``run_session`` caller's own message and
        may use the single extra slot (hard bound ``max_size + 1``).
        """
        limit = self._max_size + 1 if capacity_exempt else self._max_size
        if len(self._items) >= limit:
            return False
        self._items.append(message)
        return True

    def popleft(self) -> PendingUserMessage | None:
        if not self._items:
            return None
        return self._items.popleft()

    def clear(self) -> None:
        self._items.clear()
