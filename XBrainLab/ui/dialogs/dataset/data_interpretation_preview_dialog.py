"""Preview dialog for Data Interpretation import decisions."""

from __future__ import annotations

from typing import Any

from PyQt6.QtCore import QSignalBlocker, QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QGroupBox,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.dialogs.dataset.event_editors import EventEditors, staged_roles
from XBrainLab.ui.dialogs.dataset.event_value_decision_editor import (
    EventValueDecisionEditor,
)
from XBrainLab.ui.dialogs.dataset.internal_event_step import InternalEventStepMixin
from XBrainLab.ui.dialogs.dataset.label_placement_draft import (
    CarrierPlacementDraft,
    reviewed_placements,
)
from XBrainLab.ui.dialogs.dataset.label_placement_step import LabelPlacementStepMixin
from XBrainLab.ui.dialogs.dataset.load_labels_step import LoadLabelsStep
from XBrainLab.ui.dialogs.dataset.pairing_view import PairingView
from XBrainLab.ui.dialogs.dataset.placement_options import (
    PlacementOptions,
    TargetEvents,
)
from XBrainLab.ui.dialogs.dataset.placement_panels import conversion_card
from XBrainLab.ui.dialogs.dataset.recording_metadata_table import RecordingMetadataTable
from XBrainLab.ui.dialogs.dataset.review_import_presenter import (
    adapt_serialized_validation_decision,
)
from XBrainLab.ui.dialogs.dataset.review_import_step import (
    ReviewImportStepMixin,
)
from XBrainLab.ui.dialogs.dataset.review_presenter import recipe_action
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
    ReviewGrid,
    card,
    clear_layout,
    combo_current_data,
    label_source_selector,
    panel_header,
    remap_choices,
)


class DataInterpretationPreviewDialog(
    InternalEventStepMixin,
    LabelPlacementStepMixin,
    ReviewImportStepMixin,
    ImportWizardFrame,
):
    """Show scan, metadata, warning, and validation details before apply."""

    def __init__(
        self,
        parent=None,
        scan_result: dict[str, Any] | None = None,
        preview: dict[str, Any] | None = None,
        validation_decision: dict[str, Any] | None = None,
        initial_step: str | None = None,
        choices: dict[str, Any] | None = None,
    ):
        self.scan_result = dict(scan_result or {})
        self.preview = dict(preview or {})
        self._recipe_remaps = self._replacement_options(
            self.preview.get("recipe_reload_summary")
        )
        self.validation_decision = dict(validation_decision or {})
        self._validation_review = adapt_serialized_validation_decision(
            self.validation_decision
        )
        self._initial_choices = dict(choices or {})
        self.source = SourceSummary(
            self.scan_result, self.preview, self._initial_choices
        )
        self._initial_step = str(initial_step or "")
        self._resume_step_after_accept = ""
        self.event_value_editor: EventValueDecisionEditor | None = None
        self.label_values_card_title: QLabel | None
        self._carrier_plans: dict[str, CarrierPlacementDraft] = {}
        self._eeg_file_remap_widgets: dict[str, QComboBox] = {}
        self._label_carrier_remap_widgets: dict[str, QComboBox] = {}
        self.events = EventEditors(
            self.preview,
            self._initial_choices,
            self._handle_event_value_decisions_changed,
        )
        self._internal_event_user_roles = staged_roles(self._initial_choices)
        self._internal_event_codes: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())
        # An empty selection explicitly clears all targets. None follows defaults.
        self._target_event_code_selection: list[str] | None = None
        self._time_model_rule_touched = False
        self._label_rule_controls_changed = False
        self._save_recipe_preference: bool | None = None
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
    def decision(self) -> str:
        """Return the validation decision string."""
        return str(self.validation_decision.get("decision", "unknown"))

    def init_ui(self) -> None:
        builders = (
            self.source.build,
            self._build_load_labels_step,
            self._build_metadata_step,
            self._build_match_labels_step,
            self._build_review_step,
        )
        self._build_frame(
            builders,
            remap=self.decision == "blocked" and bool(self._recipe_remaps),
            previous=self._go_previous_step,
            advance=self._go_next_step,
            fit_trees=self._fit_step_trees,
            fit_review=lambda: self.review_grid.fit_rows(),
        )
        index = self._review_target_indices.get(self._initial_step)
        if index is not None:
            self.step_stack.setCurrentIndex(index)
        self._sync_step_state(initial=True)

    def _build_load_labels_step(self, title: str, layout: QVBoxLayout) -> None:
        self.labels = LoadLabelsStep(
            self,
            self._label_sources,
            self.preview,
            bids=self.source.is_bids,
            reviewed_skip=bool(self._initial_choices.get("skip_labels")),
        )
        self.labels.changed.connect(
            self._sync_label_placement_after_label_sources_changed
        )
        self.labels.skipped.connect(self._go_next_step)
        self.labels.restore_requested.connect(self._restore_label_preview)
        self.labels.resized.connect(self._sync_scroll_policy)
        self.labels.build(title, layout)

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
        self.file_tree = RecordingMetadataTable(
            self.preview.get("metadata_preview"),
            list(self.source.recordings),
            self._initial_choices.get("metadata_overrides"),
        )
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

    def _build_match_labels_step(self, title: str, layout: QVBoxLayout) -> None:
        self.match_advanced_toggle = QPushButton("Advanced details")
        self.match_advanced_toggle.setObjectName("DataImportTertiaryButton")
        self.match_advanced_toggle.setCheckable(True)
        self.match_advanced_toggle.setChecked(False)
        self.match_advanced_toggle.setToolTip("Show event roles and source evidence.")
        self.match_advanced_toggle.toggled.connect(self._set_match_advanced_visible)
        layout.addWidget(
            panel_header(
                title,
                action=self.match_advanced_toggle,
            )
        )
        self._targets = TargetEvents(self._internal_event_preview_payload())
        self._load_carrier_plans()

        label_source_card, label_source_layout = card("Label source")
        self.label_source_mode_combo = label_source_selector(
            self,
            label_source_layout,
            loaded=bool(self._carrier_plans),
            bids=self.source.is_bids,
            embedded=str(self._initial_choices.get("label_carrier") or "").strip()
            == "embedded_events",
        )
        self.label_source_mode_combo.currentIndexChanged.connect(
            self._handle_label_source_mode_changed
        )
        self.label_source_mode_combo.activated.connect(self._restore_skipped_source)
        layout.addWidget(label_source_card)

        self.internal_event_card, internal_event_layout = card(
            "Events inside EEG files"
        )
        self._build_internal_event_card(internal_event_layout)
        layout.addWidget(self.internal_event_card)

        self.pairing_card, pairing_layout = card("File pairing")
        self.pairing = PairingView(
            pairing_layout, self.source.recordings, self._refresh_pairing_status
        )
        self.pairing.populate(self._carrier_plans)
        layout.addWidget(self.pairing_card)

        self.label_table_fallback_card, self.label_table_fallback_reason_label = (
            conversion_card(
                self,
                lambda: self._go_to_step(self._review_target_indices["Load Labels"]),
            )
        )
        layout.addWidget(self.label_table_fallback_card)

        self.label_values_card, label_values_layout = card("Label values and placement")
        self.label_values_card_title = self.label_values_card.findChild(
            QLabel,
            "DataImportCardTitle",
        )
        self._build_label_values_card(label_values_layout)
        self.event_value_editor = EventValueDecisionEditor(
            self._event_value_carrier_plans(),
            self.label_values_card,
        )
        self.event_value_editor.decisions_changed.connect(
            self._handle_event_value_decisions_changed
        )
        label_values_layout.addWidget(self.event_value_editor)
        self._build_placement_card(label_values_layout)
        layout.addWidget(self.label_values_card)

        self.event_group = QGroupBox("Class names and event use")
        self.event_group.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )
        self.event_layout = QVBoxLayout(self.event_group)
        self.event_layout.setContentsMargins(12, 10, 12, 12)
        self.event_layout.setSpacing(6)
        self.event_tree = QTreeWidget()
        self.event_tree.setHeaderLabels(["Label or EEG event", "Use as", "Class name"])
        self.event_tree.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed,
        )
        self.event_layout.addWidget(self.event_tree)
        layout.addWidget(self.event_group)
        self._refresh_label_source_mode()
        self._set_match_advanced_visible(False)

    def _build_review_step(self, title: str, layout: QVBoxLayout) -> None:
        self.confirmation_label = QLabel(self._confirmation_text())
        self.confirmation_label.setObjectName("InterpretationConfirmation")
        self.confirmation_label.setWordWrap(True)
        self.save_recipe_check = QPushButton("Save recipe")
        self.save_recipe_check.setObjectName("DataImportReviewAction")
        self.save_recipe_check.setCheckable(True)
        self.save_recipe_check.clicked.connect(self._remember_save_recipe_preference)
        self.save_recipe_check.setToolTip(
            "Save the selected EEG files, metadata, label source, and label mapping."
        )

        layout.addWidget(panel_header(title))
        layout.addWidget(self.confirmation_label)
        self.review_actions_panel = QWidget()
        self.review_actions_panel.setObjectName("DataImportActionItemsPanel")
        self.review_actions_layout = QVBoxLayout(self.review_actions_panel)
        self.review_actions_layout.setContentsMargins(0, 0, 0, 0)
        self.review_actions_layout.setSpacing(10)
        layout.addWidget(self.review_actions_panel)

        self.import_review_card, import_review_layout = card("Import review")
        self.review_grid = ReviewGrid(self.save_recipe_check, self._go_to_review_target)
        import_review_layout.addLayout(self.review_grid)
        self._build_recipe_replacements(import_review_layout)
        layout.addWidget(self.import_review_card)

    def _register_match_advanced_widget(self, widget: QWidget) -> None:
        widget.setProperty("advancedEvidence", True)
        widget.setVisible(self.match_advanced_toggle.isChecked())

    def _set_match_advanced_visible(self, visible: bool) -> None:
        # Detached event tables are deleted on the next Qt turn. Only update
        # descendants of the current tables, without keeping old wrappers.
        for panel in (self.placement_detail_stack, self.event_group):
            for label in panel.findChildren(QLabel):
                if label.property("advancedEvidence"):
                    label.setVisible(visible)
        if self.event_value_editor is not None:
            self.event_value_editor.set_advanced_visible(visible)
        self._sync_scroll_policy()

    def _label_source_mode(self) -> str:
        return combo_current_data(self.label_source_mode_combo)

    def _refresh_label_source_mode(self) -> None:
        self._refresh_event_detail_view()
        external = self._label_source_mode() == "loaded_label_files"
        bids = self.source.is_bids
        reason = self._label_table_fallback_reason()
        fallback = external and bool(reason)
        show_values = external and not fallback
        self.pairing_card.setVisible(external and not bids)
        self.label_values_card.setVisible(show_values)
        if self.event_value_editor is not None:
            self.event_value_editor.setVisible(
                show_values and self.event_value_editor.has_rows()
            )
        self.placement_card.setVisible(show_values and not bids)
        if self.label_values_card_title is not None:
            self.label_values_card_title.setText(
                "BIDS label values" if bids else "Label values and placement"
            )
        self._refresh_label_table_fallback(reason)

        details = self.events.roles or self.events.names
        self.internal_event_card.setVisible(
            not external and not details and not any(self._internal_event_codes)
        )
        self.event_group.setVisible(
            (bool(details) or self.event_layout.count() > 1)
            and not fallback
            and (not external or bool(self.events.names))
        )
        self._sync_scroll_policy()

    def _restore_skipped_source(self) -> None:
        # A user may choose the current item to undo Skip. A changed index
        # has already rebuilt the editors and cleared Skip before activation.
        if self._label_sources.skip_labels:
            self._handle_label_source_mode_changed()

    def _handle_label_source_mode_changed(self) -> None:
        if self._label_sources.skip_labels:
            self.labels.set_skip(False)
            self.labels.label_sources_label.clear()
            self.labels.label_sources_label.hide()
        self._refresh_label_source_mode()
        self._sync_apply_state()

    def _refresh_event_detail_view(self) -> None:
        clear_layout(self.event_layout, keep=self.event_tree)
        mode = self._label_source_mode()
        internal = mode == "internal_events"
        self.events.reset(self.event_tree, internal=internal)
        unread_bids = (
            internal
            and self.source.is_bids
            and not self._internal_event_preview_payload()
        )
        value_editor = (
            mode == "loaded_label_files"
            and self.event_value_editor is not None
            and self.event_value_editor.has_rows()
        )
        # An unread BIDS preview may still carry staged roles. Keep the reviewed
        # codes even when no class editors are mounted until the next refresh.
        names = {} if value_editor else self.events.class_map()
        training, other = self._internal_event_rows(names) if internal else ([], [])
        self._internal_event_codes = (
            tuple(row["code"].strip() for row in training),
            tuple(row["code"].strip() for row in other),
        )
        if not value_editor and not unread_bids:
            if names:
                if not internal:
                    names = dict(
                        sorted(names.items(), key=lambda item: item[0].casefold())
                    )
                self.events.names = names
            elif not training:
                self.event_group.setTitle("Event use")
                self.events.populate_roles(
                    self.event_tree,
                    has_carriers=bool(self.scan_result.get("label_carriers")),
                )
        configure_tree(self.event_tree, self.events.roles)
        self._fit_event_tree_height()
        self.event_tree.setVisible(bool(self.events.roles))
        if internal and not unread_bids:
            self._build_internal_event_rules_view(training, other)
            # Newly inserted rows enter the layout on the next Qt event turn.
            if self.isVisible():
                QTimer.singleShot(0, self._sync_scroll_policy)
        elif self.events.names:
            self.event_group.setTitle("")
            self._add_event_section_title("Class names")
            class_map_rows_widget = self.events.class_table()
            self.event_layout.addWidget(class_map_rows_widget)
            class_map_rows_widget.setVisible(True)
            self.event_group.setMaximumHeight(
                class_map_rows_widget.sizeHint().height() + 68,
            )
        else:
            self.event_group.setMaximumHeight(16777215)
        self.internal_event_status_label.setText(self._internal_event_status_text())

    def _refresh_pairing_status(self) -> None:
        self._refresh_label_table_fallback(self._label_table_fallback_reason())
        self._refresh_label_rule_status()
        self._sync_apply_state()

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
        elif current == targets["Match Labels"] and self._all_review_actions_edited():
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
            self.confirmation_label.hide()
            self.save_recipe_check.hide()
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
        self.review_grid.fit_rows()
        self._sync_step_dialog_geometry()
        self._sync_scroll_policy()

    def get_result(self) -> dict[str, Any]:
        choices = self._edited_choices()
        submission = self._review_render(choices).submission
        if self._label_sources.skip_labels or self._initial_choices.get("skip_labels"):
            choices["skip_labels"] = self._label_sources.skip_labels
            if self._resume_step_after_accept and self._label_sources.excluded_carriers:
                choices["excluded_label_carriers"] = list(
                    self._label_sources.excluded_carriers
                )
        result: dict[str, Any] = {
            "confirmed": submission.can_submit_for_backend_review,
            "save_recipe": self.save_recipe_check.isChecked(),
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
        fit_columns(self.event_tree, self.events.roles)

    def _fit_step_trees(self) -> None:
        fit_compact_height(self.file_tree, min_height=90, row_height_extra=2)
        self._fit_all_tree_columns_to_viewport()
        self._fit_event_tree_height()

    def _fit_event_tree_height(self) -> None:
        if not hasattr(self, "event_tree"):
            return
        fit_compact_height(
            self.event_tree,
            min_height=72,
            row_height_extra=1,
        )
        if hasattr(self, "event_group"):
            if self.event_tree.isVisible() and self.event_layout.count() == 1:
                self.event_group.setMaximumHeight(self.event_tree.maximumHeight() + 36)
            else:
                self.event_group.setMaximumHeight(16777215)
                self.event_group.updateGeometry()

    def _value_decision_edits(self) -> dict[str, Any]:
        editor = self.event_value_editor
        return editor.changed_decisions_by_carrier() if editor is not None else {}

    def _load_carrier_plans(self) -> None:
        self._carrier_plans = reviewed_placements(
            self._label_sources,
            self.source.recordings,
            self._initial_choices.get("label_carrier_choices"),
            self._carrier_plans,
            self._value_decision_edits(),
        )
        self._options = PlacementOptions(self._carrier_plans, self._targets)

    def _edited_choices(self) -> dict[str, Any]:
        choices: dict[str, Any] = {}
        if metadata := self.file_tree.edited_fields():
            choices["metadata_overrides"] = metadata
        if remap := remap_choices(self._eeg_file_remap_widgets):
            choices["eeg_file_remap"] = remap
        if (
            self._label_sources.skip_labels
            or self._resume_step_after_accept == "Load Labels"
        ):
            return choices

        choices.update(self._label_edits())
        return choices

    def _event_value_decisions_ready_for_recheck(self) -> bool:
        editor = self.event_value_editor
        return bool(editor is not None and editor.is_complete() and editor.has_edits())

    def _all_review_actions_edited(self) -> bool:
        """Called only after Match Labels has passed the placement check."""
        review = self._validation_review
        targets = {item.target_step for item in review.actionable_items}
        return bool(
            review.is_valid
            and targets
            and not self._recordings_need_review()
            and targets <= self._edited_action_targets(self._edited_choices())
        )

    def _event_value_carrier_plans(self) -> list[dict[str, Any]]:
        return [draft.reviewed for draft in self._carrier_plans.values()]

    def _handle_event_value_decisions_changed(self) -> None:
        self._sync_apply_state(
            refresh_review=self.step_stack.currentIndex() == self.step_stack.count() - 1
        )

    def _sync_edited_review(self) -> None:
        self._sync_apply_state(refresh_review=True)

    def _sync_apply_state(self, *, refresh_review: bool = False) -> None:
        if not hasattr(self, "apply_button"):
            self._sync_next_button_state()
            return
        render = self._review_render()
        self._sync_next_button_state(render.placement_needs_review)
        can_submit = render.submission.can_submit_for_backend_review
        checked = can_submit and bool(self._save_recipe_preference)
        with QSignalBlocker(self.save_recipe_check):
            self.save_recipe_check.setChecked(checked)
        self.save_recipe_check.setText(recipe_action(checked))
        if refresh_review:
            self._refresh_review(render)

        # EnabledChange can synchronously edit a mapping and refresh both buttons.
        self.apply_button.setEnabled(can_submit)
        self.save_recipe_check.setEnabled(self.apply_button.isEnabledTo(self))

    def _sync_next_button_state(self, needs_review: bool | None = None) -> bool:
        """Render Next and report whether it requests a backend refresh."""
        if not hasattr(self, "next_button"):
            return False
        current = self.step_stack.currentIndex()
        matching = current == self._review_target_indices["Match Labels"]
        refresh = matching and self._label_preview_requires_backend_refresh()
        if matching and not refresh and needs_review is None:
            needs_review = self._label_placement_needs_review()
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

    def _remember_save_recipe_preference(self, checked: bool) -> None:
        self._save_recipe_preference = bool(checked)
        self.save_recipe_check.setText(recipe_action(checked))
        self._refresh_review_import_summary()

    @staticmethod
    def _replacement_options(summary: Any) -> dict[str, list[dict[str, Any]]]:
        """Bind the selectors and their required counts to the same reviewed options."""
        if not isinstance(summary, dict):
            return {}
        result = {}
        for kind in ("eeg_file", "label_carrier"):
            options = summary.get(f"{kind}_remap_options") or []
            rows = [item for item in options if isinstance(item, dict)]
            if rows:
                result[kind] = rows
        return result
