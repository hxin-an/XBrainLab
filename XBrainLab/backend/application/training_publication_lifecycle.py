"""Delivery ownership for training and post-training terminal publications."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import Enum
from threading import Condition, Thread

from XBrainLab.backend.training.state import (
    PostTrainingSaliencyStatus,
    TrainingLifecycleEvent,
    TrainingRunIdentity,
)
from XBrainLab.backend.utils.logger import logger

from .post_training_saliency import (
    PostCommandSaliencyNotificationBoundary,
    SaliencyTerminalDeliveryState,
    SaliencyTerminalNotification,
)

_TrainingTerminalKey = TrainingRunIdentity | int
_TRAINING_TERMINAL_ATTEMPTS_PER_DRAIN = 2
_TRAINING_TERMINAL_RETRY_INITIAL_SECONDS = 0.05
_TRAINING_TERMINAL_RETRY_MAX_SECONDS = 0.4
_TRAINING_TERMINAL_MAX_AUTONOMOUS_DRAINS = 3


@dataclass(frozen=True, slots=True)
class TrainingTerminalDeliveryState:
    """Immutable summary of the training-terminal acknowledgement ledger."""

    active_count: int
    pending_count: int
    delivered_count: int
    retry_count: int
    latest_publication_generation: int
    retry_owner_active: bool
    retry_exhausted: bool
    closed: bool


class SaliencyTerminalDeliveryDisposition(str, Enum):
    """Decision returned by the application environment for one delivery."""

    DELIVER = "deliver"
    RETRY = "retry"
    DISCARD = "discard"


@dataclass(frozen=True, slots=True)
class SaliencyTerminalDeliveryPlan:
    """Validated environment decision for a retained saliency notification."""

    disposition: SaliencyTerminalDeliveryDisposition
    analysis_event: TrainingLifecycleEvent | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.disposition, SaliencyTerminalDeliveryDisposition):
            raise TypeError("saliency terminal delivery disposition is invalid")
        if self.disposition is SaliencyTerminalDeliveryDisposition.DELIVER:
            if not isinstance(self.analysis_event, TrainingLifecycleEvent):
                raise TypeError(
                    "deliver saliency terminal plan requires an analysis event"
                )
        elif self.analysis_event is not None:
            raise ValueError(
                "non-delivery saliency terminal plan cannot carry an analysis event"
            )


class TrainingPublicationLifecycleCoordinator:
    """Own terminal publication identities, retries, and acknowledgements.

    ApplicationService supplies environment operations such as reading the current
    publication and notifying adapters. This coordinator alone owns which terminal
    generations are active, acknowledged, pending, superseded, or discarded.
    """

    def __init__(
        self,
        *,
        publish_training_terminal: Callable[[TrainingLifecycleEvent], object],
        plan_saliency_delivery: Callable[
            [SaliencyTerminalNotification],
            SaliencyTerminalDeliveryPlan,
        ],
        publish_training_analysis: Callable[[TrainingLifecycleEvent], object],
        publish_saliency_changed: Callable[[SaliencyTerminalNotification], object],
    ) -> None:
        self._publish_training_terminal = publish_training_terminal
        self._plan_saliency_delivery = plan_saliency_delivery
        self._publish_training_analysis = publish_training_analysis
        self._publish_saliency_changed = publish_saliency_changed

        # A renderer weakref may fire during an allocation inside this condition.
        self._condition = Condition()
        self._training_pending: dict[
            _TrainingTerminalKey,
            TrainingLifecycleEvent,
        ] = {}
        self._training_delivered: set[_TrainingTerminalKey] = set()
        self._training_draining = False
        self._retry_running = False
        self._training_retry_count = 0
        self._training_autonomous_retry_rounds = 0
        self._training_retry_exhausted = False
        self._latest_training_publication_generation = 0
        self._closed = False

        self._pending_saliency_status: PostTrainingSaliencyStatus | None = None
        self._analysis_delivered: PostTrainingSaliencyStatus | None = None
        self._saliency_boundary = PostCommandSaliencyNotificationBoundary(
            self.deliver_saliency_terminal
        )

    def publish_training_terminal(
        self,
        event: TrainingLifecycleEvent,
    ) -> bool:
        """Retain and deliver one terminal identity after acknowledgement."""
        if not isinstance(event, TrainingLifecycleEvent):
            raise TypeError("training terminal publication is invalid")
        key = event.outcome.run or event.token.generation
        with self._condition:
            if self._closed:
                return False
            generation = event.publication_generation
            if generation is not None:
                if generation < self._latest_training_publication_generation:
                    return True
                self._latest_training_publication_generation = generation
            # Runs retain identity across token changes. Events without a
            # trainer can only be identified by their token generation.
            if key in self._training_delivered:
                return True
            pending = self._training_pending.get(key)
            if pending is None or (
                event.token.generation >= pending.token.generation
                and (generation or 0) >= (pending.publication_generation or 0)
            ):
                self._training_pending[key] = event
            self._reset_training_retry_budget_locked()
            if self._training_draining:
                return False
        self._drain_training_terminal_delivery()
        with self._condition:
            return not self._closed and key not in self._training_pending

    def resume_training_delivery(self, _renderer: object = None) -> None:
        """A renderer left. Retry without running observers on its close stack."""
        with self._condition:
            if self._training_pending:
                self._reset_training_retry_budget_locked()
                self._ensure_training_retry_owner_locked()

    def retry_training_terminal_delivery(self) -> bool:
        """Drain retained terminal publications with one bounded retry."""
        with self._condition:
            if self._closed:
                return False
            self._reset_training_retry_budget_locked()
        return self._drain_training_terminal_delivery()

    def _drain_training_terminal_delivery(self) -> bool:
        """Attempt a bounded delivery pass without resetting retry policy."""
        with self._condition:
            if self._closed or self._training_draining:
                return False
            self._training_draining = True

        try:
            for _ in range(_TRAINING_TERMINAL_ATTEMPTS_PER_DRAIN):
                with self._condition:
                    if self._closed:
                        return False
                    if not self._training_pending:
                        return True
                    key, event = next(iter(self._training_pending.items()))

                delivered = False
                try:
                    delivered = self._publish_training_terminal(event) is not False
                except Exception:
                    logger.exception("Could not deliver terminal training publication")

                with self._condition:
                    if delivered and not self._closed:
                        self._training_delivered.add(key)
                        self._training_pending.pop(key, None)
                    elif not self._closed and key in self._training_pending:
                        self._training_retry_count += 1
                        event = self._training_pending.pop(key)
                        self._training_pending[key] = event
                    self._condition.notify_all()

            with self._condition:
                return not self._closed and not self._training_pending
        finally:
            with self._condition:
                self._training_draining = False
                self._ensure_training_retry_owner_locked()
                self._condition.notify_all()

    def wait_for_training_delivery(self, timeout: float | None = None) -> bool:
        """Wait for the bounded retry owner and any active drain to finish."""
        with self._condition:
            self._ensure_training_retry_owner_locked()
            idle = self._condition.wait_for(
                lambda: not self._training_draining and not self._retry_running,
                timeout=timeout,
            )
            return idle and not self._training_pending

    def _ensure_training_retry_owner_locked(self) -> None:
        """Start at most one delayed owner for retained training publications."""
        if (
            self._closed
            or not self._training_pending
            or self._training_draining
            or self._retry_running
            or self._training_retry_exhausted
        ):
            return
        # Claim before construction, which can trigger a renderer weakref.
        self._retry_running = True
        try:
            owner = Thread(
                target=self._run_training_retry_owner,
                name="xbrainlab-training-publication-retry",
                daemon=True,
            )
            owner.start()
        except Exception:
            self._retry_running = False
            self._training_retry_exhausted = True
            self._condition.notify_all()
            logger.exception(
                "Could not start terminal training publication retry owner"
            )

    def _run_training_retry_owner(self) -> None:
        """Retry retained work with finite exponential backoff."""
        try:
            while True:
                with self._condition:
                    if self._closed or not self._training_pending:
                        return
                    rounds = self._training_autonomous_retry_rounds
                    if rounds >= _TRAINING_TERMINAL_MAX_AUTONOMOUS_DRAINS:
                        self._training_retry_exhausted = True
                        return
                    delay = min(
                        _TRAINING_TERMINAL_RETRY_INITIAL_SECONDS * (2**rounds),
                        _TRAINING_TERMINAL_RETRY_MAX_SECONDS,
                    )
                    if self._condition.wait_for(
                        lambda: self._closed or not self._training_pending,
                        timeout=delay,
                    ):
                        return
                    self._training_autonomous_retry_rounds += 1
                self._drain_training_terminal_delivery()
        finally:
            with self._condition:
                self._retry_running = False
                # A writer may have replenished work as this owner exited.
                self._ensure_training_retry_owner_locked()
                self._condition.notify_all()

    def _reset_training_retry_budget_locked(self) -> None:
        self._training_autonomous_retry_rounds = 0
        self._training_retry_exhausted = False

    def training_delivery_state(self) -> TrainingTerminalDeliveryState:
        """Return an immutable ledger summary without exposing internal sets."""
        with self._condition:
            return TrainingTerminalDeliveryState(
                active_count=int(self._training_draining),
                pending_count=len(self._training_pending),
                delivered_count=len(self._training_delivered),
                retry_count=self._training_retry_count,
                latest_publication_generation=(
                    self._latest_training_publication_generation
                ),
                retry_owner_active=self._retry_running,
                retry_exhausted=self._training_retry_exhausted,
                closed=self._closed,
            )

    def capture_saliency_notifications(self) -> AbstractContextManager[None]:
        """Commit nested saliency notifications at the outer command boundary."""
        return self._saliency_boundary.capture()

    def publish_saliency_terminal(
        self,
        status: PostTrainingSaliencyStatus,
        *,
        reconcile: Callable[[], object],
    ) -> bool:
        """Retain terminal truth and reconcile it within one capture boundary."""
        with self.capture_saliency_notifications():
            self.commit_saliency_terminal(status, reconcile=reconcile)
        return self.has_delivered_saliency_generation(status.generation)

    def commit_saliency_terminal(
        self,
        status: PostTrainingSaliencyStatus,
        *,
        reconcile: Callable[[], object],
    ) -> bool:
        """Remember one terminal generation until public observers acknowledge it."""
        if (
            not isinstance(status, PostTrainingSaliencyStatus)
            or not status.phase.terminal
        ):
            return True
        if self.has_delivered_saliency_generation(status.generation):
            return True
        self.remember_saliency_terminal(status)
        return reconcile() is not False

    def remember_saliency_terminal(
        self,
        status: PostTrainingSaliencyStatus,
    ) -> bool:
        """Keep only the newest terminal generation awaiting publication."""
        if (
            not isinstance(status, PostTrainingSaliencyStatus)
            or not status.phase.terminal
        ):
            return False
        with self._condition:
            pending = self._pending_saliency_status
            if pending is not None and pending.generation > status.generation:
                return False
            if self._closed:
                return False
            if self._analysis_delivered != status:
                self._analysis_delivered = None
            self._pending_saliency_status = status
        return True

    def pending_saliency_terminal(self) -> PostTrainingSaliencyStatus | None:
        """Return the exact terminal identity still awaiting delivery."""
        with self._condition:
            return self._pending_saliency_status

    def discard_saliency_terminal(
        self,
        status: PostTrainingSaliencyStatus,
    ) -> None:
        """Discard one exact identity without erasing a concurrent newer run."""
        with self._condition:
            if self._pending_saliency_status == status:
                self._pending_saliency_status = None
            if self._analysis_delivered == status:
                self._analysis_delivered = None

    def stage_saliency_notification(
        self,
        notification: SaliencyTerminalNotification,
    ) -> bool:
        """Reserve and queue one notification without losing retry ownership."""
        if not self._saliency_boundary.reserve(notification):
            if self.has_delivered_saliency_generation(notification.status.generation):
                self.discard_saliency_terminal(notification.status)
                return True
            self._saliency_boundary.retry_pending()
            return False
        try:
            self._saliency_boundary.publish_reserved(notification)
        except Exception:
            self._saliency_boundary.release(notification)
            logger.exception("Could not queue terminal saliency notification")
            return False
        return self.has_delivered_saliency_generation(notification.status.generation)

    def deliver_saliency_terminal(
        self,
        notification: SaliencyTerminalNotification,
    ) -> bool:
        """Deliver both public events, retrying only unacknowledged work."""
        if not isinstance(notification, SaliencyTerminalNotification):
            raise TypeError("saliency terminal notification is invalid")
        plan = self._plan_saliency_delivery(notification)
        if not isinstance(plan, SaliencyTerminalDeliveryPlan):
            raise TypeError("saliency terminal delivery plan is invalid")
        if plan.disposition is SaliencyTerminalDeliveryDisposition.DISCARD:
            self.discard_saliency_terminal(notification.status)
            return True
        if plan.disposition is SaliencyTerminalDeliveryDisposition.RETRY:
            return False

        # SaliencyDelivery serializes callbacks. Only the first acknowledgement
        # can survive a failed attempt, since visualization completes delivery.
        status = notification.status
        with self._condition:
            analysis_delivered = self._analysis_delivered == status
        if not analysis_delivered:
            analysis_event = plan.analysis_event
            if not isinstance(analysis_event, TrainingLifecycleEvent):
                raise RuntimeError(
                    "deliver saliency terminal plan lost its analysis event"
                )
            if self._publish_training_analysis(analysis_event) is False:
                return False
            with self._condition:
                if not self._closed and self._pending_saliency_status in (None, status):
                    self._analysis_delivered = status

        if self._publish_saliency_changed(notification) is False:
            return False
        self.discard_saliency_terminal(status)
        return True

    def has_delivered_saliency_generation(self, generation: int) -> bool:
        """Return whether public callbacks acknowledged this generation."""
        return self._saliency_boundary.has_delivered_generation(generation)

    def saliency_delivery_state(self) -> SaliencyTerminalDeliveryState:
        """Return the notification queue state atomically."""
        return self._saliency_boundary.delivery_state()

    def wait_for_saliency_delivery(self, timeout: float | None = None) -> bool:
        """Wait until no committed saliency notification needs acknowledgement."""
        return self._saliency_boundary.wait_for_idle(timeout=timeout)

    def close(self) -> None:
        """Fence new delivery without waiting on externally owned callbacks."""
        with self._condition:
            self._closed = True
            self._training_pending.clear()
            self._training_retry_exhausted = True
            self._retry_running = False
            self._condition.notify_all()
            self._pending_saliency_status = None
            self._analysis_delivered = None
        self._saliency_boundary.discard_pending()
