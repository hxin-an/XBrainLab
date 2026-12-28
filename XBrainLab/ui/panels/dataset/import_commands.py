"""Route Dataset import command responses to the originating modal and publication."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, cast

from PyQt6 import QtWidgets

from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    Command,
    CommandName,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
    SaveInterpretationRecipeCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.resource_preflight import (
    ResourcePreflightContractError,
    ResourcePreflightView,
)
from XBrainLab.backend.application.results import CommandResult, ErrorType
from XBrainLab.backend.application.view_publication import InterpretationReviewIdentity
from XBrainLab.backend.utils.public_diagnostics import (
    public_diagnostic_text,
    public_exception_message,
)
from XBrainLab.ui import application_capabilities as capabilities
from XBrainLab.ui.application_capabilities import (
    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
    CommandReviewContext,
)
from XBrainLab.ui.components import modal_presentation
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.components.user_error_presentation import (
    UnexpectedErrorContext,
    present_unexpected_error,
)
from XBrainLab.ui.interaction_outcome import InteractionOutcome, InteractionStatus

from .import_surface import ImportSurface, LoadingSession

_RESOURCE_COMMANDS = (
    ReviewInterpretationCommand,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ApplyInterpretationCommand,
)


@dataclass(frozen=True, slots=True)
class ImportCommand:
    """An exact request and destination, retained unchanged across resource checks."""

    command: Command
    on_result: Callable[[CommandResult], InteractionOutcome | None]
    error_title: str
    loading: LoadingSession | None = None
    expected_publication_generation: int | None = None
    on_error: Callable[[tuple], None] | None = None
    unexpected_error_context: UnexpectedErrorContext = (
        UnexpectedErrorContext.DATA_INTERPRETATION_REVIEW
    )

    def start(self, surface: ImportSurface) -> InteractionOutcome:
        def default_error(error: tuple) -> None:
            if isinstance(self.command, ApplyInterpretationCommand):
                surface.status("Dataset import failed · Review the import settings")
            present_unexpected_error(
                surface.panel,
                self.unexpected_error_context,
                error_info=error,
                title=self.error_title,
            )

        surface.show_stage(self.command, self.loading)
        # Even show() may deliver Stop before the worker starts.
        available = surface.available(self.loading)
        if available and capabilities.execute_application_command_async(
            surface.panel,
            self.command,
            on_result=lambda result: self._deliver(surface, result),
            on_error=self.on_error or default_error,
            busy_target=surface,
            expected_publication_generation=self.expected_publication_generation,
            on_operation_started=lambda op: surface.bind_operation(op, self.loading),
        ):
            return InteractionOutcome.accepted(
                "Data interpretation command was scheduled."
            )
        if surface.active_dialog(self.loading) is not None:
            surface.close_loading(self.loading)
        if not available:
            return InteractionOutcome.cancelled("Dataset import cancelled")
        modal_presentation.show_warning(
            surface.panel,
            "Interpretation Blocked",
            CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
        )
        return InteractionOutcome.blocked(CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE)

    def _deliver(
        self, surface: ImportSurface, result: CommandResult
    ) -> InteractionOutcome | None:
        cancelled = result.failed and result.error_type == ErrorType.CANCELLED
        if self.loading is not None and surface.active_dialog(self.loading) is None:
            # A user-cancelled edit may reopen its draft, never a superseded modal.
            if (
                cancelled
                and self.loading.dialog is None
                and surface.loading in (None, self.loading)
                and isinstance(
                    self.command,
                    (PreviewInterpretationCommand, ValidateInterpretationCommand),
                )
            ):
                return self.on_result(result)
            return InteractionOutcome.cancelled(
                "Data interpretation review was cancelled."
            )

        command = self.command
        if (
            not result.failed
            or cancelled
            or not isinstance(command, _RESOURCE_COMMANDS)
        ):
            return self.on_result(result)

        def retry(receipt: str) -> InteractionOutcome:
            confirmed = replace(
                command,
                resource_preflight_confirmed=True,
                resource_preflight_token=receipt,
            )
            return replace(self, command=confirmed).start(surface)

        resource = resource_preflight_outcome(
            surface, result, retry=retry, command=command.name
        )
        if resource is None:
            return self.on_result(result)
        if self.loading is not None or isinstance(
            command, PreviewInterpretationCommand
        ):
            surface.finish_preparation(resource, self.loading)
        return resource


def _challenge_token(
    surface: ImportSurface,
    result: CommandResult,
    command: CommandName,
    preflight: ResourcePreflightView,
) -> InteractionOutcome | str:
    challenge = preflight.challenge
    result_command = result.command_name.strip().lower()
    if challenge is None:
        if command == CommandName.APPLY_INTERPRETATION:
            surface.status("Dataset import blocked · Retry the import")
        message = (
            "The resource check could not be confirmed safely. "
            "Retry the import to run a fresh check."
        )
    elif (
        command.value != result_command
        or challenge.command_name.strip().lower() != result_command
    ):
        message = (
            "The resource confirmation did not match this import action. "
            "Retry the import to run a fresh check."
        )
    else:
        return challenge.challenge_id
    modal_presentation.show_error(surface.panel, "Dataset Resource Check", message)
    return InteractionOutcome.blocked(message)


def resource_preflight_outcome(
    surface: ImportSurface,
    result: CommandResult,
    *,
    retry: Callable[[str], InteractionOutcome],
    command: CommandName,
) -> InteractionOutcome | None:
    """Confirm resource warnings before scheduling a retry with its receipt."""
    applying = command == CommandName.APPLY_INTERPRETATION
    try:
        preflight = ResourcePreflightView.from_diagnostics(result.diagnostics)
    except ResourcePreflightContractError:
        return None
    if not preflight:
        return None
    risk_level = preflight.risk_level
    if risk_level == "blocking":
        message = preflight.message or result.message
        if applying:
            surface.status("Dataset import blocked · Check available memory")
        modal_presentation.show_error(surface.panel, "Dataset Resource Check", message)
        return InteractionOutcome.blocked(result.message if applying else message)
    if result.error_type != ErrorType.CONFIRMATION_REQUIRED or risk_level not in {
        "warning",
        "unknown",
    }:
        return None
    token = _challenge_token(surface, result, command, preflight)
    if isinstance(token, InteractionOutcome):
        return token
    return _confirm_retry(
        surface, preflight.message or result.message, token, applying, retry
    )


def _confirm_retry(
    surface: ImportSurface,
    message: str,
    token: str,
    applying: bool,
    retry: Callable[[str], InteractionOutcome],
) -> InteractionOutcome:
    if not modal_presentation.ask_confirmation(
        surface.panel,
        severity=AlertSeverity.WARNING,
        title="Dataset Resource Check",
        message=message
        + (
            "\n\nContinue importing this dataset?"
            if applying
            else "\n\nContinue building the import preview?"
        ),
        confirm_text="Continue",
        cancel_text="Cancel",
    ):
        if applying:
            surface.status("Dataset import cancelled")
            return InteractionOutcome.cancelled(
                "Dataset import was cancelled during the resource check."
            )
        return InteractionOutcome.cancelled(
            "Dataset import preview was cancelled during the resource check."
        )
    if applying:
        return surface.schedule_retry(
            lambda: retry(token),
            reopen_review=False,
        )
    if not surface.available():
        return InteractionOutcome.cancelled(
            "Dataset import preview was cancelled during the resource check."
        )
    retry_outcome = retry(token)
    if retry_outcome.status is not InteractionStatus.ACCEPTED:
        return retry_outcome
    return InteractionOutcome.accepted("Confirmed dataset preview was scheduled.")


def _recipe_context(
    surface: ImportSurface,
    identity: InterpretationReviewIdentity,
    interpretation_id: str | None,
) -> CommandReviewContext | None:
    publication = capabilities.get_application_view_publication(surface.panel)
    if publication is None or not publication.usable:
        return None
    current = publication.state.interpretation
    if (
        identity.scan_id != current.latest_scan_id
        or identity.candidate_id != current.latest_candidate_id
        or not interpretation_id
        or interpretation_id != current.latest_interpretation_id
    ):
        return None
    capability = capabilities.published_capability(
        publication, CommandName.SAVE_INTERPRETATION_RECIPE
    )
    if capability is None:
        return None
    return CommandReviewContext(
        capability=capability, publication_generation=publication.generation
    )


def save_recipe(
    surface: ImportSurface,
    identity: InterpretationReviewIdentity,
    interpretation_id: str | None,
) -> None:
    """On stale admission, allow one retry only for the very same applied data."""
    context = _recipe_context(surface, identity, interpretation_id)
    if context is None:
        modal_presentation.show_warning(
            surface.panel,
            "Review Recipe Save Again",
            "The applied interpretation is no longer available. "
            "Review the current import again.",
        )
        return
    if not context.capability.enabled:
        reason = capabilities.blocked_reason(
            context.capability,
            "Apply an interpretation before saving a recipe.",
        )
        modal_presentation.show_warning(surface.panel, "Recipe Save Blocked", reason)
        return

    recipe_path, _ = QtWidgets.QFileDialog.getSaveFileName(
        surface.panel,
        "Save Interpretation Recipe",
        "import_recipe.json",
        "JSON (*.json)",
    )
    if not recipe_path:
        return
    command = SaveInterpretationRecipeCommand(recipe_path=recipe_path)

    def dispatch(
        review: CommandReviewContext, *, allow_retry: bool
    ) -> InteractionOutcome:
        def finished(result: CommandResult) -> InteractionOutcome | None:
            if not result.failed:
                return None
            stale = capabilities.is_stale_publication_result(result)
            if allow_retry and stale:
                updated = _recipe_context(surface, identity, interpretation_id)
                if updated is not None and updated.capability.enabled:
                    return dispatch(updated, allow_retry=False)
            title = "Review Recipe Save Again" if stale else "Recipe not saved"
            modal_presentation.show_warning(surface.panel, title, result.message)
            return None

        return ImportCommand(
            command,
            on_result=finished,
            error_title="Recipe save failed",
            expected_publication_generation=review.publication_generation,
            unexpected_error_context=UnexpectedErrorContext.DATA_IMPORT_RECIPE_SAVE,
        ).start(surface)

    dispatch(context, allow_retry=True)


def _import_error_message(error: tuple, fallback: str) -> str:
    detail = error[1] if len(error) > 1 else None
    if issubclass(type(detail), OSError):
        # Keep the OS reason without reading filenames or custom exception methods.
        reason = cast(Any, OSError.strerror).__get__(detail)
        if type(reason) is str:
            detail = reason
    if type(detail) is str:
        return public_diagnostic_text(detail).strip() or fallback
    if issubclass(type(detail), BaseException):
        return public_exception_message(cast(BaseException, detail), fallback=fallback)
    return fallback


def review_worker_error(
    surface: ImportSurface, loading: LoadingSession | None, fallback: str, error: tuple
) -> None:
    message = _import_error_message(error, fallback)
    if loading is None:
        modal_presentation.show_warning(
            surface.panel,
            "Interpretation preview failed",
            "The import settings could not be revalidated.\n\n"
            f"{message}\n\nReopen Import EEG Data and review the current settings.",
        )
    surface.finish_preparation(
        InteractionOutcome.failed(message), loading, detail=message
    )


def command_failure(
    panel: Any,
    result: CommandResult,
    title: str,
    *,
    loading: LoadingSession | None = None,
) -> InteractionOutcome | None:
    if not result.failed:
        return None
    if loading is None:
        _show_failure(panel, result, title)
    return _failure_outcome(result)


def _show_failure(panel: Any, result: CommandResult, title: str) -> None:
    if capabilities.is_stale_publication_result(result):
        modal_presentation.show_warning(
            panel, "Review Data Import Again", result.message
        )
    else:
        modal_presentation.show_error(panel, title, result.message)


def _failure_outcome(result: CommandResult) -> InteractionOutcome:
    if result.recoverable:
        return InteractionOutcome.blocked(result.message)
    return InteractionOutcome.failed(result.message)


def apply_failure(surface: ImportSurface, result: CommandResult) -> InteractionOutcome:
    title = "Interpretation apply failed"
    preserved = result.diagnostics.get("state_preserved") is True
    if preserved and not capabilities.is_stale_publication_result(result):
        modal_presentation.show_error(
            surface.panel, title, result.message + "\n\nExisting data was preserved."
        )
        surface.status("Dataset import failed · Existing data preserved")
    else:
        _show_failure(surface.panel, result, title)
        surface.status("Dataset import failed · Review the import settings")
    return _failure_outcome(result)
