"""Synchronous training completion and result-envelope ownership."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from XBrainLab.backend.training.lifecycle import TrainingProductPort

from .commands import CommandName
from .errors import ApplicationError, require_trainer_identity
from .results import ChangedState, CommandResult, CommandStatus, ErrorType
from .training_runtime import TrainingCommandRuntimePort

_TERMINAL_NOTIFICATION_WAIT_SECONDS = 2.0
_WORKER_COMPLETION_WAIT_SECONDS = 21_600.0
_CLOSED_COMPLETION_MESSAGE = (
    "This application service is closed and cannot publish training completion."
)


def closed_completion_result(started: CommandResult) -> CommandResult:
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


def wait_for_completion(
    started: CommandResult,
    runtime: TrainingCommandRuntimePort,
    training: TrainingProductPort,
    retry_terminal_delivery: Callable[[], bool],
) -> str | Exception:
    """Wait outside both Study locks. Return failures for normal command handling."""
    generation = handoff_generation(started)

    def failure(message: str, **details: object) -> ApplicationError:
        return ApplicationError(
            message=message,
            error_type=ErrorType.TRAINING,
            recoverable=True,
            diagnostics={"training_failed": True, **details},
        )

    if generation is None:
        return failure(
            "Training terminal handoff identity is unavailable.",
            training_handoff_generation_invalid=True,
        )
    try:
        trainer_identity = require_trainer_identity(
            started.diagnostics.get("training_trainer_identity")
        ).strip()
        if not runtime.wait_for_training_completion(
            expected_trainer_identity=trainer_identity,
            expected_run=started.state.training.terminal_outcome.run,
            timeout=_WORKER_COMPLETION_WAIT_SECONDS,
        ):
            return failure("Training completion could not be verified.")

        def terminal_published() -> bool:
            return training.wait_for_terminal_notification(
                generation, timeout=_TERMINAL_NOTIFICATION_WAIT_SECONDS
            )

        if terminal_published() or (retry_terminal_delivery() and terminal_published()):
            return trainer_identity
        return failure(
            "Training terminal status could not be verified.",
            training_handoff_generation=generation,
        )
    except Exception as exc:
        return exc


def handoff_generation(result: CommandResult) -> int | None:
    """Return the exact positive terminal handoff identity, if valid."""
    generation = result.diagnostics.get("training_handoff_generation")
    return generation if type(generation) is int and generation > 0 else None


def verify_delivery(
    result: CommandResult, wait: Callable[[int], bool]
) -> CommandResult:
    """Require delivery for this run only, after releasing the startup lock."""
    generation = handoff_generation(result)
    if generation is not None and wait(generation):
        return result
    diagnostics = {**result.diagnostics, "background_delivery_incomplete": True}
    if generation is None:
        diagnostics["training_handoff_generation_invalid"] = True
        reason = (
            "Training completed, but its terminal handoff identity was unavailable."
        )
    else:
        reason = (
            "Training completed, but its final application updates "
            "could not be delivered. Retry after the application "
            "becomes idle."
        )
    return replace(
        result,
        status=CommandStatus.FAILED,
        message=reason,
        error_type=ErrorType.INTERNAL,
        recoverable=True,
        error_message=reason,
        diagnostics=diagnostics,
    )


def merge_result_envelopes(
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
