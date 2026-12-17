"""Focused UI workflow owner for Data Interpretation imports."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, cast

from PyQt6 import QtWidgets
from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtWidgets import QWidget

from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    CommandName,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.errors import ApplicationError, PreconditionError
from XBrainLab.backend.application.resource_preflight import (
    ResourcePreflightContractError,
    ResourcePreflightView,
)
from XBrainLab.backend.application.results import ErrorType
from XBrainLab.backend.application.view_publication import (
    ApplicationViewPublication,
    InterpretationReviewIdentity,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.public_diagnostics import (
    public_diagnostic_text,
    public_exception_message,
)
from XBrainLab.platform_paths import UserPaths
from XBrainLab.ui import application_capabilities as capabilities
from XBrainLab.ui.application_capabilities import (
    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
    CommandReviewContext,
    ControllerCompatibilityUnavailableError,
)
from XBrainLab.ui.async_command_runner import context_is_closing, qt_object_deleted
from XBrainLab.ui.components import modal_presentation
from XBrainLab.ui.components.modal_presentation import (
    AlertSeverity,
)
from XBrainLab.ui.components.user_error_presentation import (
    UnexpectedErrorContext,
    present_unexpected_error,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionContinuationLease,
    InteractionOutcome,
    current_interaction_completion,
    reserve_interaction_continuation,
)
from XBrainLab.ui.owned_operation_presenter import OwnedOperationPresenter
from XBrainLab.ui.panels.dataset.data_interpretation_ui_payload import (
    decision_reason,
    diagnostic_payload,
    merge_interpretation_choices,
    optional_payload_id,
)
from XBrainLab.ui.status import show_status_message


def _review_choices(payload: dict[str, Any]) -> dict[str, Any]:
    choices = payload.get("choices")
    if not isinstance(choices, dict):
        return {}
    return {str(key): value for key, value in choices.items()}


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


_RESOURCE_COMMANDS = (
    ReviewInterpretationCommand,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ApplyInterpretationCommand,
)


_DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE = (
    "Data interpretation availability is unavailable right now."
)


def _dataset_dialog_start_directory() -> str:
    paths = UserPaths()
    candidates = (paths.datasets, paths.data)
    return next((str(path) for path in candidates if path.is_dir()), "")


@dataclass(frozen=True)
class _InterpretationReviewState:
    scan: dict[str, Any]
    preview: dict[str, Any]
    candidate: dict[str, Any]
    decision: dict[str, Any]
    identity: InterpretationReviewIdentity

    def __post_init__(self) -> None:
        validated_candidate = optional_payload_id(self.decision, "candidate_id")
        if (
            validated_candidate is not None
            and validated_candidate != self.identity.candidate_id
        ):
            raise PreconditionError(
                "The validation decision belongs to a different import candidate. "
                "Review the current import again.",
                diagnostics={"stale_interpretation_review": True},
            )


@dataclass(frozen=True)
class _ReviewSource:
    """Original request, which may differ from the resolved scan (e.g. nested BIDS)."""

    path: str
    hint: str
    labels: tuple[str, ...] = ()


@dataclass(slots=True, eq=False)
class _LoadingSession:
    """UI-only identity for one visible import loading surface.

    ApplicationService remains the owner of command state and cancellation.
    The dialog keeps the last verified publication for manual Retry.
    """

    dialog: Any
    operation_id: str | None = None
    retry_identity: InterpretationReviewIdentity | None = None


class DataInterpretationActionCoordinator:
    """Own scan, review, preview, validate, apply, and recipe UI flow."""

    def __init__(self, panel: Any) -> None:
        self.panel = panel
        self._loading_session: _LoadingSession | None = None
        self._closing_review_dialogs: set[QObject] = set()
        self._operation_presenter: OwnedOperationPresenter | None = None
        self._busy_control: tuple[Any, bool] | None = None

    def _open_loading_dialog(
        self,
        *,
        initial_step: str,
        retry: Callable[[], Any],
    ) -> _LoadingSession:
        self._close_loading_dialog()
        from XBrainLab.ui.dialogs.dataset.data_interpretation_loading_dialog import (  # noqa: PLC0415
            DataInterpretationLoadingDialog,
        )

        dialog = DataInterpretationLoadingDialog(
            self._loading_dialog_parent(),
            initial_step=initial_step,
        )
        session = _LoadingSession(dialog=dialog)
        self._loading_session = session
        dialog.rejected.connect(lambda: self._cancel_loading_dialog(session))
        dialog.retry_requested.connect(
            lambda: retry()
            if self._active_loading_dialog(session) is not None
            else None
        )
        dialog.show()
        return session

    def _loading_dialog_parent(self) -> Any | None:
        """Keep the modal surface independent from the disabled busy panel."""
        window_getter = getattr(self.panel, "window", None)
        if not callable(window_getter):
            return None
        try:
            top_level = window_getter()
        except RuntimeError:
            return None
        return top_level if top_level is not self.panel else None

    def _active_loading_dialog(self, session: _LoadingSession | None) -> Any | None:
        """Return only the uncancelled dialog owned by this command."""
        if session is None or session is not self._loading_session:
            return None
        dialog = session.dialog
        if dialog is None or qt_object_deleted(dialog) or dialog.cancelled_by_user:
            return None
        return dialog

    def _cancel_loading_dialog(self, session: _LoadingSession) -> None:
        if session is not self._loading_session or session.dialog is None:
            return
        # request_cancel() refreshes the presenter synchronously. Detach first
        # so even a terminal signal delivered inside that call settles this session.
        dialog = session.dialog
        session.dialog = None
        dialog.deleteLater()
        operation_id = session.operation_id
        cancel_requested = False
        if operation_id is not None:
            presenter = self._operation_presenter
            if presenter is not None and presenter.active_operation_id == operation_id:
                cancel_requested = presenter.request_cancel()
            else:
                cancel_requested = capabilities.cancel_application_operation(
                    self.panel,
                    operation_id,
                )
        if not cancel_requested and self._loading_session is session:
            self._loading_session = None

    @property
    def is_busy(self) -> bool:
        """Whether the shared async import lease still fences Dataset mutations."""
        return self._busy_control is not None

    def set_busy(self, busy: bool) -> None:
        """Fence table edits while leaving the operation's Cancel button enabled."""
        if self.is_busy == busy:
            return
        sidebar = getattr(self.panel, "sidebar", None)
        if busy:
            if sidebar is None:
                self._busy_control = (self.panel, True)
                set_busy = getattr(self.panel, "set_busy", None)
                if callable(set_busy):
                    set_busy(True)
                return
            table = getattr(self.panel, "table", None)
            self._busy_control = (table, table is not None and table.isEnabled())
            if table is not None:
                table.setEnabled(False)
        elif self._busy_control is not None:
            control, was_enabled = self._busy_control
            self._busy_control = None
            if control is self.panel:
                set_busy = getattr(control, "set_busy", None)
                if callable(set_busy):
                    set_busy(False)
            elif control is not None and not qt_object_deleted(control):
                control.setEnabled(was_enabled)
        if sidebar is not None and not qt_object_deleted(sidebar):
            # Capabilities may have changed while the command was running.
            sidebar.update_sidebar()

    def _ensure_operation_presenter(self) -> OwnedOperationPresenter | None:
        if self._operation_presenter is not None:
            return self._operation_presenter
        sidebar = getattr(self.panel, "sidebar", None)
        cancel_button = getattr(sidebar, "import_cancel_btn", None)
        if cancel_button is None or not isinstance(self.panel, QWidget):
            return None
        self._operation_presenter = OwnedOperationPresenter(
            self.panel,
            cancel_button=cancel_button,
        )
        self._operation_presenter.terminal.connect(
            self._handle_owned_operation_terminal
        )
        self._operation_presenter.snapshot_updated.connect(
            self._present_loading_operation_snapshot
        )
        return self._operation_presenter

    def _handle_owned_operation_terminal(
        self,
        operation_id: str,
        phase: str,
    ) -> None:
        """Settle cancellation initiated from the modal import surface."""
        session = self._loading_session
        if (
            session is None
            or session.dialog is not None
            or operation_id != session.operation_id
        ):
            return
        self._loading_session = None
        if phase == "cancelled":
            self._show_status("Dataset import cancelled")

    def _close_loading_dialog(self, expected: _LoadingSession | None = None) -> None:
        session = self._loading_session
        if session is None or (expected is not None and session is not expected):
            return
        dialog = session.dialog
        self._loading_session = None
        if dialog is None or qt_object_deleted(dialog):
            return
        dialog.accept()
        dialog.deleteLater()

    def _show_loading_error(self, session: _LoadingSession, message: str) -> None:
        dialog = self._active_loading_dialog(session)
        if dialog is None:
            return
        dialog.show_error(message)

    def _show_status(self, message: str, timeout_ms: int = 7000) -> None:
        show_status_message(self.panel, message, timeout_ms)

    def import_data(self) -> InteractionOutcome:
        """Scan, preview, validate, and apply an EEG data interpretation."""
        scan_capability = capabilities.get_command_capability(
            self.panel, CommandName.SCAN_SOURCE
        )
        if scan_capability is None or not scan_capability.enabled:
            message = (
                _DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE
                if scan_capability is None
                else capabilities.blocked_reason(
                    scan_capability, "Data interpretation is not available right now."
                )
            )
            modal_presentation.show_warning(
                self.panel, "Interpretation Blocked", message
            )
            return InteractionOutcome.blocked(message)

        from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (  # noqa: PLC0415
            EegSourceChooserDialog,
        )

        chooser = EegSourceChooserDialog(
            self.panel,
            start_directory=_dataset_dialog_start_directory(),
        )
        if not chooser.exec() or not self._import_context_is_available():
            return InteractionOutcome.cancelled("No EEG source was selected.")
        selection = chooser.get_result()
        if selection is None or not selection.paths:
            return InteractionOutcome.cancelled("No EEG source was selected.")

        try:
            if selection.kind == "files":
                return self._run_data_interpretation_import(
                    list(selection.paths), source_hint="file"
                )
            return self._start_source_classification_async(str(selection.paths[0]))
        except Exception:
            message = present_unexpected_error(
                self.panel,
                UnexpectedErrorContext.DATA_IMPORT,
            )
            return InteractionOutcome.failed(message)

    def review_current_import(
        self,
        *,
        initial_step: str = "Review and Import",
        expected_identity: InterpretationReviewIdentity | None = None,
    ) -> InteractionOutcome:
        """Reopen the exact backend-published review without rescanning files."""
        if expected_identity is not None and not isinstance(
            expected_identity,
            InterpretationReviewIdentity,
        ):
            raise TypeError("Expected interpretation review identity must be typed.")
        try:
            publication, identity = self._read_interpretation_review(expected_identity)
        except (ApplicationError, ControllerCompatibilityUnavailableError) as exc:
            message = str(exc)
            modal_presentation.show_warning(
                self.panel,
                "Import review unavailable",
                message,
            )
            return InteractionOutcome.blocked(message)

        try:
            source = _ReviewSource(
                str(publication["source_path"]),
                str(publication.get("source_hint") or "auto"),
                tuple(
                    str(item)
                    for item in publication.get("label_sources", [])
                    if str(item).strip()
                ),
            )
            choices = dict(publication.get("choices") or {})
            review_state = _InterpretationReviewState(
                scan=dict(publication["scan_result"]),
                preview=dict(publication["preview"]),
                candidate=dict(publication["candidate"]),
                decision=dict(publication["validation_decision"]),
                identity=identity,
            )
        except PreconditionError as exc:
            modal_presentation.show_warning(
                self.panel, "Import review unavailable", str(exc)
            )
            return InteractionOutcome.blocked(str(exc))
        except (KeyError, TypeError, ValueError):
            message = present_unexpected_error(
                self.panel,
                UnexpectedErrorContext.DATA_IMPORT_REVIEW,
            )
            return InteractionOutcome.failed(message)

        return self._continue_data_interpretation_import(
            source=source,
            choices=choices,
            review_state=review_state,
            initial_step=initial_step,
        )

    def _read_interpretation_review(
        self,
        expected_identity: InterpretationReviewIdentity | None,
    ) -> tuple[dict[str, Any], InterpretationReviewIdentity]:
        runtime = capabilities.application_ui_runtime(self.panel)
        if runtime is None:
            raise ControllerCompatibilityUnavailableError(
                "The Data Import review runtime is unavailable."
            )

        publication_before = runtime.get_view_publication()
        if expected_identity is None:
            expected_identity = self._identity_from_publication(publication_before)
        expected_identity.require_publication(publication_before)
        review = runtime.get_interpretation_review(expected_identity=expected_identity)
        expected_identity.require_payload(review)
        expected_identity.require_publication(runtime.get_view_publication())
        return dict(review), expected_identity

    @staticmethod
    def _identity_from_publication(
        publication: object,
    ) -> InterpretationReviewIdentity:
        if isinstance(publication, ApplicationViewPublication) and publication.usable:
            interpretation = publication.state.interpretation
            if (
                isinstance(interpretation.latest_scan_id, str)
                and interpretation.latest_scan_id.strip()
                and isinstance(interpretation.latest_candidate_id, str)
                and interpretation.latest_candidate_id.strip()
            ):
                return InterpretationReviewIdentity(
                    publication_generation=publication.generation,
                    scan_id=interpretation.latest_scan_id,
                    candidate_id=interpretation.latest_candidate_id,
                )
        raise PreconditionError(
            "The Data Import review identity could not be verified. Refresh the "
            "review and try again.",
            diagnostics={"stale_interpretation_review": True},
        )

    def _start_source_classification_async(
        self,
        source_path: str,
    ) -> InteractionOutcome:
        """Classify one detached path, then enter the existing owned flow."""

        def _handle_classification(result) -> InteractionOutcome:
            if result.failed and result.error_type == ErrorType.CANCELLED:
                self._show_status("Dataset import cancelled")
                return InteractionOutcome.cancelled(result.message)
            failure = self._command_failure(result, "EEG source discovery failed")
            if failure is not None:
                return failure
            diagnostics = getattr(result, "diagnostics", {})
            if not isinstance(diagnostics, dict):
                diagnostics = {}
            source_kind = str(diagnostics.get("source_kind") or "").strip()
            if source_kind == "bids":
                catalog = diagnostics.get("bids_subject_catalog")
                if not isinstance(catalog, dict):
                    return InteractionOutcome.failed(
                        "BIDS subject catalog was unavailable."
                    )
                return self._present_bids_subject_catalog(source_path, catalog)
            if source_kind not in {"file", "folder"}:
                return InteractionOutcome.failed(
                    "The selected EEG source type could not be determined."
                )
            return self._run_data_interpretation_import(
                [source_path],
                source_hint=source_kind,
            )

        self._show_status("Checking EEG source…")
        return self._execute_interpretation_command_async(
            ScanSourceCommand(
                source_path=source_path,
                source_hint="auto",
                catalog_only=True,
            ),
            on_result=_handle_classification,
            error_title="EEG source discovery failed",
            unexpected_error_context=UnexpectedErrorContext.DATA_IMPORT,
        )

    def _present_bids_subject_catalog(
        self,
        source_path: str,
        catalog: dict[str, Any],
    ) -> InteractionOutcome:
        """Reuse the bounded BIDS subject decision for a classified source."""
        if (
            not list(catalog.get("subjects") or [])
            or int(catalog.get("eeg_file_count") or 0) <= 0
        ):
            message = "No importable BIDS subjects were found in this folder."
            modal_presentation.show_warning(
                self.panel,
                "No BIDS subjects found",
                message,
            )
            return InteractionOutcome.blocked(message)

        from XBrainLab.ui.dialogs.dataset.bids_subject_selection_dialog import (  # noqa: PLC0415
            BidsSubjectSelectionDialog,
        )

        dialog = BidsSubjectSelectionDialog(self.panel, catalog=catalog)
        if not dialog.exec() or not self._import_context_is_available():
            return InteractionOutcome.cancelled("BIDS subject selection was cancelled.")
        selected_subjects = [
            str(value).strip()
            for value in list(dialog.get_result() or [])
            if str(value).strip()
        ]
        if not selected_subjects:
            return InteractionOutcome.blocked(
                "Select at least one BIDS subject before continuing."
            )
        return self._run_data_interpretation_import(
            [source_path],
            source_hint="bids",
            initial_choices={"selected_bids_subjects": selected_subjects},
        )

    def reload_interpretation_recipe(self) -> None:
        """Reload a saved import recipe, preview it, and apply after review."""
        review_context = capabilities.get_command_review_context(
            self.panel,
            CommandName.RELOAD_INTERPRETATION_RECIPE,
        )
        if review_context is None or review_context.capability is None:
            modal_presentation.show_warning(
                self.panel,
                "Recipe Reload Blocked",
                _DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE,
            )
            return
        if not review_context.capability.enabled:
            modal_presentation.show_warning(
                self.panel,
                "Recipe Reload Blocked",
                capabilities.blocked_reason(
                    review_context.capability,
                    "Recipe reload is not available right now.",
                ),
            )
            return
        recipe_path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self.panel,
            "Choose Import Recipe",
            "",
            "Import Recipe (*.json);;JSON (*.json)",
        )
        if not recipe_path:
            return

        self._execute_interpretation_command_async(
            ReloadInterpretationRecipeCommand(recipe_path=recipe_path),
            on_result=self._continue_reloaded_interpretation_recipe,
            error_title="Recipe reload failed",
            expected_publication_generation=review_context.publication_generation,
            unexpected_error_context=UnexpectedErrorContext.DATA_IMPORT_RECIPE_RELOAD,
        )

    def _continue_reloaded_interpretation_recipe(
        self, reload_result: Any
    ) -> InteractionOutcome | None:
        """Open the recipe review after its backend state is ready."""
        if self._command_failure(reload_result, "Recipe reload failed") is not None:
            return None
        try:
            review_state = self._review_state_from_review_result(reload_result)
        except (ApplicationError, ControllerCompatibilityUnavailableError) as exc:
            modal_presentation.show_warning(
                self.panel,
                "Import review changed",
                str(exc),
            )
            return None
        scan = review_state.scan
        return self._continue_data_interpretation_import(
            source=_ReviewSource(
                scan["source_path"], scan["source_hint"], tuple(scan["label_sources"])
            ),
            choices=_review_choices(review_state.candidate),
            review_state=review_state,
        )

    def _run_data_interpretation_import(
        self,
        filepaths: list[str],
        *,
        source_hint: str = "auto",
        initial_choices: dict[str, Any] | None = None,
    ) -> InteractionOutcome:
        """Run the Data Interpretation command sequence for selected files."""
        source_path, choices = self._interpretation_source_and_choices(filepaths)
        if initial_choices:
            choices = merge_interpretation_choices(
                choices,
                dict(initial_choices),
            )
        return self._prepare_review_async(
            source=_ReviewSource(source_path, source_hint), choices=choices
        )

    def _continue_data_interpretation_import(
        self,
        *,
        source: _ReviewSource,
        choices: dict[str, Any],
        review_state: _InterpretationReviewState,
        initial_step: str = "",
        loading: _LoadingSession | None = None,
        pending_identity: InterpretationReviewIdentity | None = None,
    ) -> InteractionOutcome:
        # A cancelled Validate can leave a newer preview without a decision.
        # Keep the last validated presentation and the user's edits visible,
        # but revalidate against that newer publication before any Apply.
        dialog_kwargs: dict[str, Any] = {
            "scan_result": review_state.scan,
            "preview": review_state.preview,
            "validation_decision": review_state.decision,
            "choices": dict(choices),
        }
        # The public summary abbreviates file names. Use the same candidate's
        # metadata rows for editing so same-named recordings retain their identities.
        metadata = review_state.candidate.get("metadata")
        if metadata:
            dialog_kwargs["preview"] = {
                **review_state.preview,
                "metadata_preview": metadata,
            }
        if initial_step:
            dialog_kwargs["initial_step"] = initial_step
        from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (  # noqa: PLC0415
            DataInterpretationPreviewDialog,
        )

        try:
            dialog = DataInterpretationPreviewDialog(self.panel, **dialog_kwargs)
        except Exception:
            if loading is None:
                raise
            logger.exception("Could not construct the Data Import preview")
            message = "The import review could not be displayed. Try again."
            self._show_loading_error(loading, message)
            return InteractionOutcome.failed(message)
        cancelled = self._exec_review_dialog(dialog, loading)
        if cancelled is not None:
            return cancelled

        raw_dialog_result = dialog.get_result()
        dialog_result = (
            dict(raw_dialog_result) if isinstance(raw_dialog_result, dict) else {}
        )
        return self._close_accepted_review(
            dialog,
            lambda: self._resume_interpretation_review_async(
                source=source,
                choices=choices,
                review_state=review_state,
                dialog_result=dialog_result,
                pending_identity=pending_identity,
            ),
        )

    def _exec_review_dialog(
        self,
        dialog: Any,
        loading: _LoadingSession | None,
    ) -> InteractionOutcome | None:
        """Show the wizard before releasing its loading surface, without a gap."""

        def available() -> bool:
            return not qt_object_deleted(dialog) and self._import_context_is_available(
                loading
            )

        ready = available()
        if ready and loading is not None:
            dialog.show()
            # show() may synchronously deliver cancellation or start shutdown.
            ready = available()
        if not ready and not qt_object_deleted(dialog):
            dialog.deleteLater()
        if self._active_loading_dialog(loading) is not None:
            self._close_loading_dialog(loading)
        if not ready:
            return InteractionOutcome.cancelled(
                "Data interpretation preview was cancelled."
            )
        if dialog.exec():
            return None
        dialog.deleteLater()
        return InteractionOutcome.cancelled("Data interpretation review was cancelled.")

    def _close_accepted_review(
        self,
        dialog: QObject,
        proceed: Callable[[], InteractionOutcome],
    ) -> InteractionOutcome:
        """End this modal lifecycle before another command or resource prompt."""
        # Stop can end the bound session inside exec(). A refused lease must
        # never turn that handoff into an independent desktop command.
        continuation = reserve_interaction_continuation()
        if continuation is None and current_interaction_completion() is not None:
            dialog.deleteLater()
            return InteractionOutcome.cancelled(
                "Data interpretation review was cancelled."
            )

        def _review_dialog_destroyed(*_args: object) -> None:
            if dialog not in self._closing_review_dialogs:
                return
            self._closing_review_dialogs.remove(dialog)
            self._queue_import_continuation(
                continuation,
                proceed,
                closed_message=(
                    "The dataset surface closed before the review could continue."
                ),
                failed_message="The accepted dataset review could not continue.",
            )

        # Qt parenting retains the C++ widget, but cyclic GC can collect its
        # Python wrapper and disconnect Python slots before DeferredDelete.
        # Keep the wrapper rooted until its destruction delivers the handoff.
        self._closing_review_dialogs.add(dialog)
        try:
            dialog.destroyed.connect(_review_dialog_destroyed)
            dialog.deleteLater()
        except Exception:
            self._closing_review_dialogs.discard(dialog)
            logger.exception("Could not close the accepted dataset review")
            message = "The accepted dataset review could not be closed safely."
            if continuation is not None:
                continuation.fail(message)
            self._show_status("Dataset import failed · Review the import settings")
            return InteractionOutcome.failed(message)
        return InteractionOutcome.accepted(
            "Dataset import will continue after the review closes."
        )

    def _resume_interpretation_review_async(
        self,
        *,
        source: _ReviewSource,
        choices: dict[str, Any],
        review_state: _InterpretationReviewState,
        dialog_result: dict[str, Any],
        pending_identity: InterpretationReviewIdentity | None = None,
    ) -> InteractionOutcome:
        """Rescan changed sources or revalidate edits before allowing Apply."""
        updated = merge_interpretation_choices(choices, _review_choices(dialog_result))
        resume_step = str(dialog_result.get("resume_step") or "").strip()
        next_sources = source.labels
        raw_sources = dialog_result.get("label_sources")
        if dialog_result.get("label_sources_changed") and isinstance(raw_sources, list):
            from XBrainLab.backend.load_data.choices import (  # noqa: PLC0415
                choice_strings,
            )

            next_sources = tuple(choice_strings(raw_sources))
        restore_unscanned_labels = (
            resume_step == "Load Labels" and not review_state.scan.get("label_carriers")
        )
        sources_changed = next_sources != source.labels
        if sources_changed or restore_unscanned_labels:
            if sources_changed:
                updated = self._choices_after_label_source_change(updated)
            return self._prepare_review_async(
                source=replace(source, labels=next_sources),
                choices=updated,
                initial_step=resume_step,
                pending_identity=pending_identity or review_state.identity,
            )
        if resume_step and resume_step not in {
            "Load Labels",
            "Match Labels",
            "Review and Import",
        }:
            return InteractionOutcome.blocked(
                "The requested review step is unavailable."
            )
        if resume_step or updated != choices or pending_identity is not None:
            return self._prepare_review_async(
                source=source,
                choices=updated,
                review_state=review_state,
                initial_step=resume_step or None,
                pending_identity=pending_identity,
            )
        if str(review_state.decision.get("decision")) == "blocked":
            if dialog_result.get("confirmed") is True:
                self._show_status("Dataset import blocked · Review the import settings")
            return InteractionOutcome.blocked(decision_reason(review_state.decision))

        return self._apply_interpretation_async(
            review_state,
            dialog_result,
            retry_cancelled_apply=lambda: self.review_current_import(
                initial_step="Review and Import",
                expected_identity=review_state.identity,
            ),
        )

    def _import_context_is_available(
        self, loading: _LoadingSession | None = None
    ) -> bool:
        """A nested modal loop may have delivered Stop or begun shutdown."""
        session = current_interaction_completion()
        if session is not None and session.is_terminal:
            return False
        if isinstance(self.panel, QObject) and context_is_closing(self.panel):
            return False
        return loading is None or self._active_loading_dialog(loading) is not None

    def _execute_interpretation_command_async(
        self,
        command,
        *,
        on_result: Callable[[Any], InteractionOutcome | None],
        error_title: str,
        loading: _LoadingSession | None = None,
        expected_publication_generation: int | None = None,
        on_error: Callable[[tuple], None] | None = None,
        unexpected_error_context: UnexpectedErrorContext = (
            UnexpectedErrorContext.DATA_INTERPRETATION_REVIEW
        ),
    ) -> InteractionOutcome:
        """Dispatch one wizard command and continue from its Qt result callback."""

        def default_error(error: tuple) -> None:
            present_unexpected_error(
                self.panel,
                unexpected_error_context,
                error_info=error,
                title=error_title,
            )

        def deliver(result) -> InteractionOutcome | None:
            # A detached loader may still deliver cancellation for its draft.
            # Never reopen it over another import or act on a late success.
            cancelled = result.failed and result.error_type == ErrorType.CANCELLED
            if loading is not None and self._active_loading_dialog(loading) is None:
                if (
                    cancelled
                    and loading.dialog is None
                    and (
                        self._loading_session is None
                        or self._loading_session is loading
                    )
                    and isinstance(
                        command,
                        (PreviewInterpretationCommand, ValidateInterpretationCommand),
                    )
                ):
                    return on_result(result)
                return InteractionOutcome.cancelled(
                    "Data interpretation review was cancelled."
                )
            if (
                not result.failed
                or cancelled
                or not isinstance(command, _RESOURCE_COMMANDS)
            ):
                return on_result(result)
            resource = self._resource_preflight_outcome(
                result, retry=dispatch, command=command.name
            )
            if resource is None:
                return on_result(result)
            if loading is not None or isinstance(command, PreviewInterpretationCommand):
                self._finish_review_preparation(resource, loading)
            return resource

        def dispatch(receipt: str | None = None) -> InteractionOutcome:
            # Resource confirmation always repeats the original request and
            # generation, independently of the loading dialog's manual Retry.
            request = command
            if receipt is not None:
                request = replace(
                    command,
                    resource_preflight_confirmed=True,
                    resource_preflight_token=receipt,
                )
            self._show_review_stage(request, loading)
            # Even loading.show() may deliver Stop before we reach the runner.
            available = self._import_context_is_available(loading)
            if available and capabilities.execute_application_command_async(
                self.panel,
                request,
                on_result=deliver,
                on_error=on_error if on_error is not None else default_error,
                # The coordinator's narrow busy surface fences every Dataset
                # mutation while keeping the visible owned-operation Cancel button
                # operable.  Passing the panel itself would disable Cancel as a Qt
                # child and make a cancellable Apply impossible to stop.
                busy_target=self,
                expected_publication_generation=expected_publication_generation,
                on_operation_started=lambda op: self._bind_loading_operation(
                    op, loading
                ),
            ):
                return InteractionOutcome.accepted(
                    "Data interpretation command was scheduled."
                )
            if self._active_loading_dialog(loading) is not None:
                self._close_loading_dialog(loading)
            if not available:
                return InteractionOutcome.cancelled("Dataset import cancelled")
            modal_presentation.show_warning(
                self.panel,
                "Interpretation Blocked",
                CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
            )
            return InteractionOutcome.blocked(
                CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
            )

        return dispatch()

    def _show_review_stage(self, command, loading: _LoadingSession | None) -> None:
        """Keep the panel and the loader on the same stage during retries."""
        dialog = self._active_loading_dialog(loading)
        if isinstance(command, ReviewInterpretationCommand):
            if dialog is not None:
                dialog.set_stage(
                    "Preparing selected EEG data",
                    "Scanning the selected EEG data and nearby label files.",
                )
            self._show_status("Preparing selected EEG data...")
        elif (
            isinstance(command, PreviewInterpretationCommand)
            and dialog is not None
            and not command.resource_preflight_confirmed
        ):
            dialog.set_stage(
                "Checking selected EEG data",
                "Checking the selected label values and EEG events.",
            )

    def _bind_loading_operation(
        self, operation_id: str, loading: _LoadingSession | None
    ) -> None:
        presenter = self._ensure_operation_presenter()
        if presenter is not None:
            presenter.bind(operation_id, stage="Preparing selected EEG data")
        session = self._loading_session
        if session is not None and session is loading and session.dialog is not None:
            session.operation_id = operation_id
            sidebar = getattr(self.panel, "sidebar", None)
            cancel_button = getattr(sidebar, "import_cancel_btn", None)
            if cancel_button is not None:
                cancel_button.setVisible(False)
            session.dialog.set_operation(operation_id)

    def _present_loading_operation_snapshot(
        self,
        operation_id: str,
        snapshot: Any,
    ) -> None:
        """Mirror the presenter's one snapshot into the active modal only."""
        session = self._loading_session
        if (
            session is None
            or session.operation_id != operation_id
            or session.dialog is None
        ):
            return
        raw_phase = getattr(snapshot, "phase", "running")
        phase = str(getattr(raw_phase, "value", raw_phase))
        raw_kind = getattr(snapshot, "kind", "")
        session.dialog.set_operation(
            operation_id,
            kind=str(getattr(raw_kind, "value", raw_kind) or ""),
            phase=phase,
            cancelling=bool(getattr(snapshot, "cancel_requested", False))
            or phase == "cancelling",
        )

    def _prepare_review_async(
        self,
        *,
        source: _ReviewSource,
        choices: dict[str, Any],
        initial_step: str | None = "",
        review_state: _InterpretationReviewState | None = None,
        pending_identity: InterpretationReviewIdentity | None = None,
    ) -> InteractionOutcome:
        """Scan a new source or preview edits to an admitted scan before review.

        A final edit (no resume step) uses the presenter without a loading dialog.
        The draft stays on the last validated review. Retry follows each verified
        publication, including a preview whose validation failed or was cancelled.
        """
        loading: _LoadingSession | None = None

        def handle(
            result,
            *,
            identity: InterpretationReviewIdentity | None,
            title: str,
            preview: _InterpretationReviewState | None = None,
        ) -> InteractionOutcome:
            if (
                review_state
                and result.failed
                and result.error_type == ErrorType.CANCELLED
            ):
                if loading is not None:
                    self._close_loading_dialog(loading)
                draft = dict(choices)
                if initial_step == "Load Labels":
                    # The preserved preview still represents a skipped-label candidate.
                    draft["skip_labels"] = True
                return self._schedule_cancelled_review_reopen(
                    partial(
                        self._continue_data_interpretation_import,
                        source=source,
                        choices=draft,
                        review_state=review_state,
                        initial_step=initial_step or "Review and Import",
                        pending_identity=identity,
                    ),
                    cancelled_message="The operation was cancelled.",
                )
            failure = self._command_failure(result, title, loading=loading)
            if failure is not None:
                return self._finish_review_preparation(
                    failure, loading, detail=result.message
                )
            try:
                state = self._review_state_from_review_result(
                    result,
                    scan=review_state.scan if review_state else None,
                    validated_preview=preview,
                )
            except (ApplicationError, ControllerCompatibilityUnavailableError) as exc:
                if loading is None:
                    modal_presentation.show_warning(
                        self.panel, "Import review changed", str(exc)
                    )
                return self._finish_review_preparation(
                    InteractionOutcome.blocked(str(exc)), loading, detail=str(exc)
                )

            if loading is not None:
                loading.retry_identity = state.identity
            if review_state and preview is None:
                return dispatch(state)
            step = self._review_step_after_preparation(
                state.decision, initial_step, edited=review_state is not None
            )
            return self._continue_data_interpretation_import(
                source=source,
                choices=dict(choices),
                review_state=state,
                initial_step=step,
                loading=loading,
            )

        def dispatch(
            preview: _InterpretationReviewState | None = None,
        ) -> InteractionOutcome:
            request: (
                ReviewInterpretationCommand
                | PreviewInterpretationCommand
                | ValidateInterpretationCommand
            )
            identity = (loading.retry_identity if loading else None) or pending_identity
            if preview is not None:
                identity = preview.identity
                request = ValidateInterpretationCommand(
                    candidate_id=identity.candidate_id
                )
                error_title = "Interpretation validation failed"
                message = "The import preview could not be validated."
            elif review_state is not None:
                identity = identity or review_state.identity
                request = PreviewInterpretationCommand(
                    scan_id=identity.scan_id, choices=choices
                )
                error_title = "Interpretation preview failed"
                message = "The import preview could not be updated."
            else:
                request = ReviewInterpretationCommand(
                    source_path=source.path,
                    source_hint=source.hint,
                    label_sources=list(source.labels),
                    choices=choices,
                )
                error_title = "Interpretation review failed"
                message = "The import review failed."
            started = self._execute_interpretation_command_async(
                request,
                on_result=partial(
                    handle, identity=identity, preview=preview, title=error_title
                ),
                loading=loading,
                expected_publication_generation=identity.publication_generation
                if identity
                else None,
                error_title=error_title,
                on_error=partial(self._review_worker_error, loading, message),
            )
            return self._finish_review_preparation(started, loading)

        if initial_step is not None:
            loading = self._open_loading_dialog(
                initial_step=initial_step, retry=dispatch
            )
        return dispatch()

    def _review_worker_error(
        self, loading: _LoadingSession | None, fallback: str, error: tuple
    ) -> None:
        message = _import_error_message(error, fallback)
        if loading is None:
            modal_presentation.show_warning(
                self.panel,
                "Interpretation preview failed",
                "The import settings could not be revalidated.\n\n"
                f"{message}\n\nReopen Import EEG Data and review the current settings.",
            )
        self._finish_review_preparation(
            InteractionOutcome.failed(message), loading, detail=message
        )

    def _review_step_after_preparation(
        self, decision: dict[str, Any], initial_step: str | None, *, edited: bool
    ) -> str:
        """Choose the next wizard task from the fresh typed decision only."""
        if not edited:
            self._show_status("Import review ready.")
            return initial_step or ""
        if initial_step is None:
            return "Review and Import"
        from XBrainLab.ui.dialogs.dataset.review_import_presenter import (  # noqa: PLC0415
            adapt_serialized_validation_decision,
        )

        step = "Review and Import"
        if initial_step == "Load Labels":
            step = initial_step
        else:
            review = adapt_serialized_validation_decision(decision)
            if review.is_valid and review.decision == "blocked":
                blocked_items = review.items_with_severity("blocked")
                if blocked_items:
                    step = blocked_items[0].target_step
        self._show_status(f"Import review updated · Continue in {step}")
        return step

    def _finish_review_preparation(
        self,
        outcome: InteractionOutcome,
        loading: _LoadingSession | None,
        *,
        detail: str | None = None,
    ) -> InteractionOutcome:
        # The modal retains multiline detail; the interaction outcome is single-line.
        if loading is not None:
            if outcome.status.value == "cancelled":
                self._close_loading_dialog(loading)
            elif outcome.status.value in {"blocked", "failed"}:
                self._show_loading_error(
                    loading, detail if detail is not None else outcome.message
                )
        elif outcome.status.value == "cancelled":
            self._show_status("Dataset import cancelled")
        elif outcome.status.value == "blocked":
            self._show_status("Dataset import blocked · Review the import settings")
        elif outcome.status.value == "failed":
            self._show_status("Dataset import failed · Review the import settings")
        return outcome

    def _schedule_cancelled_review_reopen(
        self,
        retry: Callable[[], InteractionOutcome] | None,
        *,
        cancelled_message: str,
    ) -> InteractionOutcome:
        """Reopen one preserved review after the current Qt callback settles."""
        self._show_status("Dataset import cancelled · Review preserved")
        if retry is None:
            return InteractionOutcome.cancelled(cancelled_message)

        return self._schedule_import_retry(retry, reopen_review=True)

    def _schedule_import_retry(
        self,
        retry: Callable[[], InteractionOutcome],
        *,
        reopen_review: bool,
    ) -> InteractionOutcome:
        """Transfer the interaction lease before the current command settles."""
        continuation = reserve_interaction_continuation()
        if continuation is None and current_interaction_completion() is not None:
            return InteractionOutcome.cancelled("Dataset import cancelled")
        failure = self._queue_import_continuation(
            continuation,
            retry,
            closed_message=(
                "XBrainLab started closing before the preserved dataset "
                "review could reopen."
                if reopen_review
                else "The dataset surface closed before the confirmed "
                "import retry could start."
            ),
            failed_message=(
                "The preserved dataset review could not be reopened."
                if reopen_review
                else "The confirmed dataset import retry could not be started."
            ),
        )
        if failure is not None:
            return failure
        return InteractionOutcome.accepted(
            "Dataset import was cancelled and the preserved review will reopen."
            if reopen_review
            else "Confirmed dataset import was scheduled."
        )

    def _queue_import_continuation(
        self,
        continuation: InteractionContinuationLease | None,
        proceed: Callable[[], InteractionOutcome],
        *,
        closed_message: str,
        failed_message: str,
    ) -> InteractionOutcome | None:
        """Check the owning surface on delivery, after any pending Qt deletion."""

        def resume() -> None:
            if context_is_closing(self.panel):
                if continuation is not None:
                    continuation.fail(closed_message)
                return
            # The old modal is gone before a handoff is queued. Any loader now
            # belongs to a newer import, even if cancellation arrived first.
            if self._loading_session is not None:
                if continuation is not None:
                    continuation.start(
                        lambda: InteractionOutcome.cancelled("Dataset import cancelled")
                    )
                return
            if continuation is not None:
                continuation.start(proceed)
            else:
                proceed()

        try:
            QTimer.singleShot(0, resume)
        except Exception:
            logger.exception(failed_message)
            self._show_status("Dataset import failed · Review the import settings")
            if continuation is not None:
                continuation.fail(failed_message)
            return InteractionOutcome.failed(failed_message)
        return None

    def _apply_interpretation_async(
        self,
        review_state: _InterpretationReviewState,
        dialog_result: dict[str, Any],
        *,
        retry_cancelled_apply: Callable[[], InteractionOutcome] | None = None,
    ) -> InteractionOutcome:
        """Apply one reviewed candidate and continue to optional recipe saving."""

        def _handle_apply_result(apply_result) -> InteractionOutcome:
            if apply_result.failed and apply_result.error_type == ErrorType.CANCELLED:
                return self._schedule_cancelled_review_reopen(
                    retry_cancelled_apply,
                    cancelled_message=apply_result.message,
                )

            diagnostics = getattr(apply_result, "diagnostics", {})
            state_preserved = (
                isinstance(diagnostics, dict)
                and diagnostics.get("state_preserved") is True
            )
            if (
                apply_result.failed
                and state_preserved
                and not capabilities.is_stale_publication_result(apply_result)
            ):
                modal_presentation.show_error(
                    self.panel,
                    "Interpretation apply failed",
                    apply_result.message + "\n\nExisting data was preserved.",
                )
                self._show_status("Dataset import failed · Existing data preserved")
                return self._interaction_failure_outcome(
                    apply_result,
                    apply_result.message,
                )
            failure = self._command_failure(apply_result, "Interpretation apply failed")
            if failure is not None:
                self._show_status("Dataset import failed · Review the import settings")
                return failure

            self._show_status(apply_result.message)

            if dialog_result.get("save_recipe"):
                applied = diagnostic_payload(apply_result, "applied_interpretation")
                self._save_interpretation_recipe(
                    expected_scan_id=review_state.identity.scan_id,
                    expected_candidate_id=review_state.identity.candidate_id,
                    expected_interpretation_id=optional_payload_id(
                        applied, "interpretation_id"
                    ),
                )
            return InteractionOutcome.completed(apply_result.message)

        def _handle_apply_error(error: tuple) -> None:
            self._show_status("Dataset import failed · Review the import settings")
            present_unexpected_error(
                self.panel,
                UnexpectedErrorContext.DATA_INTERPRETATION_APPLY,
                error_info=error,
                title="Interpretation apply failed",
            )

        return self._execute_interpretation_command_async(
            ApplyInterpretationCommand(
                candidate_id=review_state.identity.candidate_id,
                confirmed=dialog_result.get("confirmed") is True,
            ),
            on_result=_handle_apply_result,
            error_title="Interpretation apply failed",
            on_error=_handle_apply_error,
            expected_publication_generation=review_state.identity.publication_generation,
        )

    def _resource_preflight_outcome(
        self,
        result: Any,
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
                self._show_status("Dataset import blocked · Check available memory")
            modal_presentation.show_error(self.panel, "Dataset Resource Check", message)
            return InteractionOutcome.blocked(result.message if applying else message)
        if result.error_type != ErrorType.CONFIRMATION_REQUIRED or risk_level not in {
            "warning",
            "unknown",
        }:
            return None
        challenge = preflight.challenge
        if challenge is None:
            if applying:
                self._show_status("Dataset import blocked · Retry the import")
            message = (
                "The resource check could not be confirmed safely. "
                "Retry the import to run a fresh check."
            )
            modal_presentation.show_error(self.panel, "Dataset Resource Check", message)
            return InteractionOutcome.blocked(message)
        result_command = str(getattr(result, "command_name", "") or "").strip().lower()
        if (
            command.value != result_command
            or challenge.command_name.strip().lower() != result_command
        ):
            message = (
                "The resource confirmation did not match this import action. "
                "Retry the import to run a fresh check."
            )
            modal_presentation.show_error(self.panel, "Dataset Resource Check", message)
            return InteractionOutcome.blocked(message)
        if not modal_presentation.ask_confirmation(
            self.panel,
            severity=AlertSeverity.WARNING,
            title="Dataset Resource Check",
            message=(preflight.message or result.message)
            + (
                "\n\nContinue importing this dataset?"
                if applying
                else "\n\nContinue building the import preview?"
            ),
            confirm_text="Continue",
            cancel_text="Cancel",
        ):
            if applying:
                self._show_status("Dataset import cancelled")
                return InteractionOutcome.cancelled(
                    "Dataset import was cancelled during the resource check."
                )
            return InteractionOutcome.cancelled(
                "Dataset import preview was cancelled during the resource check."
            )
        if applying:
            return self._schedule_import_retry(
                lambda: retry(challenge.challenge_id),
                reopen_review=False,
            )
        if not self._import_context_is_available():
            return InteractionOutcome.cancelled(
                "Dataset import preview was cancelled during the resource check."
            )
        retry_outcome = retry(challenge.challenge_id)
        if retry_outcome.status.value != "accepted":
            return retry_outcome
        return InteractionOutcome.accepted("Confirmed dataset preview was scheduled.")

    def _review_state_from_review_result(
        self,
        result,
        *,
        scan: dict[str, Any] | None = None,
        validated_preview: _InterpretationReviewState | None = None,
    ) -> _InterpretationReviewState:
        """Preview reuses the admitted scan and awaits a separate Validate."""
        if validated_preview is not None:
            return replace(
                validated_preview,
                decision=diagnostic_payload(result, "validation_decision"),
                identity=self._published_review_identity(
                    validated_preview.scan, validated_preview.candidate
                ),
            )
        candidate = diagnostic_payload(result, "candidate")
        decision: dict[str, Any] = {}
        if scan is None:
            scan = diagnostic_payload(result, "scan_result")
            decision = diagnostic_payload(result, "validation_decision")
        return _InterpretationReviewState(
            scan=dict(scan),
            preview=diagnostic_payload(result, "preview"),
            candidate=candidate,
            decision=decision,
            identity=self._published_review_identity(scan, candidate),
        )

    def _published_review_identity(
        self, scan: dict[str, Any], candidate: dict[str, Any]
    ) -> InterpretationReviewIdentity:
        scan_id = optional_payload_id(scan, "scan_id")
        candidate_id = optional_payload_id(candidate, "candidate_id")
        if scan_id is None or candidate_id is None:
            raise PreconditionError(
                "The Data Import review identity could not be verified. Refresh the "
                "review and try again.",
                diagnostics={"stale_interpretation_review": True},
            )
        publication = capabilities.get_application_view_publication(self.panel)
        if publication is None:
            raise ControllerCompatibilityUnavailableError(
                "The Data Import review runtime is unavailable."
            )
        identity = InterpretationReviewIdentity(
            publication_generation=publication.generation,
            scan_id=scan_id,
            candidate_id=candidate_id,
        )
        identity.require_publication(publication)
        return identity

    def _command_failure(
        self, result, title: str, *, loading: _LoadingSession | None = None
    ) -> InteractionOutcome | None:
        if not result.failed:
            return None
        if loading is not None:
            return self._interaction_failure_outcome(result, result.message)
        if capabilities.is_stale_publication_result(result):
            modal_presentation.show_warning(
                self.panel,
                "Review Data Import Again",
                result.message,
            )
        else:
            modal_presentation.show_error(self.panel, title, result.message)
        return self._interaction_failure_outcome(result, result.message)

    @staticmethod
    def _interaction_failure_outcome(result, message: str) -> InteractionOutcome:
        if bool(getattr(result, "recoverable", False)):
            return InteractionOutcome.blocked(message)
        return InteractionOutcome.failed(message)

    def _save_interpretation_recipe(
        self,
        *,
        expected_scan_id: str | None,
        expected_candidate_id: str | None,
        expected_interpretation_id: str | None,
    ) -> None:
        """Save the applied recording choices, including after advisory BIDS updates."""

        def current_context() -> CommandReviewContext | None:
            publication = capabilities.get_application_view_publication(self.panel)
            if publication is None or not publication.usable:
                return None
            current = publication.state.interpretation
            if not (
                expected_scan_id
                and expected_scan_id == current.latest_scan_id
                and expected_candidate_id
                and expected_candidate_id == current.latest_candidate_id
                and expected_interpretation_id
                and expected_interpretation_id == current.latest_interpretation_id
            ):
                return None
            capability = capabilities.published_capability(
                publication, CommandName.SAVE_INTERPRETATION_RECIPE
            )
            if capability is None:
                return None
            return CommandReviewContext(
                capability=capability,
                publication_generation=publication.generation,
            )

        context = current_context()
        if context is None:
            modal_presentation.show_warning(
                self.panel,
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
            modal_presentation.show_warning(self.panel, "Recipe Save Blocked", reason)
            return

        recipe_path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self.panel,
            "Save Interpretation Recipe",
            "import_recipe.json",
            "JSON (*.json)",
        )
        command = SaveInterpretationRecipeCommand(recipe_path=recipe_path or None)

        def dispatch(
            review: CommandReviewContext, *, allow_retry: bool
        ) -> InteractionOutcome:
            def finished(result) -> InteractionOutcome | None:
                if not result.failed:
                    return None
                stale = capabilities.is_stale_publication_result(result)
                if allow_retry and stale:
                    updated = current_context()
                    if updated is not None and updated.capability.enabled:
                        return dispatch(updated, allow_retry=False)
                title = "Review Recipe Save Again" if stale else "Recipe not saved"
                modal_presentation.show_warning(self.panel, title, result.message)
                return None

            return self._execute_interpretation_command_async(
                command,
                on_result=finished,
                error_title="Recipe save failed",
                expected_publication_generation=review.publication_generation,
                unexpected_error_context=UnexpectedErrorContext.DATA_IMPORT_RECIPE_SAVE,
            )

        dispatch(context, allow_retry=True)

    @staticmethod
    def _interpretation_source_and_choices(
        filepaths: list[str],
    ) -> tuple[str, dict[str, Any]]:
        if len(filepaths) == 1:
            return filepaths[0], {}

        parents = {str(Path(path).expanduser().parent) for path in filepaths}
        source_path = parents.pop() if len(parents) == 1 else filepaths[0]
        return source_path, {"selected_eeg_files": list(filepaths)}

    @staticmethod
    def _choices_after_label_source_change(
        choices: dict[str, Any],
    ) -> dict[str, Any]:
        """Invalidate decisions derived from the previous label-carrier set."""
        result = dict(choices)
        for key in (
            "label_carrier",
            "label_sources",
            "required_label_carriers",
            "label_carrier_choices",
            "label_carrier_remap",
            "internal_event_selection",
            "run_event_mappings",
            "class_map",
            "event_roles",
        ):
            result.pop(key, None)
        return result
