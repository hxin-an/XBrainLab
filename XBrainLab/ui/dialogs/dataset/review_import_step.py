"""Review and Import step helpers for the Data Import wizard."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import QObject, QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.load_data.pairing import (
    LabelPairingResult,
)
from XBrainLab.ui.components.presentation import ElidingLabel
from XBrainLab.ui.dialogs.dataset.review_import_presenter import (
    SubmissionFacts,
    SubmissionProjection,
    ValidationActionSeverity,
    adapt_serialized_validation_decision,
    eeg_data_summary,
    project_submission,
)
from XBrainLab.ui.dialogs.dataset.review_presenter import (
    ReviewRow,
    compact_review_rows,
    merge_review_rows,
    recipe_change_notes,
)
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    ReviewGrid,
    card,
    clear_layout,
    panel_header,
    prepare_table_combo,
    remap_choices,
)

from . import review_presenter as presenter
from .match_labels_step import MatchLabelsStep
from .recording_metadata_table import RecordingMetadataTable
from .wizard_state import WIZARD_STEPS


@dataclass(frozen=True)
class _ReviewRender:
    """Inputs shared by the review controls during one synchronous update."""

    submission: SubmissionProjection
    placement_needs_review: bool
    pairing: LabelPairingResult | None
    resolved_targets: set[str]


class ReviewImportStep(QObject):
    """Project the reviewed decision and current edits into one submission."""

    navigate = pyqtSignal(str)
    resized = pyqtSignal()
    remapped = pyqtSignal()

    def __init__(
        self,
        parent: QWidget,
        match: MatchLabelsStep,
        metadata: RecordingMetadataTable,
        validation: dict[str, Any],
    ) -> None:
        super().__init__(parent)
        self.match = match
        self.source = match.source
        self.file_tree = metadata
        self._validation_review = adapt_serialized_validation_decision(validation)
        self.decision = str(validation.get("decision", "unknown"))
        self._recipe_remaps = self._replacement_options(
            self.source.preview.get("recipe_reload_summary")
        )
        self._eeg_file_remap_widgets: dict[str, QComboBox] = {}
        self._label_carrier_remap_widgets: dict[str, QComboBox] = {}
        self._save_recipe_preference = False

    @property
    def remap_required(self) -> bool:
        return self.decision == "blocked" and bool(self._recipe_remaps)

    def clear_label_remaps(self) -> None:
        self._label_carrier_remap_widgets.clear()

    def edited_choices(self, *, restore_labels: bool = False) -> dict[str, Any]:
        choices: dict[str, Any] = {}
        if metadata := self.file_tree.edited_fields():
            choices["metadata_overrides"] = metadata
        if remap := remap_choices(self._eeg_file_remap_widgets):
            choices["eeg_file_remap"] = remap
        if not (self.match.sources.skip_labels or restore_labels):
            choices.update(self.match.edits())
            if remap := remap_choices(self._label_carrier_remap_widgets):
                choices["label_carrier_remap"] = remap
        return choices

    def build(self, title: str, layout: QVBoxLayout) -> None:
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
        self.review_grid = ReviewGrid(self.save_recipe_check, self.navigate.emit)
        import_review_layout.addLayout(self.review_grid)
        self._build_recipe_replacements(import_review_layout)
        layout.addWidget(self.import_review_card)

    def status_rows(self, render: _ReviewRender | None = None) -> list[dict[str, str]]:
        render = render or self.render()
        metadata_status, metadata_row_summary, metadata_action = (
            self.file_tree.review_status(
                bids=self.source.is_bids,
            )
        )
        label_source_status = "Missing" if self.match.active_files == {} else "Ready"
        label_placement_status = (
            "Skipped" if self.match.sources.skip_labels else "Ready"
        )
        label_placement_summary = self.match.placement_text(render.pairing)
        if not self.match.sources.skip_labels and self.match.needs_conversion():
            label_placement_status = "Action required"
        elif render.placement_needs_review or (
            self._validation_review.requires_action_at("Match Labels")
            and render.submission.recheck_kind
            not in {"event_values", "interpretation_choices"}
        ):
            label_placement_status = "Needs review"

        rows = [
            {
                "item": "EEG data",
                "status": "Ready" if self.source.file_count else "Missing",
                "summary": self._review_eeg_data_text(),
            },
            {
                "item": "Metadata",
                "status": metadata_status,
                "summary": metadata_row_summary,
                "action": metadata_action,
                "target_step": "Review Metadata",
            },
            {
                "item": "Label source",
                "status": label_source_status,
                "summary": self.match.source_text(),
            },
            {
                "item": "Label placement",
                "status": label_placement_status,
                "summary": label_placement_summary,
                "target_step": "Match Labels",
                "action": (
                    "Go to Match Labels"
                    if label_placement_status in {"Needs review", "Action required"}
                    else ""
                ),
            },
            presenter.resource_status(self.source.preview.get("resource_preflight")),
            presenter.recipe_status(
                self.save_recipe_check.isChecked(),
                loaded=self._has_loaded_import_recipe() and not self._recipe_remaps,
            ),
        ]

        return presenter.annotate_status_rows(rows, self._review_notes_by_row(render))

    def _review_notes_by_row(
        self, render: _ReviewRender
    ) -> dict[str, list[tuple[str, str]]]:
        notes: dict[str, list[tuple[str, str]]] = defaultdict(list)
        formats = presenter.scoped_format_notes(
            self.source.preview.get("format_capabilities")
            or self.source.scan_result.get("format_capabilities")
            or (),
            scanned=self.source.scan_result.get("eeg_files") or (),
            recordings=self.source.recordings,
            label_files=self.match.active_files,
            skip_labels=self.match.sources.skip_labels,
            excluded=self.match.sources.is_excluded,
        )
        for group in (self._validation_review_notes(render), formats):
            for item, title, detail in group:
                notes[item].append((title, detail))
        notes["Recipe"].extend(
            recipe_change_notes(self.source.preview.get("recipe_reload_summary"))
        )
        return notes

    def _validation_review_notes(
        self, render: _ReviewRender
    ) -> Iterator[tuple[str, str, str]]:
        review = self._validation_review
        notes: list[ReviewRow] = []
        if review.is_valid:
            notes = self._unresolved_review_rows(
                render,
                [
                    item.to_review_row()
                    for item in review.action_items
                    if (
                        item.severity in {"warning", "limited"}
                        or (
                            review.decision == "blocked"
                            and item.severity == "needs_confirmation"
                        )
                    )
                ],
            )
        known_issues = {row[1] for row in notes}
        for issue in self.match.bids_carrier_notes():
            if issue not in known_issues:
                notes.append(("Match Labels", issue, "", ""))
                known_issues.add(issue)

        yield from presenter.decision_notes(
            notes, skip_labels=self.match.sources.skip_labels
        )

    def _has_loaded_import_recipe(self) -> bool:
        summary = self.source.preview.get("recipe_reload_summary")
        return isinstance(summary, dict) and bool(summary)

    def _recordings_need_review(self) -> bool:
        return self.file_tree.has_missing_subject() or self.source.file_count <= 0

    def render(self, choices: dict[str, Any] | None = None) -> _ReviewRender:
        review = self._validation_review
        pairing = self.match.pairing_result() if self.match.active_files else None
        edited: set[str] = set()
        blocked = review.is_valid and review.decision == "blocked"
        if blocked:
            if choices is None:
                choices = self.edited_choices()
            edited = self._edited_action_targets(choices)
        selection = choices.get("internal_event_selection") if choices else None
        needs_review = self.match.needs_review(pairing, selection)
        complete, resolved = self._remap_progress()
        blockers = review.blocking_action_targets if blocked else frozenset()
        facts = SubmissionFacts(
            validation=review,
            resource_blocked=presenter.resource_risk(
                self.source.preview.get("resource_preflight")
            )
            == "blocking",
            has_unresolved_required_decisions=needs_review
            or self._recordings_need_review(),
            has_complete_remap_choices=complete,
            event_values_ready_for_recheck=blocked
            and self.match.values_ready_for_recheck(),
            interpretation_choices_ready_for_recheck=bool(blockers)
            and blockers <= edited,
        )
        submission = project_submission(facts)
        if submission.recheck_kind:
            resolved.update(edited)
        return _ReviewRender(submission, needs_review, pairing, resolved)

    def _remap_progress(self) -> tuple[bool, set[str]]:
        """Partial remaps suppress only their own review items."""
        resolved: set[str] = set()
        required = selected = 0
        for kind, widgets, targets in (
            ("eeg_file", self._eeg_file_remap_widgets, ("Choose EEG Data",)),
            (
                "label_carrier",
                self._label_carrier_remap_widgets,
                ("Load Labels", "Match Labels"),
            ),
        ):
            count = len(self._recipe_remaps.get(kind, ()))
            if count:
                filled = len(remap_choices(widgets))
                required += count
                selected += filled
                if filled == count:
                    resolved.update(targets)
        return required > 0 and selected == required, resolved

    def _edited_action_targets(self, choices: dict[str, Any]) -> set[str]:
        edited_targets: set[str] = set()
        if (
            self.source.is_bids
            and self.match.sources.skip_labels
            and not self.match.initial.get("skip_labels")
        ):
            edited_targets.update({"Load Labels", "Match Labels"})
        if (
            self.source.is_bids
            and choices.get("label_carrier") == "embedded_events"
            and choices.get("internal_event_selection", {}).get("label_event_codes")
            and choices["internal_event_selection"]
            != self.match.initial.get("internal_event_selection")
        ):
            edited_targets.add("Load Labels")
        if choices.get("metadata_overrides"):
            edited_targets.add("Review Metadata")
        if any(
            choices.get(key)
            for key in (
                "class_map",
                "event_roles",
                "excluded_label_carriers",
                "label_carrier",
                "internal_event_selection",
                "run_event_mappings",
                "required_label_carriers",
                "label_carrier_choices",
            )
        ):
            edited_targets.add("Match Labels")
        return edited_targets

    def refresh_summary(self, render: _ReviewRender | None = None) -> None:
        self.review_grid.render_rows(self.status_rows(render))
        self.resized.emit()

    def _review_eeg_data_text(self) -> str:
        names = list(self.source.recordings.values())
        return eeg_data_summary(
            selected_names=names,
            file_count=self.source.file_count or len(names),
            preview_text=names[0] if len(names) == 1 else "",
        )

    def _populate_review_action_cards(self, render: _ReviewRender) -> None:
        """The validated decision determines one heading for all primary actions."""
        review = self._validation_review
        blocked = not review.is_valid or review.decision == "blocked"
        if (
            not blocked and review.decision != "needs_confirmation"
        ) or render.submission.recheck_kind is not None:
            self.review_actions_panel.hide()
            return
        rows: list[ReviewRow] = []
        if review.is_valid:
            severity: ValidationActionSeverity = (
                "blocked" if blocked else "needs_confirmation"
            )
            actions = [
                item.to_review_row() for item in review.items_with_severity(severity)
            ]
            rows = merge_review_rows(
                self._unresolved_review_rows(render, compact_review_rows(actions))
            )
        if not rows and (not review.is_valid or self.decision == "blocked"):
            rows = [
                (
                    "Review and Import",
                    "Import requirements are incomplete",
                    "Blocking items must be resolved before the data can be imported.",
                    "Resolve the action items below, then import.",
                )
            ]
        self.review_actions_panel.setVisible(bool(rows))
        if rows:
            title = "Cannot import yet" if blocked else "Needs your decision"
            action_card, layout = card(title)
            for row in rows:
                layout.addWidget(_action_item_card(self.navigate.emit, *row))
            self.review_actions_layout.addWidget(action_card)

    def _build_recipe_replacements(self, layout: QVBoxLayout) -> None:
        """Keep selectors mounted below Recipe while the six status rows refresh."""
        groups = (
            (
                "EEG",
                self._recipe_remaps.get("eeg_file", []),
                self._eeg_file_remap_widgets,
            ),
            (
                "label",
                self._recipe_remaps.get("label_carrier", []),
                self._label_carrier_remap_widgets,
            ),
        )
        for kind, options, widgets in groups:
            saved_labels = presenter.recipe_file_labels(options, "saved", "saved_name")
            for remap in options:
                saved = str(remap.get("saved") or "").strip()
                if not saved:
                    continue
                description = f"Replace {kind} file {saved_labels[saved]}"
                line = QHBoxLayout()
                layout.addLayout(line)
                label = ElidingLabel(description, layout.parentWidget())
                label.setSizePolicy(
                    QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
                )
                label.setToolTip(saved)
                selector = QComboBox(layout.parentWidget())
                prepare_table_combo(selector)
                selector.setAccessibleName(description)
                label.setBuddy(selector)
                selector.addItem("Choose replacement", "")
                candidates = presenter.recipe_file_labels(
                    remap.get("candidates") or [], "path", "name"
                )
                for path, name in candidates.items():
                    selector.addItem(name, path)
                    selector.setItemData(
                        selector.count() - 1, path, Qt.ItemDataRole.ToolTipRole
                    )
                selector.currentIndexChanged.connect(
                    lambda _index, combo=selector: combo.setToolTip(
                        str(combo.currentData() or combo.currentText())
                    )
                )
                selector.setToolTip(selector.currentText())
                if selector.count() == 2:
                    selector.setCurrentIndex(1)
                widgets[saved] = selector
                selector.currentIndexChanged.connect(lambda: self.remapped.emit())
                line.addWidget(label, 1)
                line.addWidget(selector, 1)

    def refresh(self, render: _ReviewRender, *, final_step: bool) -> None:
        recheck_kind = render.submission.recheck_kind if final_step else None
        if recheck_kind == "remap":
            self.confirmation_label.setText(
                "Replacement files selected. Apply remap to recheck this recipe."
            )
        elif recheck_kind in {"event_values", "interpretation_choices"}:
            self.confirmation_label.clear()
        else:
            self.confirmation_label.setText(self._confirmation_text())
        self.confirmation_label.setVisible(
            final_step and bool(self.confirmation_label.text())
        )
        clear_layout(self.review_actions_layout)
        self._populate_review_action_cards(render)
        self.refresh_summary(render)

    def _current_review_row(
        self, row: ReviewRow, pairing: LabelPairingResult | None
    ) -> ReviewRow:
        """Replace stale backend pairing counts with the user's current mapping."""
        target_step, issue, impact, next_action = row
        if target_step != "Match Labels":
            return row
        pairing_marker = "label carrier pairing is incomplete"
        if pairing_marker not in " ".join((issue, impact)).casefold():
            return row
        current_reason = (pairing or self.match.pairing_result()).blocking_reason()
        if not current_reason:
            return row
        if pairing_marker in issue.casefold():
            issue = current_reason
        elif pairing_marker in impact.casefold():
            impact = current_reason
        return target_step, issue, impact, next_action

    def _unresolved_review_rows(
        self, render: _ReviewRender, rows: list[ReviewRow]
    ) -> list[ReviewRow]:
        return [
            self._current_review_row(row, render.pairing)
            for row in rows
            if row[0] not in render.resolved_targets
        ]

    def _confirmation_text(self) -> str:
        if not self.remap_required:
            return ""
        if len(self._recipe_remaps) == 2:
            return (
                "Choose replacement EEG files and label/event carriers, then "
                "apply the remap to recheck this saved recipe."
            )
        target = (
            "EEG file" if "eeg_file" in self._recipe_remaps else "label/event carrier"
        )
        return (
            f"Choose a replacement {target}, then apply the remap "
            "to recheck this saved recipe."
        )

    def all_actions_edited(self) -> bool:
        """Called only after Match Labels has passed the placement check."""
        review = self._validation_review
        targets = {item.target_step for item in review.actionable_items}
        return bool(
            review.is_valid
            and targets
            and not self._recordings_need_review()
            and targets <= self._edited_action_targets(self.edited_choices())
        )

    def _remember_save_recipe_preference(self, checked: bool) -> None:
        self._save_recipe_preference = bool(checked)
        self.save_recipe_check.setText(presenter.recipe_action(checked))
        self.refresh_summary()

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

    def sync_save(self, can_submit: bool) -> None:
        checked = can_submit and self._save_recipe_preference
        with QSignalBlocker(self.save_recipe_check):
            self.save_recipe_check.setChecked(checked)
        self.save_recipe_check.setText(presenter.recipe_action(checked))


def _action_item_card(
    navigate: Callable[[str], None],
    target_step: str,
    issue: str,
    impact: str,
    next_action: str,
) -> QFrame:
    row = QFrame()
    row.setObjectName("DataImportActionCard")
    row.setSizePolicy(
        QSizePolicy.Policy.Preferred,
        QSizePolicy.Policy.Maximum,
    )
    layout = QVBoxLayout(row)
    layout.setContentsMargins(10, 8, 10, 8)
    layout.setSpacing(5)
    title, details = presenter.action_text(target_step, issue, impact, next_action)
    issue_label = QLabel(title)
    issue_label.setObjectName("DataImportActionIssue")
    issue_label.setWordWrap(True)
    layout.addWidget(issue_label)

    for detail in details:
        detail_label = QLabel(detail)
        detail_label.setObjectName("DataImportActionMeta")
        detail_label.setWordWrap(True)
        layout.addWidget(detail_label)
    if target_step != "Review and Import" and target_step in dict(WIZARD_STEPS):
        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 2, 0, 0)
        action_row.addStretch()
        button = QPushButton(presenter.action_button_text(target_step))
        button.setObjectName("DataImportInlineAction")
        button.clicked.connect(lambda _checked=False, step=target_step: navigate(step))
        action_row.addWidget(button)
        layout.addLayout(action_row)
    return row
