"""Application shutdown admission and terminal-publication reconciliation."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from threading import Lock, current_thread
from time import monotonic
from typing import TYPE_CHECKING

from XBrainLab.backend.training.state import PostTrainingSaliencyStatus
from XBrainLab.backend.utils.logger import logger

from .training_runtime import TrainingRuntimePort
from .view_publication import ApplicationViewCoordinator

if TYPE_CHECKING:
    from XBrainLab.backend.study import Study

    from .application_publication_lifecycle import ApplicationPublicationLifecycle
    from .dataset_split_preview import DatasetSplitPreviewPublisher

_TRAINING_CLOSE_WAIT_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class ApplicationShutdownSnapshot:
    """One atomic read of application command-admission lifecycle state."""

    closing: bool
    closed: bool
    fenced: bool
    fence_generation: int

    @property
    def stopping(self) -> bool:
        return self.closing or self.closed


class ApplicationShutdownLifecycleCoordinator:
    """Own close/fence state and reconcile retained terminal publications."""

    def __init__(
        self,
        *,
        study: Study,
        training_runtime: TrainingRuntimePort,
        dataset_split_preview: DatasetSplitPreviewPublisher,
        views: ApplicationViewCoordinator,
        has_active_service: Callable[[], bool],
    ) -> None:
        self.admission_lock = Lock()
        self._study = study
        self._training_runtime = training_runtime
        self._dataset_split_preview = dataset_split_preview
        self._views = views
        self._has_active_service = has_active_service
        self._state = ApplicationShutdownSnapshot(
            closing=False, closed=False, fenced=False, fence_generation=0
        )

    @property
    def is_closed(self) -> bool:
        return self._state.closed

    @property
    def is_shutdown_fenced(self) -> bool:
        return self._state.fenced

    def snapshot(self) -> ApplicationShutdownSnapshot:
        """Reads never wait behind a writer reconciling the Study."""
        return self._state

    def _fence_locked(self, *, closing: bool = False) -> None:
        current = self._state
        self._state = replace(
            current,
            closing=closing or current.closing,
            fenced=True,
            fence_generation=current.fence_generation + 1,
        )

    def begin_close(self) -> bool:
        """Commit permanent close only after owned training work is quiescent."""
        with self.admission_lock:
            if self._state.stopping:
                return False
            # A synchronous observer cannot wait for its own command to drain.
            reentrant = self._study._application_writer_thread is current_thread()
            self._fence_locked(closing=not reentrant)
            if reentrant:
                return False
        try:
            # Surviving services still require this handoff before restart.
            if not self._has_active_service():
                self._study.training_state_service.cancel_terminal_notification_waits(
                    "Application service is closing."
                )
        except Exception:
            logger.debug(
                "Could not cancel training terminal handoff waits during close",
                exc_info=True,
            )
        close_deadline = monotonic() + _TRAINING_CLOSE_WAIT_SECONDS
        with ExitStack() as locks:
            locks.callback(self._abort_if_open)
            startup = self._study._training_startup_lock
            if not startup.acquire(timeout=max(0.0, close_deadline - monotonic())):
                logger.warning("Training startup did not finish during close.")
                return False
            locks.callback(startup.release)
            try:
                trainer_present = self._training_runtime.has_trainer()
                stopped = self._training_runtime.stop_training(
                    wait_timeout=max(0.0, close_deadline - monotonic()),
                )
                worker_active = self._training_runtime.is_training()
            except Exception:
                logger.exception("Could not stop active training during close")
                return False
            if worker_active or (trainer_present and not stopped):
                logger.warning(
                    "Training did not stop within %.1f seconds during close; "
                    "the cooperative stop request remains active.",
                    _TRAINING_CLOSE_WAIT_SECONDS,
                )
                return False
            self._dataset_split_preview.cancel_all()
            writer = self._study._application_writer
            if not writer.acquire(timeout=max(0.0, close_deadline - monotonic())):
                logger.warning("Application command did not finish during close.")
                return False
            locks.callback(writer.release)
            # Drain readers before cleanup, then allow callbacks to read.
            command = self._study._application_command_lock
            if not command.acquire(timeout=max(0.0, close_deadline - monotonic())):
                logger.warning("Study remained busy during close.")
                return False
            try:
                if self._training_runtime.is_training():
                    logger.warning("Training resumed before close could commit.")
                    return False
            except Exception:
                logger.exception("Could not verify training quiescence during close")
                return False
            finally:
                command.release()
            self._cancel_close_automation()
            with self.admission_lock:
                self._state = replace(self._state, closed=True, closing=False)
            return True

    def _abort_if_open(self) -> None:
        """Allow an explicit retry without reopening the shutdown fence."""
        with self.admission_lock:
            if not self.is_closed:
                self._state = replace(self._state, closing=False)

    def _cancel_close_automation(self) -> None:
        """Stop owned saliency work before exposing a replacement."""
        try:
            self._training_runtime.cancel_saliency_job()
        except Exception:
            logger.debug(
                "Could not cancel the saliency runtime during close",
                exc_info=True,
            )
        try:
            self._training_runtime.discard_saliency_delivery()
        except Exception:
            logger.debug(
                "Could not release saliency delivery ownership during close",
                exc_info=True,
            )

    def request_fence(self, lifecycle: ApplicationPublicationLifecycle) -> None:
        """Reject new mutations and stop background work without waiting."""
        publications = lifecycle.coordinator
        with (
            publications.capture_saliency_notifications(),
            self._training_runtime.defer_saliency_terminal(),
        ):
            with self.admission_lock:
                self._fence_locked()
            self._dataset_split_preview.cancel_all()
            try:
                self._training_runtime.cancel_saliency_job()
            except Exception:
                logger.exception("Could not cancel background saliency during shutdown")

    def release_fence(self, lifecycle: ApplicationPublicationLifecycle) -> bool:
        """Reopen admission only after hidden terminal state is publicly committed."""
        publication_changed = False
        terminal_status: PostTrainingSaliencyStatus | None = None
        try:
            with self._study._application_command_lock, self.admission_lock:
                if self._state.stopping:
                    return False
                if not self._state.fenced:
                    return True
                if self._study._application_mutating:
                    return False
                release_generation = self._state.fence_generation
                before_visualization = self._views.committed_state().visualization
                refreshed_state = self._views.refresh_strict()
                after = self._views.committed_summary()
                if (
                    not refreshed_state.state_reliable
                    or not after.usable
                    or after.refresh_error is not None
                    or after.state != refreshed_state
                ):
                    return False
                after_visualization = after.state.visualization
                publication_changed = (
                    before_visualization.post_training_saliency
                    != after_visualization.post_training_saliency
                    or before_visualization.saliency_coverage
                    != after_visualization.saliency_coverage
                )
                if publication_changed:
                    status = after.state.visualization.post_training_saliency
                    if status.phase.terminal:
                        terminal_status = status
        except Exception:
            logger.exception(
                "Could not reconcile application state after shutdown was cancelled"
            )
            terminal_status = self._terminal_saliency_release_obligation(lifecycle)
            if terminal_status is not None:
                lifecycle.remember_pending_saliency_terminal(terminal_status)
            return False

        terminal_status = (
            self._terminal_saliency_release_obligation(lifecycle) or terminal_status
        )
        try:
            with lifecycle.coordinator.capture_saliency_notifications():
                if terminal_status is not None:
                    lifecycle.remember_pending_saliency_terminal(terminal_status)
                lifecycle.reconcile_pending_saliency_terminal(
                    allow_shutdown_fenced=True,
                )
        except Exception:
            logger.exception(
                "Could not queue terminal saliency while releasing shutdown fence"
            )
            return False
        if lifecycle.pending_saliency_terminal() is not None:
            return False
        if (
            publication_changed
            and terminal_status is None
            and not lifecycle.notify_saliency_publication_changed()
        ):
            return False
        publication = self._views.committed_summary()
        if (
            not publication.usable
            or publication.refresh_error is not None
            or not self._runtime_saliency_terminal_delivery_committed(lifecycle)
        ):
            return False
        return self._complete_fence_release(release_generation)

    def _terminal_saliency_release_obligation(
        self,
        lifecycle: ApplicationPublicationLifecycle,
    ) -> PostTrainingSaliencyStatus | None:
        status = self._training_runtime.saliency_status()
        if not status.phase.terminal:
            return None
        visualization_state = self._views.committed_state().visualization
        publication_status = visualization_state.post_training_saliency
        if publication_status.generation > status.generation:
            return None
        if lifecycle.coordinator.has_delivered_saliency_generation(status.generation):
            return None
        return status

    def _runtime_saliency_terminal_delivery_committed(
        self, lifecycle: ApplicationPublicationLifecycle
    ) -> bool:
        delivery = self._training_runtime.saliency_delivery_state()
        if (
            delivery.pending_generations
            and delivery.active_generation is None
            and not delivery.retry_owner_active
        ):
            self._training_runtime.retry_saliency_delivery()
            delivery = self._training_runtime.saliency_delivery_state()
        if delivery.pending_generations or delivery.active_generation is not None:
            return False
        status = self._training_runtime.saliency_status()
        if not status.phase.terminal:
            return True
        if delivery.delivered_generation < status.generation:
            return False
        return lifecycle.coordinator.has_delivered_saliency_generation(
            status.generation
        )

    def _complete_fence_release(self, expected_generation: int) -> bool:
        with self.admission_lock:
            if self._state.stopping:
                return False
            if not self._state.fenced:
                return True
            if self._state.fence_generation != expected_generation:
                return False
            self._state = replace(self._state, fenced=False)
            return True
