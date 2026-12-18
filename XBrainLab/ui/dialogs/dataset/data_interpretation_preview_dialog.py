"""Preview dialog for Data Interpretation import decisions."""

from __future__ import annotations

from typing import Any

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QFrame,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.dialogs.dataset.load_labels_step import LoadLabelsStep
from XBrainLab.ui.dialogs.dataset.recording_metadata_table import RecordingMetadataTable
from XBrainLab.ui.dialogs.dataset.smart_parser_dialog import SmartParserDialog
from XBrainLab.ui.dialogs.dataset.source_summary import SourceSummary
from XBrainLab.ui.dialogs.dataset.wizard_frame import ImportWizardFrame
from XBrainLab.ui.dialogs.dataset.wizard_state import LabelSourceState
from XBrainLab.ui.dialogs.dataset.wizard_tables import (
    configure_tree,
    fit_columns,
    fit_compact_height,
)
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    card,
    panel_header,
)

from .match_labels_step import MatchLabelsStep
from .review_import_step import ReviewImportStep


class DataInterpretationPreviewDialog(ImportWizardFrame):
    """Show scan, metadata, warning, and validation details before apply."""

    def __init__(
        self,
        parent: QWidget | None = None,
        scan_result: dict[str, Any] | None = None,
        preview: dict[str, Any] | None = None,
        validation_decision: dict[str, Any] | None = None,
        initial_step: str | None = None,
        choices: dict[str, Any] | None = None,
    ) -> None:
        self.scan_result = dict(scan_result or {})
        self.validation_decision = dict(validation_decision or {})
        self._initial_choices = dict(choices or {})
        self.source = SourceSummary(
            self.scan_result, dict(preview or {}), self._initial_choices
        )
        self._initial_step = str(initial_step or "")
        self._resume_step_after_accept = ""
        self._label_sources = LabelSourceState.from_review(
            self.scan_result,
            self.preview,
            self._initial_choices,
        )
        super().__init__(
            parent=parent,
            title="Import EEG Data",
            width=1040,
            height=640,
            defer_first_frame=True,
        )

    @property
    def preview(self) -> dict[str, Any]:
        return self.source.preview

    @property
    def decision(self) -> str:
        """Return the validation decision string."""
        return str(self.validation_decision.get("decision", "unknown"))

    def init_ui(self) -> None:
        self.labels = LoadLabelsStep(
            self,
            self._label_sources,
            self.preview,
            bids=self.source.is_bids,
            reviewed_skip=bool(self._initial_choices.get("skip_labels")),
        )
        self.labels.skipped.connect(self._go_next_step)
        self.labels.restore_requested.connect(self._restore_label_preview)
        self.labels.resized.connect(self._sync_scroll_policy)
        self.file_tree = RecordingMetadataTable(
            self.preview.get("metadata_preview"),
            list(self.source.recordings),
            self._initial_choices.get("metadata_overrides"),
        )

        self.match = MatchLabelsStep(
            self, self.source, self._label_sources, self._initial_choices
        )
        self.match.restore_labels.connect(self.labels.restore_labels)
        self.match.load_labels.connect(
            lambda: self._go_to_step(self._review_target_indices["Load Labels"])
        )
        self.match.resized.connect(self._sync_scroll_policy)
        self.match.changed.connect(self._match_changed)
        self.match.rule_changed.connect(self._sync_next_button_state)
        self.review = ReviewImportStep(
            self,
            self.match,
            self.file_tree,
            self.validation_decision,
        )
        self.review.navigate.connect(self._go_to_review_target)
        self.review.resized.connect(self._settle_review_step_layout)
        self.review.remapped.connect(self._sync_edited_review)
        self.labels.changed.connect(self.review.clear_label_remaps)
        self.labels.changed.connect(self.match.refresh_sources)
        builders = (
            self.source.build,
            self.labels.build,
            self._build_metadata_step,
            self.match.build,
            self.review.build,
        )
        self._build_frame(
            builders,
            remap=self.review.remap_required,
            previous=self._go_previous_step,
            advance=self._go_next_step,
            fit_trees=self._fit_step_trees,
            fit_review=lambda: self.review.review_grid.fit_rows(),
        )
        index = self._review_target_indices.get(self._initial_step)
        if index is not None:
            self.step_stack.setCurrentIndex(index)
        self._sync_step_state(initial=True)

    def _restore_label_preview(self) -> None:
        self._resume_step_after_accept = "Load Labels"
        self.accept()

    def _build_metadata_step(self, title: str, layout: QVBoxLayout) -> None:
        layout.addWidget(panel_header(title))
        self.smart_parse_btn = QPushButton(
            "Adjust parsing" if self.source.is_bids else "Smart Parse metadata"
        )
        self.smart_parse_btn.setObjectName("DataImportToolButton")
        self.smart_parse_btn.clicked.connect(self._run_smart_parse)
        configure_tree(self.file_tree)
        fit_compact_height(self.file_tree, min_height=86)
        metadata_tool_holder = QFrame()
        metadata_tool_holder.setObjectName("DataImportMetadataToolHolder")
        metadata_tool_layout = QVBoxLayout(metadata_tool_holder)
        metadata_tool_layout.setContentsMargins(0, 3, 0, 0)
        metadata_tool_layout.setSpacing(0)
        metadata_tool_layout.addWidget(self.smart_parse_btn)
        metadata_table_card, metadata_table_layout = card(
            "Metadata", action=metadata_tool_holder
        )
        metadata_summary = QLabel(self.file_tree.metadata_caption())
        metadata_summary.setObjectName("DataImportSummaryValue")
        metadata_summary.setWordWrap(False)
        metadata_summary.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        metadata_table_layout.addWidget(metadata_summary)
        metadata_table_layout.addWidget(self.file_tree)
        layout.addWidget(metadata_table_card)

    def _go_next_step(self) -> None:
        refresh = self._sync_next_button_state()
        if not self.next_button.isEnabled():
            return
        current = self.step_stack.currentIndex()
        targets = self._review_target_indices
        if current == targets["Load Labels"] and self._label_sources.changed:
            self._resume_step_after_accept = "Review Metadata"
        elif refresh:
            self._resume_step_after_accept = "Match Labels"
        elif current == targets["Match Labels"] and self.review.all_actions_edited():
            self._resume_step_after_accept = "Review and Import"
        else:
            self._go_to_step(current + 1)
            return
        self.accept()

    def _go_previous_step(self) -> None:
        self._go_to_step(self.step_stack.currentIndex() - 1)

    def _go_to_step(self, index: int) -> None:
        bounded_index = max(0, min(index, self.step_stack.count() - 1))
        self.step_stack.setCurrentIndex(bounded_index)
        self.step_stack.updateGeometry()
        self._reset_step_scroll_position()
        self._sync_step_state()
        QTimer.singleShot(0, self._reset_step_scroll_position)

    def _sync_step_state(self, *, initial: bool = False) -> None:
        if not hasattr(self, "step_stack"):
            return
        current = self.step_stack.currentIndex()
        total = len(self._step_titles)
        self._sync_step_labels(current)
        self.back_button.setEnabled(current > 0)
        final_step = current == total - 1
        self.next_button.setVisible(not final_step)
        self.apply_button.setVisible(final_step)
        self._fit_step_trees()
        # Populate the review only once all replacement selectors are mounted.
        # It also updates Next, Apply and Save from the same submission facts.
        if initial or final_step:
            self._sync_edited_review()
        else:
            self._sync_next_button_state()
        if not final_step:
            self.review.confirmation_label.hide()
            self.review.save_recipe_check.hide()
        # Settle the final-step window size before returning to the event loop.
        # Deferring this resize paints one frame at the previous step's height.
        self._sync_step_dialog_geometry()
        self._sync_scroll_policy()
        if final_step:
            QTimer.singleShot(0, self._settle_review_step_layout)

    def _settle_review_step_layout(self) -> None:
        """Finish wrapped final-step geometry after the visible width is known."""
        if (
            not hasattr(self, "step_stack")
            or self.step_stack.currentIndex() != self.step_stack.count() - 1
        ):
            return
        self.review.review_grid.fit_rows()
        self._sync_step_dialog_geometry()
        self._sync_scroll_policy()

    def get_result(self) -> dict[str, Any]:
        choices = self.review.edited_choices(
            restore_labels=self._resume_step_after_accept == "Load Labels"
        )
        submission = self.review.render(choices).submission
        if self._label_sources.skip_labels or self._initial_choices.get("skip_labels"):
            choices["skip_labels"] = self._label_sources.skip_labels
            if self._resume_step_after_accept and self._label_sources.excluded_carriers:
                choices["excluded_label_carriers"] = list(
                    self._label_sources.excluded_carriers
                )
        result: dict[str, Any] = {
            "confirmed": submission.can_submit_for_backend_review,
            "save_recipe": self.review.save_recipe_check.isChecked(),
            "choices": choices,
        }
        if self._label_sources.changed:
            result["label_sources"] = list(self._label_sources.extra_sources)
            result["label_sources_changed"] = True
        if self._resume_step_after_accept:
            result["resume_step"] = self._resume_step_after_accept
        return result

    def _run_smart_parse(self) -> None:
        filepaths = self.file_tree.recording_paths()
        if not filepaths:
            return
        dialog = SmartParserDialog(filepaths, self)
        if not dialog.exec():
            return
        results = dialog.get_result()
        if not isinstance(results, dict):
            return
        self.file_tree.apply_parsed_values(results)

    def _fit_all_tree_columns_to_viewport(self) -> None:
        fit_columns(self.file_tree)
        fit_columns(self.match.internal.event_tree, self.match.internal.events.roles)

    def _fit_step_trees(self) -> None:
        fit_compact_height(self.file_tree, min_height=90, row_height_extra=2)
        self._fit_all_tree_columns_to_viewport()
        self.match.internal.fit_tree()

    def _match_changed(self) -> None:
        self._sync_apply_state(
            refresh_review=self.step_stack.currentIndex() == self.step_stack.count() - 1
        )

    def _sync_edited_review(self) -> None:
        self._sync_apply_state(refresh_review=True)

    def _sync_apply_state(self, *, refresh_review: bool = False) -> None:
        if not hasattr(self, "apply_button"):
            self._sync_next_button_state()
            return
        render = self.review.render()
        self._sync_next_button_state(render.placement_needs_review)
        can_submit = render.submission.can_submit_for_backend_review
        self.review.sync_save(can_submit)
        if refresh_review:
            self.review.refresh(
                render,
                final_step=self.step_stack.currentIndex()
                == self.step_stack.count() - 1,
            )

        # EnabledChange can synchronously edit a mapping and refresh both buttons.
        self.apply_button.setEnabled(can_submit)
        self.review.save_recipe_check.setEnabled(self.apply_button.isEnabledTo(self))

    def _sync_next_button_state(self, needs_review: bool | None = None) -> bool:
        """Render Next and report whether it requests a backend refresh."""
        if not hasattr(self, "next_button"):
            return False
        current = self.step_stack.currentIndex()
        matching = current == self._review_target_indices["Match Labels"]
        refresh = matching and self.match.requires_refresh()
        if matching and not refresh and needs_review is None:
            needs_review = self.match.needs_review()
        blocked = matching and not refresh and bool(needs_review)
        self.next_button.setEnabled(not blocked)
        tooltip = ""
        if refresh:
            self.next_button.setText("Refresh label preview")
            tooltip = "Refresh the preview using the selected label source and field."
        elif current + 1 < len(self._step_titles):
            self.next_button.setText(f"Next: {self._step_titles[current + 1]}")
            if blocked:
                tooltip = (
                    "Resolve label matching before continuing to Review and Import."
                )
        self.next_button.setToolTip(tooltip)
        return refresh

    def _go_to_review_target(self, target_step: str) -> None:
        index = self._review_target_indices.get(target_step)
        if index is None:
            return
        self._go_to_step(index)
        self._focus_review_target(target_step)

    def _focus_review_target(self, target_step: str) -> None:
        if target_step == "Review Metadata" and hasattr(self, "file_tree"):
            self.file_tree.setFocus(Qt.FocusReason.OtherFocusReason)
            item = self.file_tree.topLevelItem(0)
            if item is not None:
                self.file_tree.setCurrentItem(item)
            return
        if target_step == "Match Labels":
            self.match.placement.placement_card.setFocus(
                Qt.FocusReason.OtherFocusReason
            )
            return
        if target_step == "Load Labels":
            self.labels.add_label_file_btn.setFocus(Qt.FocusReason.OtherFocusReason)
