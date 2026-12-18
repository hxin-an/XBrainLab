"""Focused UI workflow owner for Data Interpretation imports."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any

from PyQt6 import QtWidgets

from XBrainLab.backend.application.capabilities import CommandCapability
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    CommandName,
    ReloadInterpretationRecipeCommand,
    ScanSourceCommand,
)
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.application.results import CommandResult, ErrorType
from XBrainLab.backend.application.view_publication import (
    InterpretationReviewIdentity,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.platform_paths import UserPaths
from XBrainLab.ui import application_capabilities as capabilities
from XBrainLab.ui.application_capabilities import (
    ControllerCompatibilityUnavailableError,
)
from XBrainLab.ui.components import modal_presentation
from XBrainLab.ui.components.user_error_presentation import (
    UnexpectedErrorContext,
    present_unexpected_error,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionOutcome,
)
from XBrainLab.ui.panels.dataset.data_interpretation_ui_payload import (
    decision_reason,
    diagnostic_payload,
    merge_interpretation_choices,
    optional_payload_id,
)

from .import_commands import (
    ImportCommand,
    apply_failure,
    command_failure,
    review_worker_error,
    save_recipe,
)
from .import_review import (
    _InterpretationReviewState,
    _ReviewDraft,
    _ReviewSource,
    choices_after_label_source_change,
    read_review,
    review_choices,
    verified_review,
)
from .import_surface import ImportSurface, LoadingSession

_DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE = (
    "Data interpretation availability is unavailable right now."
)


def _dataset_dialog_start_directory() -> str:
    paths = UserPaths()
    candidates = (paths.datasets, paths.data)
    return next((str(path) for path in candidates if path.is_dir()), "")


def _access_failure(
    panel: Any,
    capability: CommandCapability | None,
    title: str,
    fallback: str,
) -> InteractionOutcome | None:
    if capability is not None and capability.enabled:
        return None
    message = (
        _DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE
        if capability is None
        else capabilities.blocked_reason(capability, fallback)
    )
    modal_presentation.show_warning(panel, title, message)
    return InteractionOutcome.blocked(message)


def _prepared_state(
    surface: ImportSurface,
    result: CommandResult,
    title: str,
    loading: LoadingSession | None,
    review_state: _InterpretationReviewState | None,
    preview: _InterpretationReviewState | None,
) -> _InterpretationReviewState | InteractionOutcome:
    failure = command_failure(surface.panel, result, title, loading=loading)
    if failure is not None:
        return surface.finish_preparation(failure, loading, detail=result.message)
    try:
        return verified_review(
            surface.panel,
            result,
            scan=review_state.scan if review_state else None,
            validated_preview=preview,
        )
    except (ApplicationError, ControllerCompatibilityUnavailableError) as exc:
        if loading is None:
            modal_presentation.show_warning(
                surface.panel, "Import review changed", str(exc)
            )
        return surface.finish_preparation(
            InteractionOutcome.blocked(str(exc)), loading, detail=str(exc)
        )


class DataInterpretationActionCoordinator:
    """Own scan, review, preview, validate, apply, and recipe UI flow."""

    def __init__(self, panel: Any) -> None:
        self.panel = panel
        self.surface = ImportSurface(panel)

    @property
    def is_busy(self) -> bool:
        return self.surface.is_busy

    def import_data(self) -> InteractionOutcome:
        """Scan, preview, validate, and apply an EEG data interpretation."""
        access = _access_failure(
            self.panel,
            capabilities.get_command_capability(self.panel, CommandName.SCAN_SOURCE),
            "Interpretation Blocked",
            "Data interpretation is not available right now.",
        )
        if access is not None:
            return access

        from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (  # noqa: PLC0415
            EegSourceChooserDialog,
        )

        chooser = EegSourceChooserDialog(
            self.panel,
            start_directory=_dataset_dialog_start_directory(),
        )
        if not chooser.exec() or not self.surface.available():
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
            source, choices, review_state = read_review(self.panel, expected_identity)
        except (ApplicationError, ControllerCompatibilityUnavailableError) as exc:
            message = str(exc)
            modal_presentation.show_warning(
                self.panel,
                "Import review unavailable",
                message,
            )
            return InteractionOutcome.blocked(message)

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

    def _start_source_classification_async(
        self,
        source_path: str,
    ) -> InteractionOutcome:
        """Classify one detached path, then enter the existing owned flow."""

        def _handle_classification(result: CommandResult) -> InteractionOutcome:
            if result.failed and result.error_type == ErrorType.CANCELLED:
                self.surface.status("Dataset import cancelled")
                return InteractionOutcome.cancelled(result.message)
            failure = command_failure(self.panel, result, "EEG source discovery failed")
            if failure is not None:
                return failure
            diagnostics = result.diagnostics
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

        self.surface.status("Checking EEG source…")
        return ImportCommand(
            ScanSourceCommand(
                source_path=source_path,
                source_hint="auto",
                catalog_only=True,
            ),
            on_result=_handle_classification,
            error_title="EEG source discovery failed",
            unexpected_error_context=UnexpectedErrorContext.DATA_IMPORT,
        ).start(self.surface)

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
        if not dialog.exec() or not self.surface.available():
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
            self.panel, CommandName.RELOAD_INTERPRETATION_RECIPE
        )
        failure = _access_failure(
            self.panel,
            review_context.capability if review_context else None,
            "Recipe Reload Blocked",
            "Recipe reload is not available right now.",
        )
        if failure is not None or review_context is None:
            return
        recipe_path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self.panel,
            "Choose Import Recipe",
            "",
            "Import Recipe (*.json);;JSON (*.json)",
        )
        if not recipe_path:
            return

        ImportCommand(
            ReloadInterpretationRecipeCommand(recipe_path=recipe_path),
            on_result=self._continue_reloaded_interpretation_recipe,
            error_title="Recipe reload failed",
            expected_publication_generation=review_context.publication_generation,
            unexpected_error_context=UnexpectedErrorContext.DATA_IMPORT_RECIPE_RELOAD,
        ).start(self.surface)

    def _continue_reloaded_interpretation_recipe(
        self, reload_result: CommandResult
    ) -> InteractionOutcome | None:
        """Open the recipe review after its backend state is ready."""
        if (
            command_failure(self.panel, reload_result, "Recipe reload failed")
            is not None
        ):
            return None
        try:
            review_state = verified_review(self.panel, reload_result)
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
            choices=review_choices(review_state.candidate),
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
            choices = merge_interpretation_choices(choices, initial_choices)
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
        loading: LoadingSession | None = None,
        pending_identity: InterpretationReviewIdentity | None = None,
    ) -> InteractionOutcome:
        # The public summary abbreviates file names. Use the same candidate's
        # metadata rows for editing so same-named recordings retain their identities.
        metadata = review_state.candidate.get("metadata")
        preview = review_state.preview
        if metadata:
            preview = {**preview, "metadata_preview": metadata}
        from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (  # noqa: PLC0415
            DataInterpretationPreviewDialog,
        )

        try:
            dialog = DataInterpretationPreviewDialog(
                self.panel,
                scan_result=review_state.scan,
                preview=preview,
                validation_decision=review_state.decision,
                choices=dict(choices),
                initial_step=initial_step or None,
            )
        except Exception:
            if loading is None:
                raise
            logger.exception("Could not construct the Data Import preview")
            message = "The import review could not be displayed. Try again."
            self.surface.show_loading_error(loading, message)
            return InteractionOutcome.failed(message)
        cancelled = self.surface.exec_review(dialog, loading)
        if cancelled is not None:
            return cancelled

        result = dialog.get_result()
        dialog_result = dict(result) if isinstance(result, dict) else {}
        return self.surface.close_review(
            dialog,
            lambda: self._resume_interpretation_review_async(
                source=source,
                choices=choices,
                review_state=review_state,
                dialog_result=dialog_result,
                pending_identity=pending_identity,
            ),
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
        updated = merge_interpretation_choices(choices, review_choices(dialog_result))
        resume_step = str(dialog_result.get("resume_step") or "").strip()
        edited_source = source.edited(dialog_result)
        restore_unscanned_labels = (
            resume_step == "Load Labels" and not review_state.scan.get("label_carriers")
        )
        sources_changed = edited_source != source
        if sources_changed or restore_unscanned_labels:
            if sources_changed:
                updated = choices_after_label_source_change(updated)
            return self._prepare_review_async(
                source=edited_source,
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
                self.surface.status(
                    "Dataset import blocked · Review the import settings"
                )
            return InteractionOutcome.blocked(decision_reason(review_state.decision))

        return self._apply_interpretation_async(review_state, dialog_result)

    def _prepare_review_async(
        self,
        *,
        source: _ReviewSource,
        choices: dict[str, Any],
        initial_step: str | None = "",
        review_state: _InterpretationReviewState | None = None,
        pending_identity: InterpretationReviewIdentity | None = None,
    ) -> InteractionOutcome:
        """Revalidate edits against the latest preview before returning to review."""
        loading: LoadingSession | None = None
        draft = _ReviewDraft(source, choices, initial_step, review_state)
        # Manual Retry tracks the last verified publication. Resource retries
        # retain the exact generation passed to each ImportCommand.
        identity = pending_identity or (review_state.identity if review_state else None)

        def dispatch(
            preview: _InterpretationReviewState | None = None,
        ) -> InteractionOutcome:
            request, title, fallback = draft.request(identity, preview)
            command = ImportCommand(
                request,
                on_result=partial(handle, title, preview),
                loading=loading,
                expected_publication_generation=identity.publication_generation
                if identity
                else None,
                error_title=title,
                on_error=partial(review_worker_error, self.surface, loading, fallback),
            )
            return self.surface.finish_preparation(command.start(self.surface), loading)

        def handle(
            title: str,
            preview: _InterpretationReviewState | None,
            result: CommandResult,
        ) -> InteractionOutcome:
            nonlocal identity
            cancelled = result.failed and result.error_type == ErrorType.CANCELLED
            if review_state and cancelled:
                return self._reopen_edit(draft, review_state, identity, loading)
            state = _prepared_state(
                self.surface, result, title, loading, review_state, preview
            )
            if isinstance(state, InteractionOutcome):
                return state
            identity = state.identity
            if review_state and preview is None:
                return dispatch(state)
            return self._continue_data_interpretation_import(
                source=source,
                choices=dict(choices),
                review_state=state,
                initial_step=draft.next_step(state.decision, self.surface),
                loading=loading,
            )

        if draft.step is not None:
            loading = self.surface.open_loading(initial_step=draft.step, retry=dispatch)
        return dispatch()

    def _reopen_edit(
        self,
        draft: _ReviewDraft,
        reviewed: _InterpretationReviewState,
        identity: InterpretationReviewIdentity | None,
        loading: LoadingSession | None,
    ) -> InteractionOutcome:
        if loading is not None:
            self.surface.close_loading(loading)
        choices = dict(draft.choices)
        if draft.step == "Load Labels":
            # The preserved preview still represents a skipped-label candidate.
            choices["skip_labels"] = True
        self.surface.status("Dataset import cancelled · Review preserved")
        return self.surface.schedule_retry(
            partial(
                self._continue_data_interpretation_import,
                source=draft.source,
                choices=choices,
                review_state=reviewed,
                initial_step=draft.step or "Review and Import",
                pending_identity=identity,
            ),
            reopen_review=True,
        )

    def _apply_interpretation_async(
        self,
        review_state: _InterpretationReviewState,
        dialog_result: dict[str, Any],
    ) -> InteractionOutcome:
        """Apply one reviewed candidate and continue to optional recipe saving."""

        def _handle_apply_result(apply_result: CommandResult) -> InteractionOutcome:
            if apply_result.failed and apply_result.error_type == ErrorType.CANCELLED:
                self.surface.status("Dataset import cancelled · Review preserved")
                return self.surface.schedule_retry(
                    partial(
                        self.review_current_import,
                        initial_step="Review and Import",
                        expected_identity=review_state.identity,
                    ),
                    reopen_review=True,
                )

            if apply_result.failed:
                return apply_failure(self.surface, apply_result)

            self.surface.status(apply_result.message)

            if dialog_result.get("save_recipe"):
                applied = diagnostic_payload(apply_result, "applied_interpretation")
                save_recipe(
                    self.surface,
                    review_state.identity,
                    optional_payload_id(applied, "interpretation_id"),
                )
            return InteractionOutcome.completed(apply_result.message)

        return ImportCommand(
            ApplyInterpretationCommand(
                candidate_id=review_state.identity.candidate_id,
                confirmed=dialog_result.get("confirmed") is True,
            ),
            on_result=_handle_apply_result,
            error_title="Interpretation apply failed",
            unexpected_error_context=UnexpectedErrorContext.DATA_INTERPRETATION_APPLY,
            expected_publication_generation=review_state.identity.publication_generation,
        ).start(self.surface)

    @staticmethod
    def _interpretation_source_and_choices(
        filepaths: list[str],
    ) -> tuple[str, dict[str, Any]]:
        if len(filepaths) == 1:
            return filepaths[0], {}

        parents = {str(Path(path).expanduser().parent) for path in filepaths}
        source_path = parents.pop() if len(parents) == 1 else filepaths[0]
        return source_path, {"selected_eeg_files": list(filepaths)}
