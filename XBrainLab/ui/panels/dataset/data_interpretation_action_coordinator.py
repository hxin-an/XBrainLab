"""Focused UI workflow owner for Data Interpretation imports."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
from XBrainLab.platform_paths import dataset_storage_layout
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

_DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE = (
    "Data interpretation availability is unavailable right now."
)


def _dataset_dialog_start_directory() -> str:
    layout = dataset_storage_layout()
    candidates = (layout.datasets_root, layout.data_root)
    return next((str(path) for path in candidates if path.is_dir()), "")


def _default_loading_dialog_class() -> type[Any]:
    from XBrainLab.ui.dialogs.dataset.data_interpretation_loading_dialog import (  # noqa: PLC0415
        DataInterpretationLoadingDialog,
    )

    return DataInterpretationLoadingDialog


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
class _PublishedInterpretationReview:
    payload: dict[str, Any]
    identity: InterpretationReviewIdentity


@dataclass(slots=True)
class _LoadingSession:
    """UI-only identity for one visible import loading surface.

    ApplicationService remains the owner of command state and cancellation.
    This record only fences the dialog against late asynchronous delivery.
    """

    dialog: Any
    token: object
    operation_id: str | None = None
    cancel_operation_id: str | None = None


class DataInterpretationActionCoordinator:
    """Own scan, review, preview, validate, apply, and recipe UI flow."""

    def __init__(self, panel: Any) -> None:
        self.panel = panel
        self._loading_session: _LoadingSession | None = None
        self._closing_review_dialogs: set[QObject] = set()
        self._operation_presenter: OwnedOperationPresenter | None = None
        self._busy_control_states: list[tuple[Any, bool]] = []
        self._is_busy = False

    _loading_dialog_class = staticmethod(_default_loading_dialog_class)

    @staticmethod
    def _preview_dialog_class() -> type[Any]:
        from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (  # noqa: PLC0415
            DataInterpretationPreviewDialog,
        )

        return DataInterpretationPreviewDialog

    @staticmethod
    def _bids_subject_dialog_class() -> type[Any]:
        from XBrainLab.ui.dialogs.dataset.bids_subject_selection_dialog import (  # noqa: PLC0415
            BidsSubjectSelectionDialog,
        )

        return BidsSubjectSelectionDialog

    @staticmethod
    def _source_chooser_dialog_class() -> type[Any]:
        from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (  # noqa: PLC0415
            EegSourceChooserDialog,
        )

        return EegSourceChooserDialog

    def _open_loading_dialog(
        self,
        *,
        initial_step: str,
        retry: Callable[[], Any],
    ) -> object:
        self._close_loading_dialog()
        token = object()
        dialog_class = self._loading_dialog_class()
        dialog = dialog_class(
            self._loading_dialog_parent(),
            initial_step=initial_step,
        )
        self._loading_session = _LoadingSession(dialog=dialog, token=token)
        dialog.rejected.connect(lambda: self._cancel_loading_dialog(token))
        dialog.retry_requested.connect(
            lambda: retry() if self._loading_dialog_is_active(token) else None
        )
        dialog.show()
        return token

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

    def _loading_dialog_is_active(self, token: object) -> bool:
        session = self._loading_session
        dialog = session.dialog if session is not None else None
        return bool(
            session is not None
            and session.token is token
            and dialog is not None
            and not bool(getattr(dialog, "cancelled_by_user", False))
        )

    def _cancel_loading_dialog(self, token: object) -> None:
        session = self._loading_session
        if session is None or session.token is not token:
            return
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
            if cancel_requested:
                session.cancel_operation_id = operation_id
        dialog = session.dialog
        # Retain the session's operation identity until its terminal snapshot
        # arrives, so a successful modal cancellation still receives exactly
        # one status outcome without keeping a dead dialog alive.
        if operation_id is None or not cancel_requested:
            self._loading_session = None
        else:
            session.dialog = None
        if dialog is not None:
            dialog.deleteLater()

    @property
    def is_busy(self) -> bool:
        """Whether the shared async import lease still fences Dataset mutations."""
        return self._is_busy

    def set_busy(self, busy: bool) -> None:
        """Fence Dataset mutations without disabling the active Import cancel action.

        Async interpreter work used to mark the complete Dataset panel busy.  Qt
        then disabled ``OwnedOperationCancelButton`` as a child of the panel,
        leaving an admitted Apply impossible to cancel from its visible product
        surface.  Keep every other mutable Dataset action fenced, including
        inline table edits, while deliberately leaving the owned-operation
        control enabled for the operation presenter.
        """
        if self._is_busy == busy:
            return
        self._is_busy = busy
        sidebar = getattr(self.panel, "sidebar", None)
        if busy:
            if sidebar is None:
                set_busy = getattr(self.panel, "set_busy", None)
                if callable(set_busy):
                    set_busy(True)
                    self._busy_control_states.append((self.panel, True))
                return
            table = getattr(self.panel, "table", None)
            if table is not None:
                self._busy_control_states.append((table, table.isEnabled()))
                table.setEnabled(False)
            sidebar.update_sidebar()
            return

        control_states = self._busy_control_states
        self._busy_control_states = []
        for control, was_enabled in control_states:
            if control is self.panel:
                set_busy = getattr(control, "set_busy", None)
                if callable(set_busy):
                    set_busy(False)
                continue
            if qt_object_deleted(control):
                continue
            set_enabled = getattr(control, "setEnabled", None)
            if callable(set_enabled):
                set_enabled(was_enabled)
        if sidebar is not None and not qt_object_deleted(sidebar):
            # Capabilities may have changed while the command was running. The
            # existing renderer, not saved button booleans, owns availability.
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
            snapshot_getter=lambda operation_id: (
                capabilities.get_application_operation(
                    self.panel,
                    operation_id,
                )
            ),
            canceller=lambda operation_id: capabilities.cancel_application_operation(
                self.panel,
                operation_id,
            ),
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
        if session is None or operation_id != session.cancel_operation_id:
            return
        session.cancel_operation_id = None
        if phase == "cancelled":
            self._show_status("Dataset import cancelled")
        if session.dialog is None:
            self._loading_session = None

    def _close_loading_dialog(self, token: object | None = None) -> None:
        session = self._loading_session
        if session is None or (token is not None and session.token is not token):
            return
        dialog = session.dialog
        self._loading_session = None
        if dialog is None or qt_object_deleted(dialog):
            return
        dialog.accept()
        dialog.deleteLater()

    def _show_loading_error(
        self,
        token: object,
        message: str,
        *,
        retry_available: bool = True,
    ) -> None:
        if not self._loading_dialog_is_active(token):
            return
        session = self._loading_session
        dialog = session.dialog if session is not None else None
        if dialog is None:
            return
        dialog.show_error(
            message,
            retry_available=retry_available,
        )

    def _show_status(self, message: str, timeout_ms: int = 7000) -> None:
        show_status_message(self.panel, message, timeout_ms)

    def import_data(self) -> InteractionOutcome:
        """Scan, preview, validate, and apply an EEG data interpretation."""
        scan_capability = capabilities.get_command_capability(
            self.panel, CommandName.SCAN_SOURCE
        )
        if scan_capability is not None and not scan_capability.enabled:
            message = capabilities.blocked_reason(
                scan_capability,
                "Data interpretation is not available right now.",
            )
            modal_presentation.show_warning(
                self.panel,
                "Interpretation Blocked",
                message,
            )
            return InteractionOutcome.blocked(message)
        if scan_capability is None:
            modal_presentation.show_warning(
                self.panel,
                "Interpretation Blocked",
                _DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE,
            )
            return InteractionOutcome.blocked(
                _DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE
            )

        chooser = self._source_chooser_dialog_class()(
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
            published_review = self._read_interpretation_review(expected_identity)
        except (ApplicationError, ControllerCompatibilityUnavailableError) as exc:
            message = str(exc)
            modal_presentation.show_warning(
                self.panel,
                "Import review unavailable",
                message,
            )
            return InteractionOutcome.blocked(message)

        try:
            publication = published_review.payload
            scan = dict(publication["scan_result"])
            candidate = dict(publication["candidate"])
            preview = dict(publication["preview"])
            decision = dict(publication["validation_decision"])
            choices = dict(publication.get("choices") or {})
            label_sources = [
                str(item)
                for item in publication.get("label_sources", [])
                if str(item).strip()
            ]
            source_path = str(publication["source_path"])
            source_hint = str(publication.get("source_hint") or "auto")
            review_state = _InterpretationReviewState(
                scan=scan,
                preview=preview,
                candidate=candidate,
                decision=decision,
                identity=published_review.identity,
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
            source_path=source_path,
            source_hint=source_hint,
            choices=choices,
            label_sources=label_sources,
            review_state=review_state,
            initial_step=initial_step,
        )

    def _read_interpretation_review(
        self,
        expected_identity: InterpretationReviewIdentity | None,
    ) -> _PublishedInterpretationReview:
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
        return _PublishedInterpretationReview(
            payload=dict(review),
            identity=expected_identity,
        )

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

        dialog_class = self._bids_subject_dialog_class()
        dialog = dialog_class(self.panel, catalog=catalog)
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

        def _handle_reload_result(result: Any) -> InteractionOutcome | None:
            resource_outcome = self._preview_resource_preflight_outcome(
                result,
                retry=_dispatch,
            )
            if resource_outcome is not None:
                return resource_outcome
            return self._continue_reloaded_interpretation_recipe(result)

        def _dispatch(token: str | None = None) -> InteractionOutcome:
            return self._execute_interpretation_command_async(
                ReloadInterpretationRecipeCommand(
                    recipe_path=recipe_path,
                    resource_preflight_confirmed=token is not None,
                    resource_preflight_token=token,
                ),
                on_result=_handle_reload_result,
                error_title="Recipe reload failed",
                expected_publication_generation=review_context.publication_generation,
                unexpected_error_context=(
                    UnexpectedErrorContext.DATA_IMPORT_RECIPE_RELOAD
                ),
            )

        _dispatch()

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
        raw_base_choices = review_state.candidate.get("choices")
        base_choices: dict[str, Any] = (
            {str(key): value for key, value in raw_base_choices.items()}
            if isinstance(raw_base_choices, dict)
            else {}
        )
        return self._continue_data_interpretation_import(
            source_path=scan["source_path"],
            source_hint=scan["source_hint"],
            label_sources=list(scan["label_sources"]),
            choices=base_choices,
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
        return self._start_interpretation_review_async(
            source_path,
            source_hint,
            choices,
            [],
        )

    def _continue_data_interpretation_import(
        self,
        *,
        source_path: str,
        source_hint: str,
        choices: dict[str, Any],
        label_sources: list[str],
        review_state: _InterpretationReviewState,
        initial_step: str = "",
        loading_token: object | None = None,
        validated_choices: dict[str, Any] | None = None,
        pending_review_state: _InterpretationReviewState | None = None,
    ) -> InteractionOutcome:
        # A cancelled Validate can leave a newer preview without a decision.
        # Keep the last validated presentation and the user's edits visible,
        # but revalidate against that newer publication before any Apply.
        comparison_choices = (
            dict(validated_choices) if validated_choices is not None else dict(choices)
        )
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
        dialog_class = self._preview_dialog_class()
        try:
            dialog = dialog_class(self.panel, **dialog_kwargs)
        except Exception:
            if loading_token is None:
                raise
            logger.exception("Could not construct the Data Import preview")
            message = "The import review could not be displayed. Try again."
            self._show_loading_error(loading_token, message)
            return InteractionOutcome.failed(message)
        cancelled = self._exec_review_dialog(dialog, loading_token)
        if cancelled is not None:
            return cancelled

        raw_dialog_result = dialog.get_result()
        dialog_result = (
            dict(raw_dialog_result) if isinstance(raw_dialog_result, dict) else {}
        )
        import_confirmed = dialog_result.get("confirmed") is True
        raw_dialog_choices = dialog_result.get("choices")
        dialog_choices: dict[str, Any] = (
            {str(key): value for key, value in raw_dialog_choices.items()}
            if isinstance(raw_dialog_choices, dict)
            else {}
        )
        updated_choices = merge_interpretation_choices(
            choices,
            dialog_choices,
        )

        def _continue_after_review() -> InteractionOutcome:
            resumed = self._resume_interpretation_review_async(
                source_path=source_path,
                source_hint=source_hint,
                choices=updated_choices,
                label_sources=label_sources,
                review_state=review_state,
                dialog_result=dialog_result,
                pending_review_state=pending_review_state,
            )
            if resumed is not None:
                return resumed
            if (
                pending_review_state is not None
                or updated_choices != comparison_choices
            ):
                return self._review_interpretation_for_apply_async(
                    source_path=source_path,
                    source_hint=source_hint,
                    choices=updated_choices,
                    validated_choices=comparison_choices,
                    label_sources=label_sources,
                    review_state=review_state,
                    pending_review_state=pending_review_state,
                )

            if str(review_state.decision.get("decision")) == "blocked":
                if import_confirmed:
                    self._show_status(
                        "Dataset import blocked · Review the import settings"
                    )
                return InteractionOutcome.blocked(
                    decision_reason(review_state.decision)
                )

            def _retry_cancelled_apply() -> InteractionOutcome:
                return self.review_current_import(
                    initial_step="Review and Import",
                    expected_identity=review_state.identity,
                )

            return self._apply_interpretation_async(
                review_state,
                dialog_result,
                retry_cancelled_apply=_retry_cancelled_apply,
            )

        return self._close_accepted_review(dialog, _continue_after_review)

    def _exec_review_dialog(
        self,
        dialog: Any,
        loading_token: object | None,
    ) -> InteractionOutcome | None:
        """Show the wizard before releasing its loading surface, without a gap."""

        def available() -> bool:
            return not qt_object_deleted(dialog) and self._import_context_is_available(
                loading_token
            )

        ready = available()
        if ready and loading_token is not None:
            dialog.show()
            # show() may synchronously deliver cancellation or start shutdown.
            ready = available()
        if not ready and not qt_object_deleted(dialog):
            dialog.deleteLater()
        if loading_token is not None and self._loading_dialog_is_active(loading_token):
            self._close_loading_dialog(loading_token)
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
        source_path: str,
        source_hint: str,
        choices: dict[str, Any],
        label_sources: list[str],
        review_state: _InterpretationReviewState,
        dialog_result: dict[str, Any],
        pending_review_state: _InterpretationReviewState | None = None,
    ) -> InteractionOutcome | None:
        """Handle an intermediate wizard submission from import or recipe reload."""
        resume_step = str(dialog_result.get("resume_step") or "").strip()
        next_sources = self._dialog_label_sources(dialog_result, label_sources)
        restore_unscanned_labels = (
            resume_step == "Load Labels" and not review_state.scan.get("label_carriers")
        )
        sources_changed = next_sources != label_sources
        if sources_changed or restore_unscanned_labels:
            if sources_changed:
                choices = self._choices_after_label_source_change(choices)
            return self._start_interpretation_review_async(
                source_path,
                source_hint,
                choices,
                next_sources,
                initial_step=resume_step,
                expected_publication_generation=(
                    pending_review_state or review_state
                ).identity.publication_generation,
            )
        if not resume_step:
            return None
        if resume_step not in {"Load Labels", "Match Labels", "Review and Import"}:
            return InteractionOutcome.blocked(
                "The requested review step is unavailable."
            )
        return self._repreview_interpretation_async(
            source_path=source_path,
            source_hint=source_hint,
            choices=choices,
            label_sources=label_sources,
            review_state=review_state,
            initial_step=resume_step,
            pending_review_state=pending_review_state,
        )

    def _import_context_is_available(self, loading_token: object | None = None) -> bool:
        """A nested modal loop may have delivered Stop or begun shutdown."""
        session = current_interaction_completion()
        if session is not None and session.is_terminal:
            return False
        if isinstance(self.panel, QObject) and context_is_closing(self.panel):
            return False
        return loading_token is None or self._loading_dialog_is_active(loading_token)

    def _execute_interpretation_command_async(
        self,
        command,
        *,
        on_result: Callable[[Any], InteractionOutcome | None],
        error_title: str,
        loading_token: object | None = None,
        expected_publication_generation: int | None = None,
        blocked_title: str = "Interpretation Blocked",
        on_error: Callable[[tuple], None] | None = None,
        unexpected_error_context: UnexpectedErrorContext = (
            UnexpectedErrorContext.DATA_INTERPRETATION_REVIEW
        ),
    ) -> InteractionOutcome:
        """Dispatch one wizard command and continue from its Qt result callback."""

        def _handle_error(error: tuple) -> None:
            if on_error is not None:
                on_error(error)
                return
            present_unexpected_error(
                self.panel,
                unexpected_error_context,
                error_info=error,
                title=error_title,
            )

        def _bind_loading_operation(operation_id: str) -> None:
            presenter = self._ensure_operation_presenter()
            if presenter is not None:
                presenter.bind(operation_id, stage="Preparing selected EEG data")
            session = self._loading_session
            if session is not None and session.token is loading_token:
                session.operation_id = operation_id
                sidebar = getattr(self.panel, "sidebar", None)
                cancel_button = getattr(sidebar, "import_cancel_btn", None)
                if cancel_button is not None:
                    cancel_button.setVisible(False)
                dialog = session.dialog
                progress_bar = getattr(dialog, "progress_bar", None)
                if progress_bar is not None:
                    progress_bar.setProperty("operationId", operation_id)
                    progress_bar.setProperty("operationKind", "")
                    progress_bar.setProperty("stage", "Preparing selected EEG data")
                    progress_bar.setProperty("progress", "indeterminate")
                    progress_bar.setProperty("indeterminate", True)
                    progress_bar.setProperty("operationPhase", "pending")

        # Even loading.show() may deliver Stop before we reach the runner.
        available = self._import_context_is_available(loading_token)
        if available and capabilities.execute_application_command_async(
            self.panel,
            command,
            on_result=on_result,
            on_error=_handle_error,
            # The coordinator's narrow busy surface fences every Dataset
            # mutation while keeping the visible owned-operation Cancel button
            # operable.  Passing the panel itself would disable Cancel as a Qt
            # child and make a cancellable Apply impossible to stop.
            busy_target=self,
            expected_publication_generation=expected_publication_generation,
            on_operation_started=_bind_loading_operation,
        ):
            return InteractionOutcome.accepted(
                "Data interpretation command was scheduled."
            )
        if loading_token is not None and self._loading_dialog_is_active(loading_token):
            self._close_loading_dialog(loading_token)
        if not available:
            return InteractionOutcome.cancelled("Dataset import cancelled")
        modal_presentation.show_warning(
            self.panel,
            blocked_title,
            CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
        )
        return InteractionOutcome.blocked(CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE)

    def _present_loading_operation_snapshot(
        self,
        operation_id: str,
        snapshot: Any,
    ) -> None:
        """Mirror the presenter's one snapshot into the active modal only."""
        session = self._loading_session
        if session is None or session.operation_id != operation_id:
            return
        dialog = session.dialog
        raw_phase = getattr(snapshot, "phase", "running")
        phase = str(getattr(raw_phase, "value", raw_phase))
        raw_kind = getattr(snapshot, "kind", "")
        kind = str(getattr(raw_kind, "value", raw_kind) or "")
        title = self._loading_phase_title(kind)
        detail = (
            "Cancelling safely…"
            if bool(getattr(snapshot, "cancel_requested", False))
            or phase == "cancelling"
            else "Working…"
        )
        set_stage = getattr(dialog, "set_stage", None)
        if callable(set_stage):
            set_stage(title, detail)
        progress_bar = getattr(dialog, "progress_bar", None)
        if progress_bar is not None:
            progress_bar.setProperty("operationId", operation_id)
            progress_bar.setProperty("operationKind", kind)
            progress_bar.setProperty("stage", title)
            progress_bar.setProperty("progress", "indeterminate")
            progress_bar.setProperty("indeterminate", True)
            progress_bar.setProperty("operationPhase", phase)

    @staticmethod
    def _loading_phase_title(kind: str) -> str:
        if kind == "import_apply":
            return "Importing reviewed EEG data"
        return "Checking selected EEG data"

    def _start_interpretation_review_async(
        self,
        source_path: str,
        source_hint: str,
        choices: dict[str, Any],
        label_sources: list[str],
        *,
        initial_step: str = "",
        expected_publication_generation: int | None = None,
    ) -> InteractionOutcome:
        """Run scan/preview/validate off the Qt thread for real Study-backed UI."""

        loading_token: object | None = None

        def _handle_review_result(review_result) -> InteractionOutcome:
            if loading_token is None or not self._loading_dialog_is_active(
                loading_token
            ):
                return InteractionOutcome.cancelled(
                    "Data interpretation review was cancelled."
                )
            resource_outcome = self._preview_resource_preflight_outcome(
                review_result,
                retry=_dispatch,
                loading_token=loading_token,
            )
            if resource_outcome is not None:
                return resource_outcome
            failure = self._command_failure(
                review_result,
                "Interpretation review failed",
                loading_token=loading_token,
            )
            if failure is not None:
                return failure
            try:
                review_state = self._review_state_from_review_result(review_result)
            except (
                ApplicationError,
                ControllerCompatibilityUnavailableError,
            ) as exc:
                self._show_loading_error(loading_token, str(exc))
                return InteractionOutcome.blocked(str(exc))
            self._show_status("Import review ready.")
            return self._continue_data_interpretation_import(
                source_path=source_path,
                source_hint=source_hint,
                choices=dict(choices),
                label_sources=list(label_sources),
                review_state=review_state,
                initial_step=initial_step,
                loading_token=loading_token,
            )

        def _dispatch(token: str | None = None) -> InteractionOutcome:
            if loading_token is not None and self._loading_dialog_is_active(
                loading_token
            ):
                session = self._loading_session
                dialog = session.dialog if session is not None else None
                if dialog is not None:
                    dialog.set_stage(
                        "Preparing selected EEG data",
                        "Scanning the selected EEG data and nearby label files.",
                    )
            self._show_status("Preparing selected EEG data...")
            return self._execute_interpretation_command_async(
                ReviewInterpretationCommand(
                    source_path=source_path,
                    source_hint=source_hint,
                    label_sources=label_sources,
                    choices=choices,
                    resource_preflight_confirmed=token is not None,
                    resource_preflight_token=token,
                ),
                on_result=_handle_review_result,
                loading_token=loading_token,
                expected_publication_generation=expected_publication_generation,
                error_title="Interpretation failed",
                on_error=lambda error: self._show_loading_error(
                    loading_token,
                    str(error[1]) if len(error) > 1 else "The import review failed.",
                )
                if loading_token is not None
                else None,
                unexpected_error_context=(
                    UnexpectedErrorContext.DATA_INTERPRETATION_REVIEW
                ),
            )

        loading_token = self._open_loading_dialog(
            initial_step=initial_step,
            retry=_dispatch,
        )
        return _dispatch()

    def _preview_and_validate_interpretation_async(
        self,
        *,
        choices: dict[str, Any],
        review_state: _InterpretationReviewState,
        on_validated: Callable[
            [_InterpretationReviewState],
            InteractionOutcome,
        ],
        error_title: str,
        loading_token: object | None = None,
        retry_cancelled: Callable[[_InterpretationReviewState], InteractionOutcome],
    ) -> InteractionOutcome:
        """Rebuild choices from the admitted scan, then validate the candidate."""

        def _terminal(outcome: InteractionOutcome) -> InteractionOutcome:
            # Only final-review edits need to replace the preparing status.
            if loading_token is None:
                self._replace_preparing_status(outcome)
            return outcome

        def _handle_async_error(error: tuple, fallback_message: str) -> None:
            message = (
                str(error[1]).strip()
                if len(error) > 1 and str(error[1]).strip()
                else fallback_message
            )
            if loading_token is not None:
                self._show_loading_error(loading_token, message)
                return
            modal_presentation.show_warning(
                self.panel,
                error_title,
                "The import settings could not be revalidated.\n\n"
                f"{message}\n\nReopen Import EEG Data and review the current settings.",
            )
            _terminal(InteractionOutcome.failed(message))

        scan = dict(review_state.scan)
        validation_title = "Interpretation validation failed"

        def _handle_result(
            result,
            preview_state: _InterpretationReviewState | None = None,
        ) -> InteractionOutcome:
            # Preview cancellation keeps the previous publication. Once Preview
            # succeeds, even a cancelled Validate must retry against its identity.
            if result.failed and result.error_type == ErrorType.CANCELLED:
                if loading_token is not None:
                    self._close_loading_dialog(loading_token)
                return _terminal(
                    self._schedule_cancelled_review_reopen(
                        lambda: retry_cancelled(preview_state or review_state),
                        cancelled_message="The operation was cancelled.",
                    )
                )
            if preview_state is None:
                resource = self._preview_resource_preflight_outcome(
                    result,
                    retry=_dispatch_preview,
                    loading_token=loading_token,
                )
                if resource is not None:
                    return _terminal(resource)
            failure = self._command_failure(
                result,
                validation_title if preview_state else error_title,
                loading_token=loading_token,
            )
            if failure is not None:
                return _terminal(failure)

            try:
                state = self._review_state_from_parts(
                    scan=scan,
                    preview=preview_state.preview
                    if preview_state
                    else diagnostic_payload(result, "preview"),
                    candidate=preview_state.candidate
                    if preview_state
                    else diagnostic_payload(result, "candidate"),
                    decision=diagnostic_payload(result, "validation_decision")
                    if preview_state
                    else {},
                )
            except (
                ApplicationError,
                ControllerCompatibilityUnavailableError,
            ) as exc:
                if loading_token is not None:
                    self._show_loading_error(loading_token, str(exc))
                else:
                    modal_presentation.show_warning(
                        self.panel, "Import review changed", str(exc)
                    )
                return _terminal(InteractionOutcome.blocked(str(exc)))
            if preview_state is not None:
                return on_validated(state)
            started = self._execute_interpretation_command_async(
                ValidateInterpretationCommand(candidate_id=state.identity.candidate_id),
                on_result=lambda result: _handle_result(result, state),
                loading_token=loading_token,
                error_title=validation_title,
                expected_publication_generation=state.identity.publication_generation,
                on_error=lambda error: _handle_async_error(
                    error,
                    "The import preview could not be validated.",
                ),
                unexpected_error_context=(
                    UnexpectedErrorContext.DATA_INTERPRETATION_VALIDATION
                ),
            )
            return _terminal(started)

        def _dispatch_preview(token: str | None = None) -> InteractionOutcome:
            started = self._execute_interpretation_command_async(
                PreviewInterpretationCommand(
                    scan_id=review_state.identity.scan_id,
                    choices=choices,
                    resource_preflight_confirmed=token is not None,
                    resource_preflight_token=token,
                ),
                on_result=_handle_result,
                loading_token=loading_token,
                error_title=error_title,
                expected_publication_generation=(
                    review_state.identity.publication_generation
                ),
                on_error=lambda error: _handle_async_error(
                    error,
                    "The import preview could not be updated.",
                ),
                unexpected_error_context=(
                    UnexpectedErrorContext.DATA_INTERPRETATION_PREVIEW
                ),
            )
            return _terminal(started)

        return _dispatch_preview()

    def _repreview_interpretation_async(
        self,
        *,
        source_path: str,
        source_hint: str,
        choices: dict[str, Any],
        label_sources: list[str],
        review_state: _InterpretationReviewState,
        initial_step: str,
        pending_review_state: _InterpretationReviewState | None = None,
    ) -> InteractionOutcome:
        """Reopen edited choices without rediscovering the admitted source."""

        loading_token: object | None = None

        def _retry_cancelled_repreview(
            current_state: _InterpretationReviewState,
        ) -> InteractionOutcome:
            draft_choices = dict(choices)
            if initial_step == "Load Labels":
                # The preserved preview still represents a skipped-label candidate.
                draft_choices["skip_labels"] = True
            return self._continue_data_interpretation_import(
                source_path=source_path,
                source_hint=source_hint,
                choices=draft_choices,
                label_sources=list(label_sources),
                review_state=review_state,
                initial_step=initial_step,
                pending_review_state=current_state,
            )

        def _open_validated_review(
            validated_state: _InterpretationReviewState,
        ) -> InteractionOutcome:
            if loading_token is None or not self._loading_dialog_is_active(
                loading_token
            ):
                return InteractionOutcome.cancelled(
                    "Data interpretation preview was cancelled."
                )
            reopen_step = (
                "Load Labels"
                if initial_step == "Load Labels"
                else self._repreview_step_for_decision(validated_state.decision)
            )
            self._show_status(f"Import review updated · Continue in {reopen_step}")
            return self._continue_data_interpretation_import(
                source_path=source_path,
                source_hint=source_hint,
                choices=dict(choices),
                label_sources=list(label_sources),
                review_state=validated_state,
                initial_step=reopen_step,
                loading_token=loading_token,
            )

        def _dispatch_preview() -> InteractionOutcome:
            if loading_token is not None and self._loading_dialog_is_active(
                loading_token
            ):
                session = self._loading_session
                dialog = session.dialog if session is not None else None
                if dialog is not None:
                    dialog.set_stage(
                        "Checking selected EEG data",
                        "Checking the selected label values and EEG events.",
                    )
            return self._preview_and_validate_interpretation_async(
                choices=choices,
                review_state=pending_review_state or review_state,
                on_validated=_open_validated_review,
                error_title="Interpretation preview failed",
                loading_token=loading_token,
                retry_cancelled=_retry_cancelled_repreview,
            )

        loading_token = self._open_loading_dialog(
            initial_step=initial_step,
            retry=_dispatch_preview,
        )
        return _dispatch_preview()

    @staticmethod
    def _repreview_step_for_decision(decision: dict[str, Any]) -> str:
        """Choose the next wizard task from the fresh typed decision only."""
        from XBrainLab.ui.dialogs.dataset.review_import_presenter import (  # noqa: PLC0415
            adapt_serialized_validation_decision,
        )

        review = adapt_serialized_validation_decision(decision)
        if review.is_valid and review.decision == "blocked":
            blocked_items = review.items_with_severity("blocked")
            if blocked_items:
                return blocked_items[0].target_step
        return "Review and Import"

    def _replace_preparing_status(self, outcome: InteractionOutcome) -> None:
        if outcome.status.value == "cancelled":
            self._show_status("Dataset import cancelled")
        elif outcome.status.value == "blocked":
            self._show_status("Dataset import blocked · Review the import settings")
        elif outcome.status.value == "failed":
            self._show_status("Dataset import failed · Review the import settings")

    def _review_interpretation_for_apply_async(
        self,
        *,
        source_path: str,
        source_hint: str,
        choices: dict[str, Any],
        validated_choices: dict[str, Any],
        label_sources: list[str],
        review_state: _InterpretationReviewState,
        pending_review_state: _InterpretationReviewState | None = None,
    ) -> InteractionOutcome:
        """Show a fresh decision for edits that invalidated final confirmation."""

        def _apply_validated_review(
            validated_state: _InterpretationReviewState,
        ) -> InteractionOutcome:
            # A final-review edit invalidates the confirmation that accompanied
            # the prior draft.  The fresh backend decision (including ``safe``)
            # must be rendered and explicitly confirmed before Apply can run.
            # Normal Match -> Review already takes the repreview path, so this
            # only adds the required confirmation after a changed final review.
            return self._continue_data_interpretation_import(
                source_path=source_path,
                source_hint=source_hint,
                choices=dict(choices),
                label_sources=list(label_sources),
                review_state=validated_state,
                initial_step="Review and Import",
                validated_choices=dict(choices),
            )

        def _retry_cancelled_revalidation(
            current_state: _InterpretationReviewState,
        ) -> InteractionOutcome:
            return self._continue_data_interpretation_import(
                source_path=source_path,
                source_hint=source_hint,
                choices=dict(choices),
                label_sources=list(label_sources),
                review_state=review_state,
                initial_step="Review and Import",
                validated_choices=dict(validated_choices),
                pending_review_state=current_state,
            )

        return self._preview_and_validate_interpretation_async(
            choices=choices,
            review_state=pending_review_state or review_state,
            on_validated=_apply_validated_review,
            error_title="Interpretation preview failed",
            retry_cancelled=_retry_cancelled_revalidation,
        )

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

            resource = self._resource_preflight_outcome(
                apply_result, retry=_dispatch_apply, applying=True
            )
            if resource is not None:
                return resource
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

        def _dispatch_apply(token: str | None = None) -> InteractionOutcome:
            apply_command = ApplyInterpretationCommand(
                candidate_id=review_state.identity.candidate_id,
                confirmed=dialog_result.get("confirmed") is True,
                resource_preflight_confirmed=token is not None,
                resource_preflight_token=token,
            )

            def _handle_apply_error(error: tuple) -> None:
                self._show_status("Dataset import failed · Review the import settings")
                present_unexpected_error(
                    self.panel,
                    UnexpectedErrorContext.DATA_INTERPRETATION_APPLY,
                    error_info=error,
                    title="Interpretation apply failed",
                )

            return self._execute_interpretation_command_async(
                apply_command,
                on_result=_handle_apply_result,
                error_title="Interpretation apply failed",
                on_error=_handle_apply_error,
                expected_publication_generation=(
                    review_state.identity.publication_generation
                ),
                unexpected_error_context=(
                    UnexpectedErrorContext.DATA_INTERPRETATION_APPLY
                ),
            )

        return _dispatch_apply()

    def _preview_resource_preflight_outcome(
        self,
        result: Any,
        *,
        retry: Callable[[str], InteractionOutcome],
        loading_token: object | None = None,
    ) -> InteractionOutcome | None:
        outcome = self._resource_preflight_outcome(result, retry=retry, applying=False)
        if outcome is not None and loading_token is not None:
            if outcome.status.value == "cancelled":
                self._close_loading_dialog(loading_token)
            elif outcome.status.value in {"blocked", "failed"}:
                self._show_loading_error(loading_token, outcome.message)
        return outcome

    def _resource_preflight_outcome(
        self,
        result: Any,
        *,
        retry: Callable[[str], InteractionOutcome],
        applying: bool,
    ) -> InteractionOutcome | None:
        """Confirm resource warnings before scheduling a retry with its receipt."""
        if not result.failed:
            return None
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
        if not applying and challenge.command_name.strip().lower() != result_command:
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
        review_result,
    ) -> _InterpretationReviewState:
        candidate = diagnostic_payload(review_result, "candidate")
        return self._review_state_from_parts(
            scan=diagnostic_payload(review_result, "scan_result"),
            preview=diagnostic_payload(review_result, "preview"),
            candidate=candidate,
            decision=diagnostic_payload(review_result, "validation_decision"),
        )

    def _review_state_from_parts(
        self,
        *,
        scan: dict[str, Any],
        preview: dict[str, Any],
        candidate: dict[str, Any],
        decision: dict[str, Any],
    ) -> _InterpretationReviewState:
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
        return _InterpretationReviewState(
            scan=scan,
            preview=preview,
            candidate=candidate,
            identity=identity,
            decision=decision,
        )

    def _command_failure(
        self, result, title: str, *, loading_token: object | None = None
    ) -> InteractionOutcome | None:
        if not result.failed:
            return None
        if loading_token is not None:
            self._show_loading_error(loading_token, result.message)
        elif capabilities.is_stale_publication_result(result):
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

    @staticmethod
    def _dialog_label_sources(
        dialog_result: dict[str, Any],
        current_sources: list[str],
    ) -> list[str]:
        if not bool(dialog_result.get("label_sources_changed")):
            return list(current_sources)
        raw_sources = dialog_result.get("label_sources")
        if not isinstance(raw_sources, list):
            return list(current_sources)
        result: list[str] = []
        for source in raw_sources:
            text = str(source).strip()
            if text and text not in result:
                result.append(text)
        return result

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
        if context.capability is None or not context.capability.enabled:
            reason = (
                capabilities.blocked_reason(
                    context.capability,
                    "Apply an interpretation before saving a recipe.",
                )
                if context.capability is not None
                else _DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE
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
                    if (
                        updated is not None
                        and updated.capability is not None
                        and updated.capability.enabled
                    ):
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

        parents = [str(Path(path).expanduser().parent) for path in filepaths]
        unique_parents = sorted(set(parents))
        source_path = unique_parents[0] if len(unique_parents) == 1 else filepaths[0]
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
