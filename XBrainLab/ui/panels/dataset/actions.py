"""Action handler for dataset panel operations.

Provides logic for importing EEG data files, applying labels, and managing
event filtering.
"""

from dataclasses import dataclass

from PyQt6.QtWidgets import (
    QInputDialog,
    QMenu,
)

from XBrainLab.backend.application.commands import (
    CommandName,
    MetadataUpdate,
    RemoveFilesCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.application.view_publication import InterpretationReviewIdentity
from XBrainLab.ui.application_capabilities import (
    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
    blocked_reason,
    execute_application_command,
    get_command_review_context,
    has_real_application_context,
    is_stale_publication_result,
)
from XBrainLab.ui.components.modal_presentation import (
    AlertSeverity,
    ask_confirmation,
    show_error,
    show_warning,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionOutcome,
)
from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
    DataInterpretationActionCoordinator,
)


@dataclass(frozen=True)
class DatasetTableRowIdentity:
    """Stable identity for one row in a published Dataset table."""

    canonical_filepath: str
    rendered_row: int


@dataclass(frozen=True)
class DatasetTableSelection:
    """Rows selected from one immutable Dataset-table publication."""

    publication_generation: int
    rows: tuple[DatasetTableRowIdentity, ...]


class DatasetActionHandler:
    """Helper class to handle complex actions for DatasetPanel.

    Decouples action logic (import, labeling, parsing) from the main
    ``DatasetPanel`` view class.

    Attributes:
        panel: The parent ``DatasetPanel`` instance.

    """

    def __init__(self, panel):
        """Initialize the action handler.

        Args:
            panel: The parent ``DatasetPanel`` that owns this handler.

        """
        self.panel = panel
        self._data_interpretation = DataInterpretationActionCoordinator(panel)

    def import_data(self) -> InteractionOutcome:
        return self._data_interpretation.import_data()

    def review_current_import(
        self,
        *,
        initial_step: str = "Review and Import",
        expected_identity: InterpretationReviewIdentity | None = None,
    ) -> InteractionOutcome:
        return self._data_interpretation.review_current_import(
            initial_step=initial_step,
            expected_identity=expected_identity,
        )

    def reload_interpretation_recipe(self):
        return self._data_interpretation.reload_interpretation_recipe()

    def show_context_menu(self, pos):
        menu = QMenu(self.panel)
        rows = sorted({i.row() for i in self.panel.table.selectedIndexes()})
        if not rows:
            return
        selection = self._capture_table_selection(rows)
        if selection is None:
            self._reject_stale_table_action(
                "Review Dataset Selection Again",
                "change the selected files",
            )
            return

        a_subj = menu.addAction("Set Subject")
        a_sess = menu.addAction("Set Session")
        menu.addSeparator()
        a_rem = menu.addAction("Remove Files")

        action = menu.exec(self.panel.table.mapToGlobal(pos))
        if action == a_subj:
            self._batch_set(selection, "Subject")
        elif action == a_sess:
            self._batch_set(selection, "Session")
        elif action == a_rem:
            self._remove_files(selection)

    def _capture_table_selection(
        self,
        rows: list[int] | tuple[int, ...],
    ) -> DatasetTableSelection | None:
        capture = getattr(self.panel, "capture_table_selection", None)
        if callable(capture):
            selection = capture(list(rows))
            if isinstance(selection, DatasetTableSelection):
                return selection
        return None

    def _resolve_table_selection(
        self,
        selection: DatasetTableSelection,
        *,
        stale_title: str,
        action_description: str,
    ) -> list[int] | None:
        resolve = getattr(self.panel, "resolve_table_selection", None)
        if callable(resolve):
            rows = resolve(
                selection,
                stale_title=stale_title,
                action_description=action_description,
            )
            if isinstance(rows, list) and all(isinstance(row, int) for row in rows):
                return rows
        self._reject_stale_table_action(stale_title, action_description)
        return None

    def _reject_stale_table_action(
        self,
        title: str,
        action_description: str,
    ) -> None:
        show_warning(
            self.panel,
            title,
            "The selected Dataset files changed or could not be verified. "
            f"Refresh Dataset, then {action_description} again.",
        )
        update_panel = getattr(self.panel, "update_panel", None)
        if callable(update_panel):
            update_panel()

    def _batch_set(
        self,
        selection: DatasetTableSelection,
        attr,
    ):
        review_context = get_command_review_context(
            self.panel,
            CommandName.UPDATE_METADATA,
        )
        if review_context is None and has_real_application_context(self.panel):
            show_warning(
                self.panel,
                "Metadata Update Blocked",
                CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
            )
            return
        metadata_capability = (
            getattr(review_context, "capability", None)
            if review_context is not None
            else None
        )
        if review_context is not None and metadata_capability is None:
            show_warning(
                self.panel,
                "Metadata Update Blocked",
                CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
            )
            return
        if metadata_capability is not None and not metadata_capability.enabled:
            show_warning(
                self.panel,
                "Metadata Update Blocked",
                blocked_reason(
                    metadata_capability,
                    "Load raw data before updating metadata.",
                ),
            )
            return

        text, ok = QInputDialog.getText(self.panel, f"Set {attr}", f"Enter {attr}:")
        if ok and text:
            rows = self._resolve_table_selection(
                selection,
                stale_title="Review Metadata Again",
                action_description="edit metadata",
            )
            if rows is None:
                return
            updates = []
            for row in rows:
                if attr == "Subject":
                    updates.append(MetadataUpdate(index=row, subject=text))
                elif attr == "Session":
                    updates.append(MetadataUpdate(index=row, session=text))
            result = execute_application_command(
                self.panel,
                UpdateMetadataCommand(updates=updates),
                expected_publication_generation=selection.publication_generation,
            )
            if result is None:
                show_warning(
                    self.panel,
                    "Metadata Update Blocked",
                    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
                )
                return
            elif result.failed:
                if is_stale_publication_result(result):
                    show_warning(
                        self.panel,
                        "Review Metadata Again",
                        result.message,
                    )
                else:
                    show_error(self.panel, "Error", result.message)
                return

    def _remove_files(
        self,
        selection: DatasetTableSelection,
    ):
        review_context = get_command_review_context(
            self.panel,
            CommandName.REMOVE_FILES,
        )
        if review_context is None and has_real_application_context(self.panel):
            show_warning(
                self.panel,
                "Remove Files Blocked",
                CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
            )
            return
        remove_capability = (
            getattr(review_context, "capability", None)
            if review_context is not None
            else None
        )
        if review_context is not None and remove_capability is None:
            show_warning(
                self.panel,
                "Remove Files Blocked",
                CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
            )
            return
        if remove_capability is not None and not remove_capability.enabled:
            show_warning(
                self.panel,
                "Remove Files Blocked",
                blocked_reason(
                    remove_capability,
                    "Load raw data before removing files.",
                ),
            )
            return

        if ask_confirmation(
            self.panel,
            severity=AlertSeverity.WARNING,
            title="Confirm",
            message=f"Remove {len(selection.rows)} files?",
            confirm_text="Remove files",
            cancel_text="Cancel",
            destructive=True,
        ):
            rows = self._resolve_table_selection(
                selection,
                stale_title="Review File Removal Again",
                action_description="remove files",
            )
            if rows is None:
                return
            result = execute_application_command(
                self.panel,
                RemoveFilesCommand(indices=list(rows)),
                expected_publication_generation=selection.publication_generation,
            )
            if result is None:
                show_warning(
                    self.panel,
                    "Remove Files Blocked",
                    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
                )
                return
            elif result.failed:
                if is_stale_publication_result(result):
                    show_warning(
                        self.panel,
                        "Review File Removal Again",
                        result.message,
                    )
                else:
                    show_error(self.panel, "Error", result.message)
                return
