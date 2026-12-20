"""Application-owned terminal notification delivery for saliency commands."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from XBrainLab.backend.training.lifecycle import (
    SaliencyDelivery,
    SaliencyTerminalDeliveryState,
)
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyStatus,
    TrainingLifecycleEvent,
)


@dataclass(frozen=True, slots=True)
class SaliencyTerminalNotification:
    """One committed terminal publication delivered after command locks."""

    status: PostTrainingSaliencyStatus
    analysis_event: TrainingLifecycleEvent
    visualization_batch_generation: int | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.status, PostTrainingSaliencyStatus)
            or not self.status.phase.terminal
        ):
            raise TypeError("saliency terminal notification status is invalid")
        if not isinstance(self.analysis_event, TrainingLifecycleEvent):
            raise TypeError("saliency terminal analysis event is invalid")
        if self.visualization_batch_generation is not None and (
            isinstance(self.visualization_batch_generation, bool)
            or not isinstance(self.visualization_batch_generation, int)
            or self.visualization_batch_generation < 1
        ):
            raise TypeError("saliency visualization batch generation is invalid")


class PostCommandSaliencyNotificationBoundary:
    """Commit typed saliency delivery atomically at the outer command exit."""

    def __init__(
        self,
        deliver: Callable[[SaliencyTerminalNotification], object],
    ) -> None:
        self._delivery = SaliencyDelivery(deliver, delivered=-1)
        self._committed_generation = -1
        self._reservations: dict[int, SaliencyTerminalNotification] = {}
        self._pending: ContextVar[list[SaliencyTerminalNotification] | None] = (
            ContextVar(
                f"xbrainlab_saliency_notifications_{id(self)}",
                default=None,
            )
        )

    @contextmanager
    def capture(self) -> Iterator[None]:
        """Stage nested notifications and commit one failure-atomic queue batch."""
        pending = self._pending.get()
        if pending is not None:
            yield
            return

        pending = []
        token = self._pending.set(pending)
        try:
            yield
        finally:
            self._pending.reset(token)
            self._commit(pending)

    def stage(self, notification: SaliencyTerminalNotification) -> bool:
        """Claim a generation until the outer command hands it to the queue."""
        if not isinstance(notification, SaliencyTerminalNotification):
            raise TypeError("saliency terminal notification is invalid")
        generation = notification.status.generation
        pending = self._pending.get()
        batch = [] if pending is None else pending
        with self._delivery.lock:
            if generation <= self._committed_generation or (
                self._reservations and generation <= max(self._reservations)
            ):
                return False
            batch.append(notification)
            self._reservations[generation] = notification
        if pending is None:
            self._commit(batch)
        return True

    def _commit(self, batch: list[SaliencyTerminalNotification]) -> None:
        if not batch:
            return
        with self._delivery.lock:
            try:
                self._enqueue_deliveries(batch)
            finally:
                for item in batch:
                    generation = item.status.generation
                    if self._reservations.get(generation) is item:
                        del self._reservations[generation]
        self._delivery.resume()

    def _enqueue_deliveries(
        self, notifications: Iterable[SaliencyTerminalNotification]
    ) -> None:
        """Commit under the queue lock, excluding generations overtaken elsewhere."""
        accepted: dict[int, SaliencyTerminalNotification] = {}
        for item in notifications:
            generation = item.status.generation
            if self._reservations.get(generation) is not item:
                raise RuntimeError("saliency terminal notification was not reserved")
            if generation > self._committed_generation:
                accepted[generation] = item
        self._delivery.enqueue_locked(accepted)
        if accepted:
            self._committed_generation = max(accepted)

    def retry_pending(self) -> None:
        self._delivery.resume()

    def has_delivered_generation(self, generation: int) -> bool:
        with self._delivery.lock:
            return generation <= self._delivery.delivered

    def delivery_state(self) -> SaliencyTerminalDeliveryState:
        return self._delivery.state()

    def wait_for_idle(self, timeout: float | None = None) -> bool:
        return self._delivery.idle.wait(timeout)

    def discard_pending(self) -> None:
        """Abandon all undelivered work during permanent application close."""
        with self._delivery.lock:
            self._delivery.discard_locked()
            self._reservations.clear()
