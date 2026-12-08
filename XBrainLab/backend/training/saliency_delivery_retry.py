"""Delayed observer redelivery shared by the two saliency notification queues."""

from __future__ import annotations

from collections.abc import Callable
from threading import Event, Lock, Thread, Timer, current_thread

from ..utils.logger import logger

RETRY_DELAY = 0.05


class SaliencyDeliveryRetry:
    """Schedule one wakeup under the owning queue's lock and idle signal."""

    def __init__(
        self,
        lock: Lock,
        idle: Event,
        pending: Callable[[], bool],
        resume: Callable[[Thread], None],
    ) -> None:
        self._lock = lock
        self._idle = idle
        self._pending = pending
        self._resume = resume
        self._timer: Timer | None = None
        self._fallback: Thread | None = None
        self.unavailable = False

    @property
    def active(self) -> bool:
        """Called under the queue lock, including when reading delivery state."""
        return self._timer is not None or self._fallback is not None

    def schedule(self) -> None:
        """Try a timer, then a sleeping worker if the timer cannot be started."""
        for use_timer in (True, False):
            worker = None
            try:
                with self._lock:
                    if not self._pending():
                        self.unavailable = False
                        self._idle.set()
                        return
                    if self.active:
                        return
                    if use_timer:
                        worker = Timer(RETRY_DELAY, self._wake)
                        worker.daemon = True
                        self._timer = worker
                    else:
                        worker = Thread(
                            target=self._wait_then_wake,
                            name="xbrainlab-saliency-delivery-retry",
                            daemon=True,
                        )
                        self._fallback = worker
                worker.start()
            except Exception:
                with self._lock:
                    if worker is self._timer:
                        self._timer = None
                    if worker is self._fallback:
                        self._fallback = None
                    if not use_timer and self._pending() and not self.active:
                        self.unavailable = True
                        self._idle.clear()
                logger.exception("Could not schedule delayed saliency delivery")
            else:
                return

    def _wait_then_wake(self) -> None:
        self._idle.wait(RETRY_DELAY)
        self._wake()

    def _wake(self) -> None:
        self._resume(current_thread())

    def claim_locked(self, worker: Thread) -> bool:
        """Transfer the wakeup to the drainer under the same queue lock."""
        if worker is self._timer:
            self._timer = None
        elif worker is self._fallback:
            self._fallback = None
        else:
            return False  # This queue discarded the wakeup.
        return True

    def discard_locked(self) -> None:
        """Release pending wakeups when the queue is discarded under its lock."""
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        self._fallback = None
        self.unavailable = False
