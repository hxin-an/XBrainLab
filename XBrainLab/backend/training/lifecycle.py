"""Study-owned training commands and lifecycle publication state."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from threading import Event, Lock, Thread, Timer, current_thread
from typing import TYPE_CHECKING, Any, ClassVar, Generic, Protocol, TypeVar

from XBrainLab.backend.training.state import (
    TrainingLifecycleEvent,
    TrainingRunIdentity,
    TrainingStateToken,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.backend.utils.waiting import try_lock, wait_budget

if TYPE_CHECKING:
    from XBrainLab.backend.dataset.epochs import Epochs
    from XBrainLab.backend.training.manager import TrainingManager
    from XBrainLab.backend.training.trainer import Trainer


class TrainingStudyPort(Protocol):
    """Study state and mutations required by training product operations."""

    training_manager: TrainingManager

    @property
    def trainer(self) -> Trainer | None: ...
    @property
    def epoch_data(self) -> Epochs | None: ...
    def is_training(self) -> bool: ...
    def generate_plan(
        self,
        force_update: bool = False,
        append: bool = False,
    ) -> None: ...
    def train(self, interact: bool = False) -> None: ...
    def stop_training(self, wait_timeout: float | None = None) -> bool: ...
    def clean_datasets(self, force_update: bool = True) -> None: ...


class TrainingProductPort(Protocol):
    """Training command and lifecycle surface consumed by the application."""

    def notify(self, event_name: str, *args: Any, **kwargs: Any) -> bool: ...
    def subscribe(self, event_name: str, callback: Callable[..., Any]) -> None: ...
    def unsubscribe(self, event_name: str, callback: Callable[..., Any]) -> None: ...
    def start_training(
        self,
        *,
        append: bool = True,
        interactive: bool = True,
    ) -> int: ...
    def clear_history(self) -> None: ...
    def clean_datasets(self, force_update: bool = False) -> None: ...
    def is_training(self) -> bool: ...
    def wait_for_terminal_notification(
        self,
        generation: int | None = None,
        *,
        timeout: float | None = None,
    ) -> bool: ...
    def wait_until_restart_safe(self, *, timeout: float | None = None) -> bool: ...
    def cancel_terminal_notification_waits(self, reason: str) -> None: ...


RETRY_DELAY = 0.05


@dataclass(frozen=True, slots=True)
class SaliencyTerminalDeliveryState:
    """Queue and acknowledgement state at one delivery boundary."""

    pending_generations: tuple[int, ...]
    active_generation: int | None
    delivered_generation: int
    retry_owner_active: bool
    retry_unavailable: bool


_Notification = TypeVar("_Notification")


class SaliencyDelivery(Generic[_Notification]):
    """Serialize saliency callbacks and retry unacknowledged generations."""

    def __init__(
        self, deliver: Callable[[_Notification], object], *, delivered: int
    ) -> None:
        self.lock = Lock()
        self.idle = Event()
        self.idle.set()
        self._deliver = deliver
        self._pending: dict[int, _Notification] = {}
        self._delivering: int | None = None
        self.delivered = delivered
        self._retry: Thread | None = None
        self.unavailable = False

    def state(self) -> SaliencyTerminalDeliveryState:
        with self.lock:
            return SaliencyTerminalDeliveryState(
                tuple(sorted(self._pending)),
                self._delivering,
                self.delivered,
                self.active,
                self.unavailable,
            )

    def publish(self, generation: int, value: _Notification) -> None:
        with self.lock:
            if generation <= self.delivered:
                return
            self._pending[generation] = value
            self.idle.clear()
            if self.active:
                return
        self.resume()

    def enqueue_locked(self, batch: dict[int, _Notification]) -> None:
        """Commit the complete command batch or leave the previous queue intact."""
        if batch:
            self._pending = self._pending | batch
            self.idle.clear()

    def resume(self, worker: Thread | None = None) -> None:
        with self.lock:
            if worker is not None:
                if worker is not self._retry:
                    return  # Discarded before wakeup.
                self._retry = None
            if self._delivering is not None:
                return
            self.unavailable = False
            generation = self._select_next_locked()

        while generation is not None:
            with self.lock:
                if generation != self._delivering:
                    return
                notification = self._pending[generation]
            try:
                acknowledged = self._deliver(notification) is not False
            except Exception:
                logger.exception("Could not deliver terminal saliency notification")
                acknowledged = False
            with self.lock:
                if self._delivering != generation:
                    return  # Shutdown discarded this delivery.
                self._delivering = None
                if not acknowledged:
                    break
                generation = self._select_next_locked(acknowledged=generation)
        if generation is not None:
            self.schedule()

    def _select_next_locked(self, *, acknowledged: int | None = None) -> int | None:
        """Advance the ledger and claim the next generation without a delivery gap."""
        if acknowledged is not None:
            self.delivered = acknowledged
            for old in tuple(self._pending):
                if old <= acknowledged:
                    del self._pending[old]
        self._delivering = min(self._pending, default=None)
        if self._delivering is None:
            self.idle.set()
        return self._delivering

    @property
    def active(self) -> bool:
        """Called under the queue lock, including when reading delivery state."""
        return self._retry is not None

    def schedule(self) -> None:
        """Try a timer, then a sleeping worker if the timer cannot be started."""
        for use_timer in (True, False):
            worker: Thread | None = None
            try:
                with self.lock:
                    if not self._pending:
                        self.unavailable = False
                        self.idle.set()
                        return
                    if self.active:
                        return
                    if use_timer:
                        worker = Timer(RETRY_DELAY, self._wake)
                        worker.daemon = True
                    else:
                        worker = Thread(
                            target=self._wait_then_wake,
                            name="xbrainlab-saliency-delivery-retry",
                            daemon=True,
                        )
                    self._retry = worker
                worker.start()
            except Exception:
                with self.lock:
                    if worker is self._retry:
                        self._retry = None
                    if not use_timer and self._pending and not self.active:
                        self.unavailable = True
                        self.idle.clear()
                logger.exception("Could not schedule delayed saliency delivery")
            else:
                return

    def _wait_then_wake(self) -> None:
        self.idle.wait(RETRY_DELAY)
        self._wake()

    def _wake(self) -> None:
        self.resume(current_thread())

    def discard_locked(self) -> None:
        """Release pending wakeups when the queue is discarded under its lock."""
        self._pending.clear()
        self._delivering = None
        self.idle.set()
        if isinstance(self._retry, threading.Timer):
            self._retry.cancel()
        self._retry = None
        self.unavailable = False


@dataclass(slots=True)
class _TerminalHandoff:
    """Completion remains pending until delivery succeeds or monitoring ends."""

    generation: int
    complete: threading.Event = field(default_factory=threading.Event)
    delivered: bool = False
    start_rejected: bool = False
    run: TrainingRunIdentity | None = None

    def wait(self, timeout: float | None) -> bool:
        return self.complete.wait(timeout=timeout) and self.delivered


class TrainingStateService(Observable):
    """Own training commands, monitoring, and terminal handoff state."""

    events: ClassVar[list[str]] = [
        "training_started",
        "training_started_state",
        "training_stopped",
        "training_terminal_published",
        "training_analysis_published",
        "training_updated",
    ]

    def __init__(self, study: TrainingStudyPort) -> None:
        super().__init__()
        self._study = study
        self._monitor_thread: threading.Thread | None = None
        self._shutdown_event = threading.Event()
        self._terminal_handoff_lock = threading.Lock()
        self._terminal_handoffs: dict[int, _TerminalHandoff] = {}

    def is_training(self) -> bool:
        return self._study.is_training()

    def start_training(self, *, append: bool = True, interactive: bool = True) -> int:
        """Generate a plan and admit one synchronous or asynchronous run."""
        if self.is_training():
            raise RuntimeError("Training is already running")

        if not self._retire_previous_monitor(timeout=1.0):
            raise RuntimeError("The previous training monitor is still shutting down")
        handoff = self._reserve_terminal_handoff()

        try:
            self._study.generate_plan(force_update=True, append=append)
            if interactive:
                self._study.train(interact=True)
        except BaseException:
            # No terminal event is due for a rejected start. A waiter for
            # this specific generation must still see failed delivery.
            try:
                rejected = not self.is_training()
            except Exception:
                # Preserve the original start error and fail closed on unknown state.
                rejected = False
            self._finish_handoff(handoff, delivered=False, start_rejected=rejected)
            raise

        try:
            if interactive:
                lifecycle = self._lifecycle_event()
                if lifecycle is not None:
                    handoff.run = lifecycle.outcome.run
                    self.notify("training_started_state", lifecycle)
                self.notify("training_started")
                self._start_monitoring(handoff)
                return handoff.generation

            self.notify("training_started")
            try:
                self._study.train(interact=False)
            finally:
                lifecycle = self._lifecycle_event()
                if lifecycle is not None:
                    handoff.run = lifecycle.outcome.run
                self._publish_training_stopped(handoff)
        except BaseException:
            self._finish_handoff(handoff, delivered=False)
            raise
        return handoff.generation

    def _lifecycle_event(self) -> TrainingLifecycleEvent | None:
        trainer = self._study.trainer
        get_token = getattr(trainer, "get_state_snapshot_token", None)
        get_outcome = getattr(trainer, "get_terminal_outcome", None)
        if not callable(get_token) or not callable(get_outcome):
            return None
        try:
            token = get_token()
            outcome = get_outcome()
        except Exception:
            return None
        if not isinstance(token, TrainingStateToken) or not isinstance(
            outcome,
            TrainingTerminalOutcome,
        ):
            return None
        return TrainingLifecycleEvent(token=token, outcome=outcome)

    def stop_training(self) -> None:
        """Request stop; the monitor remains the sole terminal event emitter."""
        if self.is_training():
            self._study.stop_training()

    def shutdown(self) -> None:
        self._shutdown_event.set()
        self._retire_previous_monitor(timeout=1.0)
        self.cancel_terminal_notification_waits(
            "Training monitoring stopped during application shutdown."
        )

    def wait_for_terminal_notification(
        self,
        generation: int | None = None,
        *,
        timeout: float | None = None,
    ) -> bool:
        remaining = wait_budget(timeout)
        with try_lock(self._terminal_handoff_lock, remaining()) as acquired:
            if not acquired:
                return False
            if generation == 0:
                return True
            if generation is None:
                handoff = next(reversed(self._terminal_handoffs.values()), None)
                if handoff is None or handoff.start_rejected:
                    return True
            else:
                handoff = self._terminal_handoffs.get(generation)
        return handoff is not None and handoff.wait(remaining())

    def try_pipeline_read(self, timeout: float | None) -> AbstractContextManager[bool]:
        """Check the training pipeline without waiting past a caller's deadline."""
        return self._study.training_manager.try_pipeline_read(timeout)

    def wait_until_restart_safe(self, *, timeout: float | None = None) -> bool:
        """Wait until terminal publication and its monitor have both retired."""
        remaining = wait_budget(timeout)
        with self.try_pipeline_read(remaining()) as acquired:
            if not acquired or self._study.is_training():
                return False

        with try_lock(self._terminal_handoff_lock, remaining()) as acquired:
            if not acquired:
                return False
            handoff = self._pending_handoff_locked()
        if handoff is not None and not handoff.wait(remaining()):
            return False

        return self._retire_previous_monitor(timeout=remaining())

    def _retire_previous_monitor(self, *, timeout: float | None) -> bool:
        """Only release the exact monitor after it has physically exited."""
        thread = self._monitor_thread
        if thread is None:
            return True
        if thread is current_thread():
            return False
        if thread.is_alive():
            thread.join(timeout=timeout)
        if thread.is_alive():
            return False
        if self._monitor_thread is thread:
            self._monitor_thread = None
        return True

    def cancel_terminal_notification_waits(self, reason: str) -> None:
        with self._terminal_handoff_lock:
            handoff = self._pending_handoff_locked()
        if handoff is not None:
            logger.debug("Training terminal wait cancelled: %s", reason)
            self._finish_handoff(handoff, delivered=False)

    def _start_monitoring(self, handoff: _TerminalHandoff) -> None:
        self._shutdown_event.clear()
        thread = threading.Thread(
            target=self._monitor_loop, args=(handoff,), daemon=True
        )
        self._monitor_thread = thread
        thread.start()

    def _monitor_loop(self, handoff: _TerminalHandoff) -> None:
        try:
            while not self._shutdown_event.is_set():
                if not self.is_training():
                    self._publish_training_stopped(handoff)
                    return
                self.notify("training_updated")
                self._shutdown_event.wait(1.0)
        except BaseException:
            logger.exception("Training monitor failed")
        self._finish_handoff(handoff, delivered=False)

    def _publish_training_stopped(self, handoff: _TerminalHandoff) -> None:
        try:
            delivered = self.notify("training_stopped")
        except BaseException:
            logger.exception("Training terminal notification failed")
            self._finish_handoff(handoff, delivered=False)
        else:
            # A negative acknowledgement leaves this exact handoff open for retry.
            if delivered:
                self._finish_handoff(handoff, delivered=True)

    def _pending_handoff_locked(self) -> _TerminalHandoff | None:
        """Only the newest generation can still be awaiting delivery."""
        latest = next(reversed(self._terminal_handoffs.values()), None)
        return latest if latest and not latest.complete.is_set() else None

    def _reserve_terminal_handoff(self) -> _TerminalHandoff:
        with self._terminal_handoff_lock:
            if self._pending_handoff_locked() is not None:
                raise RuntimeError(
                    "The previous training terminal handoff was not delivered"
                )
            generation = next(reversed(self._terminal_handoffs), 0) + 1
            handoff = _TerminalHandoff(generation=generation)
            self._terminal_handoffs[handoff.generation] = handoff
            # Keep the latest 32 completed generations for delayed synchronous readers.
            self._terminal_handoffs.pop(handoff.generation - 33, None)
            return handoff

    def _finish_handoff(
        self,
        handoff: _TerminalHandoff,
        *,
        delivered: bool,
        start_rejected: bool = False,
    ) -> None:
        with self._terminal_handoff_lock:
            if self._pending_handoff_locked() is handoff:
                handoff.delivered = delivered
                handoff.start_rejected = start_rejected
                handoff.complete.set()

    def clear_history(self) -> None:
        if self.is_training():
            raise RuntimeError("Cannot clear history while training is running")
        if self._study.trainer:
            self._study.trainer.clear_history()

    def get_epoch_data(self) -> Any:
        return self._study.epoch_data

    def clean_datasets(self, force_update: bool = False) -> None:
        self._study.clean_datasets(force_update=force_update)

    def publish_training_terminal(self, event: TrainingLifecycleEvent) -> object:
        with self._terminal_handoff_lock:
            handoff = self._pending_handoff_locked()
        delivered = self.notify("training_terminal_published", event)
        if delivered and handoff is not None and handoff.run == event.outcome.run:
            self._finish_handoff(handoff, delivered=True)
        return delivered

    def publish_training_analysis(self, event: TrainingLifecycleEvent) -> object:
        return self.notify("training_analysis_published", event)


__all__ = [
    "TrainingProductPort",
    "TrainingStateService",
    "TrainingStudyPort",
]
