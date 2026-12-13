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


@dataclass(slots=True)
class _SaliencyNotificationReservation:
    notification: SaliencyTerminalNotification
    staged: bool = False


class PostCommandSaliencyNotificationBoundary:
    """Commit typed saliency delivery atomically at the outer command exit."""

    def __init__(
        self,
        deliver: Callable[[SaliencyTerminalNotification], object],
    ) -> None:
        self._delivery = SaliencyDelivery(deliver, delivered=-1)
        self._committed_generation = -1
        self._reservations: dict[int, _SaliencyNotificationReservation] = {}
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
            try:
                self._enqueue_deliveries(pending)
            except BaseException:
                self._rollback_staged_deliveries(pending)
                raise

    def reserve(self, notification: SaliencyTerminalNotification) -> bool:
        """Acquire temporary ownership without committing delivery."""
        if not isinstance(notification, SaliencyTerminalNotification):
            raise TypeError("saliency terminal notification is invalid")
        generation = notification.status.generation
        with self._delivery.lock:
            if generation <= self._committed_generation:
                return False
            if self._reservations and generation <= max(self._reservations):
                return False
            self._reservations[generation] = _SaliencyNotificationReservation(
                notification
            )
        return True

    def release(self, notification: SaliencyTerminalNotification) -> bool:
        """Roll back one exact uncommitted reservation so it can be retried."""
        if not isinstance(notification, SaliencyTerminalNotification):
            raise TypeError("saliency terminal notification is invalid")
        generation = notification.status.generation
        with self._delivery.lock:
            reservation = self._reservations.get(generation)
            if reservation is None or reservation.notification != notification:
                return False
            self._reservations.pop(generation)
        return True

    def publish_reserved(self, notification: SaliencyTerminalNotification) -> bool:
        """Stage a reservation, committing only after a durable queue handoff."""
        if not isinstance(notification, SaliencyTerminalNotification):
            raise TypeError("saliency terminal notification is invalid")
        generation = notification.status.generation
        pending = self._pending.get()
        if pending is not None:
            with self._delivery.lock:
                reservation = self._reservations.get(generation)
                if reservation is None or reservation.notification != notification:
                    raise RuntimeError(
                        "saliency terminal notification was not reserved"
                    )
                if generation <= self._committed_generation:
                    self._reservations.pop(generation)
                    return False
                if reservation.staged:
                    raise RuntimeError(
                        "saliency terminal notification is already staged"
                    )
                reservation.staged = True
                try:
                    pending.append(notification)
                except BaseException:
                    reservation.staged = False
                    raise
            return True

        committed = self._enqueue_deliveries((notification,))
        return generation in committed

    def _enqueue_deliveries(
        self,
        notifications: Iterable[SaliencyTerminalNotification],
    ) -> frozenset[int]:
        """Commit a complete queue handoff before advancing the ledger."""
        batch = tuple(notifications)
        if not batch:
            return frozenset()

        with self._delivery.lock:
            accepted: dict[int, SaliencyTerminalNotification] = {}
            committed_generation = self._committed_generation
            for notification in batch:
                generation = notification.status.generation
                reservation = self._reservations.get(generation)
                if reservation is None or reservation.notification != notification:
                    raise RuntimeError(
                        "saliency terminal notification was not reserved"
                    )
                if generation <= committed_generation:
                    continue
                accepted[generation] = notification
                committed_generation = generation

            accepted_generations = frozenset(accepted)
            self._delivery.enqueue_locked(accepted)
            for notification in batch:
                self._reservations.pop(notification.status.generation)
            self._committed_generation = committed_generation

        self._delivery.resume()
        return accepted_generations

    def _rollback_staged_deliveries(
        self,
        notifications: Iterable[SaliencyTerminalNotification],
    ) -> None:
        """Release an uncommitted capture batch after queue handoff failure."""
        with self._delivery.lock:
            for notification in notifications:
                generation = notification.status.generation
                reservation = self._reservations.get(generation)
                if (
                    reservation is not None
                    and reservation.notification == notification
                    and reservation.staged
                ):
                    self._reservations.pop(generation)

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
