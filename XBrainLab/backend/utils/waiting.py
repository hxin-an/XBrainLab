"""Monotonic wait budgets shared by training and application workers."""

from __future__ import annotations

from _thread import LockType, RLock
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Condition
from time import monotonic


def wait_budget(timeout: float | None) -> Callable[[], float | None]:
    """Give successive lock, condition, event and join calls a single deadline."""
    if timeout is None:
        return lambda: None
    deadline = monotonic() + max(0.0, timeout)
    return lambda: max(0.0, deadline - monotonic())


@contextmanager
def try_lock(
    lock: LockType | RLock | Condition, timeout: float | None = 0
) -> Iterator[bool]:
    """A zero-time poll never queues behind a busy owner."""
    acquired = (
        lock.acquire() if timeout is None else lock.acquire(timeout=max(0.0, timeout))
    )
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()
