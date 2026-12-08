"""Study-owned training commands and lifecycle publication state."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import Enum
from threading import Event, Lock, Thread, Timer, current_thread
from time import monotonic
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from XBrainLab.backend.training.state import (
    TrainingLifecycleEvent,
    TrainingStateToken,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.observer import Observable

if TYPE_CHECKING:
    from XBrainLab.backend.dataset.epochs import Epochs
    from XBrainLab.backend.training.trainer import Trainer

TrainingLifecycleCallback = Callable[..., object]
DATA_SPLITTING_REQUIREMENT = "Data Splitting"


def resolve_training_missing_requirements(
    requirements: Iterable[str],
    *,
    data_splitting_ready: bool,
) -> list[str]:
    """Align materialized training requirements with deferred split readiness."""
    missing = [str(requirement) for requirement in requirements]
    if not data_splitting_ready:
        return missing
    return [
        requirement
        for requirement in missing
        if requirement != DATA_SPLITTING_REQUIREMENT
    ]


class TrainingStudyPort(Protocol):
    """Study state and mutations required by training product operations."""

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
    def subscribe_training_started(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None: ...
    def unsubscribe_training_started(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None: ...
    def subscribe_training_updated(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None: ...
    def unsubscribe_training_updated(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None: ...
    def subscribe_training_stopped(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None: ...
    def unsubscribe_training_stopped(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None: ...
    def publish_training_terminal(self, event: TrainingLifecycleEvent) -> object: ...
    def publish_training_analysis(self, event: TrainingLifecycleEvent) -> object: ...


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


class _TerminalHandoffPhase(str, Enum):
    PENDING = "pending"
    UNACKNOWLEDGED = "unacknowledged"
    NOTIFIED = "notified"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class _TerminalHandoff:
    """Completion state for one exact service-admitted training run."""

    generation: int
    complete: threading.Event = field(default_factory=threading.Event)
    phase: _TerminalHandoffPhase = _TerminalHandoffPhase.PENDING
    detail: str | None = None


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
        self._terminal_handoff_sequence = 0
        self._active_terminal_handoff: int | None = None
        self._terminal_handoffs: dict[int, _TerminalHandoff] = {}

    def is_training(self) -> bool:
        return self._study.is_training()

    def start_training(self, *, append: bool = True, interactive: bool = True) -> int:
        """Generate a plan and admit one synchronous or asynchronous run."""
        if self.is_training():
            raise RuntimeError("Training is already running")

        self._retire_previous_monitor()
        handoff = self._reserve_terminal_handoff()

        try:
            self._study.generate_plan(force_update=True, append=append)
            if interactive:
                self._study.train(interact=True)
                lifecycle = self._lifecycle_event()
                if lifecycle is not None:
                    self.notify("training_started_state", lifecycle)
                self.notify("training_started")
                self._start_monitoring(handoff.generation)
                return handoff.generation

            self.notify("training_started")
            try:
                self._study.train(interact=False)
            finally:
                self._publish_training_stopped(handoff.generation)
        except BaseException as exc:
            self._complete_terminal_handoff(
                handoff.generation,
                phase=_TerminalHandoffPhase.FAILED,
                detail=f"Training start failed: {type(exc).__name__}: {exc}",
            )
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
        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=1.0)
        self.cancel_terminal_notification_waits(
            "Training monitoring stopped during application shutdown."
        )

    def wait_for_terminal_notification(
        self,
        generation: int | None = None,
        *,
        timeout: float | None = None,
    ) -> bool:
        with self._terminal_handoff_lock:
            target_generation = (
                self._terminal_handoff_sequence if generation is None else generation
            )
            if target_generation == 0:
                return True
            handoff = self._terminal_handoffs.get(target_generation)
        if handoff is None or not handoff.complete.wait(timeout=timeout):
            return False
        with self._terminal_handoff_lock:
            current = self._terminal_handoffs.get(target_generation)
            return (
                current is not None
                and current is handoff
                and current.phase is _TerminalHandoffPhase.NOTIFIED
            )

    def wait_until_restart_safe(self, *, timeout: float | None = None) -> bool:
        """Wait until terminal publication and its monitor have both retired."""
        if self._study.is_training():
            return False

        deadline = None if timeout is None else monotonic() + max(0.0, timeout)

        def remaining() -> float | None:
            if deadline is None:
                return None
            return max(0.0, deadline - monotonic())

        with self._terminal_handoff_lock:
            active_generation = self._active_terminal_handoff
            handoff = (
                self._terminal_handoffs.get(active_generation)
                if active_generation is not None
                else None
            )
        if handoff is not None and not handoff.complete.wait(timeout=remaining()):
            return False
        if handoff is not None:
            with self._terminal_handoff_lock:
                current = self._terminal_handoffs.get(handoff.generation)
                if (
                    current is None
                    or current is not handoff
                    or current.phase is not _TerminalHandoffPhase.NOTIFIED
                ):
                    return False

        thread = self._monitor_thread
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        if thread.is_alive():
            thread.join(timeout=remaining())
        if thread.is_alive():
            return False
        if self._monitor_thread is thread:
            self._monitor_thread = None
        return True

    def cancel_terminal_notification_waits(self, reason: str) -> None:
        detail = str(reason).strip() or "Training terminal notification was cancelled."
        with self._terminal_handoff_lock:
            pending = [
                handoff
                for handoff in self._terminal_handoffs.values()
                if handoff.phase
                in {
                    _TerminalHandoffPhase.PENDING,
                    _TerminalHandoffPhase.UNACKNOWLEDGED,
                }
            ]
            for handoff in pending:
                handoff.phase = _TerminalHandoffPhase.CANCELLED
                handoff.detail = detail
                handoff.complete.set()
                if self._active_terminal_handoff == handoff.generation:
                    self._active_terminal_handoff = None

    def _start_monitoring(self, generation: int) -> None:
        if self._monitor_thread and self._monitor_thread.is_alive():
            raise RuntimeError("The previous training monitor is still shutting down")

        self._shutdown_event.clear()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            args=(generation,),
            daemon=True,
        )
        self._monitor_thread.start()

    def _monitor_loop(self, generation: int) -> None:
        terminal_attempted = False
        try:
            while not self._shutdown_event.is_set():
                if not self.is_training():
                    terminal_attempted = True
                    self._publish_training_stopped(generation)
                    return

                self.notify("training_updated")
                if self._shutdown_event.wait(1.0):
                    return
        except BaseException as exc:
            logger.exception("Training monitor failed")
            self._complete_terminal_handoff(
                generation,
                phase=_TerminalHandoffPhase.FAILED,
                detail=f"Training monitor failed: {type(exc).__name__}: {exc}",
            )
        finally:
            if not terminal_attempted:
                phase = (
                    _TerminalHandoffPhase.CANCELLED
                    if self._shutdown_event.is_set()
                    else _TerminalHandoffPhase.FAILED
                )
                self._complete_terminal_handoff(
                    generation,
                    phase=phase,
                    detail=(
                        "Training monitor stopped before terminal notification."
                        if phase is _TerminalHandoffPhase.CANCELLED
                        else "Training monitor exited before terminal notification."
                    ),
                )

    def _publish_training_stopped(self, generation: int) -> bool:
        try:
            delivered = self.notify("training_stopped")
        except BaseException as exc:
            logger.exception("Training terminal notification failed")
            self._complete_terminal_handoff(
                generation,
                phase=_TerminalHandoffPhase.FAILED,
                detail=f"Terminal notification failed: {type(exc).__name__}: {exc}",
            )
            return False
        self._complete_terminal_handoff(
            generation,
            phase=(
                _TerminalHandoffPhase.NOTIFIED
                if delivered
                else _TerminalHandoffPhase.UNACKNOWLEDGED
            ),
            detail=(
                None if delivered else "Terminal publication was not acknowledged."
            ),
        )
        return delivered

    def _reserve_terminal_handoff(self) -> _TerminalHandoff:
        with self._terminal_handoff_lock:
            active_generation = self._active_terminal_handoff
            if active_generation is not None:
                active = self._terminal_handoffs.get(active_generation)
                if active is not None and active.phase in {
                    _TerminalHandoffPhase.PENDING,
                    _TerminalHandoffPhase.UNACKNOWLEDGED,
                }:
                    raise RuntimeError(
                        "The previous training terminal handoff was not delivered"
                    )
            self._terminal_handoff_sequence += 1
            handoff = _TerminalHandoff(generation=self._terminal_handoff_sequence)
            self._terminal_handoffs[handoff.generation] = handoff
            self._active_terminal_handoff = handoff.generation
            self._prune_terminal_handoffs_locked()
            return handoff

    def _complete_terminal_handoff(
        self,
        generation: int,
        *,
        phase: _TerminalHandoffPhase,
        detail: str | None,
    ) -> None:
        with self._terminal_handoff_lock:
            handoff = self._terminal_handoffs.get(generation)
            if handoff is None or handoff.phase is not _TerminalHandoffPhase.PENDING:
                return
            handoff.phase = phase
            handoff.detail = detail
            if phase is _TerminalHandoffPhase.UNACKNOWLEDGED:
                return
            handoff.complete.set()
            if self._active_terminal_handoff == generation:
                self._active_terminal_handoff = None

    def _retire_previous_monitor(self) -> None:
        thread = self._monitor_thread
        if thread is None or not thread.is_alive():
            return
        thread.join(timeout=1.0)
        if thread.is_alive():
            raise RuntimeError("The previous training monitor is still shutting down")

    def _prune_terminal_handoffs_locked(self) -> None:
        completed = [
            generation
            for generation, handoff in self._terminal_handoffs.items()
            if handoff.phase
            not in {
                _TerminalHandoffPhase.PENDING,
                _TerminalHandoffPhase.UNACKNOWLEDGED,
            }
        ]
        for generation in completed[:-32]:
            self._terminal_handoffs.pop(generation, None)

    def clear_history(self) -> None:
        if self.is_training():
            raise RuntimeError("Cannot clear history while training is running")
        if self._study.trainer:
            self._study.trainer.clear_history()

    def get_epoch_data(self) -> Any:
        return self._study.epoch_data

    def clean_datasets(self, force_update: bool = False) -> None:
        self._study.clean_datasets(force_update=force_update)

    def subscribe_training_started(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None:
        self.subscribe("training_started", callback)

    def unsubscribe_training_started(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None:
        self.unsubscribe("training_started", callback)

    def subscribe_training_updated(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None:
        self.subscribe("training_updated", callback)

    def unsubscribe_training_updated(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None:
        self.unsubscribe("training_updated", callback)

    def subscribe_training_stopped(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None:
        self.subscribe("training_stopped", callback)

    def unsubscribe_training_stopped(
        self,
        callback: TrainingLifecycleCallback,
    ) -> None:
        self.unsubscribe("training_stopped", callback)

    def publish_training_terminal(self, event: TrainingLifecycleEvent) -> object:
        delivered = self.notify("training_terminal_published", event)
        if delivered:
            with self._terminal_handoff_lock:
                generation = self._active_terminal_handoff
                handoff = (
                    self._terminal_handoffs.get(generation)
                    if generation is not None
                    else None
                )
                if handoff is not None and handoff.phase in {
                    _TerminalHandoffPhase.PENDING,
                    _TerminalHandoffPhase.UNACKNOWLEDGED,
                }:
                    handoff.phase = _TerminalHandoffPhase.NOTIFIED
                    handoff.detail = None
                    handoff.complete.set()
                    self._active_terminal_handoff = None
        return delivered

    def publish_training_analysis(self, event: TrainingLifecycleEvent) -> object:
        return self.notify("training_analysis_published", event)


__all__ = [
    "TrainingProductPort",
    "TrainingStateService",
    "TrainingStudyPort",
]
