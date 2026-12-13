"""Synchronous training completion and result-envelope ownership."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from threading import Condition
from typing import Any, Protocol

from XBrainLab.backend.training.state import TrainingRunIdentity

from .commands import CommandName
from .errors import ApplicationError
from .results import ChangedState, CommandResult, CommandStatus, ErrorType
from .state import ApplicationStateSnapshot
from .view_publication import ApplicationViewPublication


class TrainingTerminalNotificationPort(Protocol):
    """Exact terminal handoff wait required by synchronous command completion."""

    def wait_for_terminal_notification(
        self,
        generation: int | None = None,
        *,
        timeout: float | None = None,
    ) -> bool: ...


class TrainingCompletionRuntimePort(Protocol):
    """Narrow runtime surface needed for one exact synchronous completion."""

    def wait_for_training_completion(
        self,
        *,
        expected_trainer_identity: str,
        expected_run: TrainingRunIdentity | None = None,
        timeout: float | None = None,
    ) -> bool: ...


HandlerFailureBuilder = Callable[
    [
        CommandName,
        ApplicationStateSnapshot,
        ApplicationViewPublication,
        Exception,
    ],
    CommandResult,
]

_TERMINAL_NOTIFICATION_WAIT_SECONDS = 2.0
_WORKER_COMPLETION_WAIT_SECONDS = 21_600.0
_CLOSED_COMPLETION_MESSAGE = (
    "This application service is closed and cannot publish training completion."
)


class SynchronousTrainingLifecycleCoordinator:
    """Own deferred training completion without owning command dispatch.

    Worker and terminal-notification waits happen before the command lock is
    acquired. Terminal outcome verification, post-state verification, and result
    construction then run under the existing application command boundary.
    """

    def __init__(
        self,
        *,
        training_runtime: TrainingCompletionRuntimePort,
        terminal_notifications: TrainingTerminalNotificationPort,
        retry_terminal_delivery: Callable[[], bool],
        command_lock: Any,
        complete_training: Callable[[str, ApplicationStateSnapshot], CommandResult],
        committed_publication: Callable[[], ApplicationViewPublication],
        handler_failure: HandlerFailureBuilder,
        completion_is_closed: Callable[[], bool],
    ) -> None:
        self._training_runtime = training_runtime
        self._terminal_notifications = terminal_notifications
        self._retry_terminal_delivery = retry_terminal_delivery
        self._command_lock = command_lock
        self._complete_training = complete_training
        self._committed_publication = committed_publication
        self._handler_failure = handler_failure
        self._completion_is_closed = completion_is_closed
        self._activity_condition = Condition()
        self._active_deferred_completions = 0

    def admit_deferred_completion(self) -> Callable[[], None]:
        """Register one completion before releasing training-start admission."""
        with self._activity_condition:
            self._active_deferred_completions += 1
        released = False

        def release() -> None:
            nonlocal released
            with self._activity_condition:
                if released:
                    return
                released = True
                self._active_deferred_completions -= 1
                if self._active_deferred_completions < 0:
                    self._active_deferred_completions = 0
                    raise RuntimeError(
                        "Synchronous training completion activity became unbalanced."
                    )
                self._activity_condition.notify_all()

        return release

    def wait_until_quiescent(self, *, timeout: float | None = None) -> bool:
        """Wait until no admitted synchronous completion can still publish."""
        with self._activity_condition:
            return self._activity_condition.wait_for(
                lambda: self._active_deferred_completions == 0,
                timeout=timeout,
            )

    def complete_deferred(self, started: CommandResult) -> CommandResult:
        """Wait for and verify one deferred synchronous training command."""
        if self._completion_is_closed():
            return self._closed_completion_result(started)
        outcome = self._wait_for_completion(started)

        with self._command_lock:
            if self._completion_is_closed():
                return self._closed_completion_result(started)
            before_publication = self._committed_publication()
            if isinstance(outcome, str):
                try:
                    completed = self._complete_training(outcome, started.state)
                except Exception as exc:
                    outcome = exc
                else:
                    return self._merge_result_envelopes(started, completed)
            completed = self._handler_failure(
                CommandName.TRAIN, started.state, before_publication, outcome
            )
        return self._merge_result_envelopes(started, completed)

    @staticmethod
    def _closed_completion_result(started: CommandResult) -> CommandResult:
        diagnostics = dict(started.diagnostics)
        diagnostics.pop("synchronous_completion_deferred", None)
        diagnostics["application_service_closed"] = True
        return CommandResult.failure_result(
            command_name=CommandName.TRAIN.value,
            message=_CLOSED_COMPLETION_MESSAGE,
            state=started.state,
            changed_state=ChangedState(),
            error_type=ErrorType.PRECONDITION,
            recoverable=True,
            error_message=_CLOSED_COMPLETION_MESSAGE,
            diagnostics=diagnostics,
        )

    def _wait_for_completion(self, started: CommandResult) -> str | Exception:
        handoff_generation = self.handoff_generation(started)
        try:
            if handoff_generation is None:
                return ApplicationError(
                    message="Training terminal handoff identity is unavailable.",
                    error_type=ErrorType.TRAINING,
                    recoverable=True,
                    diagnostics={
                        "training_failed": True,
                        "training_handoff_generation_invalid": True,
                    },
                )
            trainer_identity = self._require_trainer_identity(started)
            worker_complete = self._training_runtime.wait_for_training_completion(
                expected_trainer_identity=trainer_identity,
                expected_run=started.state.training.terminal_outcome.run,
                timeout=_WORKER_COMPLETION_WAIT_SECONDS,
            )
            if not worker_complete:
                return ApplicationError(
                    message="Training completion could not be verified.",
                    error_type=ErrorType.TRAINING,
                    recoverable=True,
                    diagnostics={"training_failed": True},
                )
            terminal_published = (
                self._terminal_notifications.wait_for_terminal_notification(
                    handoff_generation,
                    timeout=_TERMINAL_NOTIFICATION_WAIT_SECONDS,
                )
            )
            if not terminal_published and self._retry_terminal_delivery():
                terminal_published = (
                    self._terminal_notifications.wait_for_terminal_notification(
                        handoff_generation,
                        timeout=_TERMINAL_NOTIFICATION_WAIT_SECONDS,
                    )
                )
            if not terminal_published:
                return ApplicationError(
                    message="Training terminal status could not be verified.",
                    error_type=ErrorType.TRAINING,
                    recoverable=True,
                    diagnostics={
                        "training_failed": True,
                        "training_handoff_generation": handoff_generation,
                    },
                )
        except Exception as exc:
            return exc
        return trainer_identity

    @staticmethod
    def handoff_generation(result: CommandResult) -> int | None:
        """Return the exact positive terminal handoff identity, if valid."""
        generation = result.diagnostics.get("training_handoff_generation")
        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
        ):
            return None
        return generation

    @staticmethod
    def _require_trainer_identity(result: CommandResult) -> str:
        identity = result.diagnostics.get("training_trainer_identity")
        if not isinstance(identity, str) or not identity.strip():
            raise ApplicationError(
                message="Training runtime identity is unavailable.",
                error_type=ErrorType.TRAINING,
                recoverable=True,
                diagnostics={
                    "training_failed": True,
                    "training_trainer_identity_invalid": True,
                },
            )
        return identity.strip()

    @staticmethod
    def background_delivery_failure(
        result: CommandResult,
        *,
        reason: str,
        invalid_handoff: bool = False,
    ) -> CommandResult:
        """Turn an unverified synchronous terminal handoff into a safe failure."""
        diagnostics = dict(result.diagnostics)
        diagnostics["background_delivery_incomplete"] = True
        if invalid_handoff:
            diagnostics["training_handoff_generation_invalid"] = True
        return replace(
            result,
            status=CommandStatus.FAILED,
            message=reason,
            error_type=ErrorType.INTERNAL,
            recoverable=True,
            error_message=reason,
            diagnostics=diagnostics,
        )

    @staticmethod
    def _merge_result_envelopes(
        started: CommandResult,
        completed: CommandResult,
    ) -> CommandResult:
        diagnostics = dict(completed.diagnostics)
        diagnostics.update(started.diagnostics)
        diagnostics.pop("synchronous_completion_deferred", None)
        return replace(
            completed,
            changed_state=started.changed_state.merged_with(completed.changed_state),
            diagnostics=diagnostics,
        )
