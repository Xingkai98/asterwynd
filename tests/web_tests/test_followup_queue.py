"""Unit tests for the session-level follow-up message queue (S0)."""

import pytest

from web.followup_queue import FollowupQueue, PendingUserMessage


def _msg(text: str) -> PendingUserMessage:
    return PendingUserMessage(content=text)


def test_fifo_order_and_len():
    q = FollowupQueue(3)
    assert q.max_size == 3
    assert len(q) == 0
    assert q.enqueue(_msg("a")) is True
    assert q.enqueue(_msg("b")) is True
    assert len(q) == 2
    assert q.popleft().content == "a"
    assert q.popleft().content == "b"
    assert q.popleft() is None
    assert len(q) == 0


def test_normal_enqueue_rejects_at_max_without_touching_queue():
    q = FollowupQueue(2)
    assert q.enqueue(_msg("a")) is True
    assert q.enqueue(_msg("b")) is True
    assert q.enqueue(_msg("c")) is False
    assert len(q) == 2
    assert q.popleft().content == "a"
    assert q.popleft().content == "b"


def test_capacity_exempt_uses_single_extra_slot_and_hard_bound():
    q = FollowupQueue(1)
    assert q.enqueue(_msg("followup")) is True
    assert q.enqueue(_msg("second-normal")) is False
    assert q.enqueue(_msg("current"), capacity_exempt=True) is True
    assert len(q) == 2  # max_size + 1 hard bound
    assert q.enqueue(_msg("beyond"), capacity_exempt=True) is False
    assert q.popleft().content == "followup"
    assert q.popleft().content == "current"


def test_capacity_exempt_allowed_when_empty():
    q = FollowupQueue(1)
    assert q.enqueue(_msg("current"), capacity_exempt=True) is True
    assert len(q) == 1
    assert q.popleft().content == "current"


def test_clear_removes_all_entries_including_exempt():
    q = FollowupQueue(2)
    q.enqueue(_msg("a"))
    q.enqueue(_msg("b"), capacity_exempt=True)
    q.clear()
    assert len(q) == 0
    assert q.popleft() is None


@pytest.mark.parametrize("bad", [0, -1, True, False, "2", 1.5])
def test_invalid_max_size_rejected(bad):
    with pytest.raises(ValueError):
        FollowupQueue(bad)
