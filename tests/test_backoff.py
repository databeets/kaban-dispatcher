"""Retry delays."""

from kaban_dispatcher.backoff import Backoff


def test_defaults() -> None:
    backoff = Backoff(1, 30)
    assert [backoff.next() for _ in range(7)] == [1, 2, 4, 8, 16, 30, 30]


def test_short_and_reset() -> None:
    backoff = Backoff(0.5, 2)
    assert [backoff.next() for _ in range(4)] == [0.5, 1, 2, 2]
    backoff.reset()
    assert backoff.next() == 0.5
