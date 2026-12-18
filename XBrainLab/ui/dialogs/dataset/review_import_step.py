"""Review and Import step helpers for the Data Import wizard."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from XBrainLab.backend.load_data.pairing import (
    LabelPairingResult,
    resolve_label_file_pairing,
)
from XBrainLab.ui.components.presentation import ElidingLabel
from XBrainLab.ui.dialogs.dataset.review_import_presenter import (
    SubmissionFacts,
    SubmissionProjection,
    eeg_data_summary,
    internal_label_placement_summary,
    label_source_summary,
    project_submission,
)
from XBrainLab.ui.dialogs.dataset.review_presenter import (
    ReviewRow,
    compact_review_rows,
    merge_review_rows,
    recipe_change_notes,
)
from XBrainLab.ui.dialogs.dataset.wizard_state import WizardStepHost
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    card,
    clear_layout,
    combo_current_data,
    prepare_table_combo,
    remap_choices,
)

from . import review_presenter as presenter


@dataclass(frozen=True)
class _ReviewRender:
    """Inputs shared by the review controls during one synchronous update."""

    submission: SubmissionProjection
    placement_needs_review: bool
    pairing: LabelPairingResult | None
    resolved_targets: set[str]


class ReviewImportStepMixin(WizardStepHost):
    """Render helpers for final review, action items, and recipe trace."""

    def _review_import_status_rows(
        self, render: _ReviewRender | None = None
    ) -> list[dict[str, str]]:
        render = render or self._review_render()
        metadata_status, metadata_row_summary, metadata_action = (
            self.file_tree.review_status(
                bids=self.source.is_bids,
            )
        )
        label_source_status = "Ready"
        if (
            not self._label_sources.skip_labels
            and self._label_source_mode() == "loaded_label_files"
            and not self._carrier_plans
        ):
            label_source_status = "Missing"
        label_placement_status = (
            "Skipped" if self._label_sources.skip_labels else "Ready"
        )
        label_placement_summary = self._review_label_placement_text(render.pairing)
        if (
            not self._label_sources.skip_labels
            and self._should_show_label_table_fallback()
        ):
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
                "summary": self._review_label_source_text(),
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
            presenter.resource_status(self.preview.get("resource_preflight")),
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
        use_files = (
            not self._label_sources.skip_labels
            and self._label_source_mode() == "loaded_label_files"
        )
        formats = presenter.scoped_format_notes(
            self.preview.get("format_capabilities")
            or self.scan_result.get("format_capabilities")
            or (),
            scanned=self.scan_result.get("eeg_files") or (),
            recordings=self.source.recordings,
            label_files=self._carrier_plans if use_files else None,
            skip_labels=self._label_sources.skip_labels,
            excluded=self._label_sources.is_excluded,
        )
        for group in (self._validation_review_notes(render), formats):
            for item, title, detail in group:
                notes[item].append((title, detail))
        notes["Recipe"].extend(
            recipe_change_notes(self.preview.get("recipe_reload_summary"))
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
        for issue in self._bids_carrier_notes():
            if issue not in known_issues:
                notes.append(("Match Labels", issue, "", ""))
                known_issues.add(issue)

        yield from presenter.decision_notes(
            notes, skip_labels=self._label_sources.skip_labels
        )

    def _bids_carrier_notes(self) -> Iterator[str]:
        if not (
            self.source.is_bids
            and self._label_source_mode() == "loaded_label_files"
            and not self._label_sources.skip_labels
        ):
            return
        for path, draft in self._carrier_plans.items():
            carrier = draft.original
            if carrier.get("format") != "BIDS events":
                continue
            name = str(carrier.get("name") or Path(path).name)
            sidecar = carrier.get("events_json_sidecar_present")
            warnings = [
                str(value)
                for value in carrier.get("warnings", []) or []
                if value
                and not (
                    sidecar is True and "events.json sidecar is missing" in str(value)
                )
            ]
            if sidecar is False and not any(
                "events.json" in value for value in warnings
            ):
                warnings.append("events.json sidecar is missing.")
            for warning in warnings:
                yield warning if name in warning else f"{name}: {warning}"

    def _has_loaded_import_recipe(self) -> bool:
        summary = self.preview.get("recipe_reload_summary")
        return isinstance(summary, dict) and bool(summary)

    def _label_placement_needs_review(
        self,
        pairing: LabelPairingResult | None = None,
        selection: dict[str, Any] | None = None,
    ) -> bool:
        if self._label_sources.skip_labels:
            return False
        mode = self._label_source_mode()
        if mode == "internal_events":
            if not self._internal_event_preview_payload():
                return not bool(self.events.names or self.events.roles)
            current = (
                selection
                if selection is not None
                else self._current_internal_event_selection()
            )
            # The selection builder has already removed overlaps.
            selected = current["label_event_codes"]
            return not (selected or current["not_label_event_codes"]) or not all(
                str(current["class_map"].get(code) or "").strip() for code in selected
            )
        if mode == "loaded_label_files":
            if (
                not self._carrier_plans
                or self._should_show_label_table_fallback()
                or self._incomplete_label_pairing(pairing) is not None
            ):
                return True
            if not combo_current_data(self.rule_label_field_combo):
                return True
            editor = self.event_value_editor
            if editor is not None and editor.has_rows():
                if not editor.is_complete():
                    return True
                if self.source.is_bids:
                    return False
        return self._placement_rule_incomplete()

    def _incomplete_label_pairing(
        self, pairing: LabelPairingResult | None
    ) -> LabelPairingResult | None:
        result = pairing or self._loaded_label_pairing_result()
        return result if self.source.recordings and not result.complete else None

    def _loaded_label_pairing_result(self) -> LabelPairingResult:
        # Automatic matches have already populated the selectors. Resolving
        # an empty selection again would silently undo a user's explicit edit.
        if not self.source.is_bids and self.pairing.selectors:
            return self.pairing.selection()
        plans = [
            {**draft.reviewed, "path": key}
            for key, draft in self._carrier_plans.items()
        ]
        return resolve_label_file_pairing(plans, list(self.source.recordings))

    def _recordings_need_review(self) -> bool:
        return self.file_tree.has_missing_subject() or self.source.file_count <= 0

    def _review_render(self, choices: dict[str, Any] | None = None) -> _ReviewRender:
        review = self._validation_review
        pairing = None
        if (
            self._carrier_plans
            and not self._label_sources.skip_labels
            and self._label_source_mode() == "loaded_label_files"
        ):
            pairing = self._loaded_label_pairing_result()
        edited: set[str] = set()
        blocked = review.is_valid and review.decision == "blocked"
        if blocked:
            if choices is None:
                choices = self._edited_choices()
            edited = self._edited_action_targets(choices)
        selection = choices.get("internal_event_selection") if choices else None
        needs_review = self._label_placement_needs_review(pairing, selection)
        complete, resolved = self._remap_progress()
        blockers = review.blocking_action_targets if blocked else frozenset()
        facts = SubmissionFacts(
            validation=review,
            resource_blocked=presenter.resource_risk(
                self.preview.get("resource_preflight")
            )
            == "blocking",
            has_unresolved_required_decisions=needs_review
            or self._recordings_need_review(),
            has_complete_remap_choices=complete,
            event_values_ready_for_recheck=blocked
            and self._event_value_decisions_ready_for_recheck(),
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
            and self._label_sources.skip_labels
            and not self._initial_choices.get("skip_labels")
        ):
            edited_targets.update({"Load Labels", "Match Labels"})
        if (
            self.source.is_bids
            and choices.get("label_carrier") == "embedded_events"
            and choices.get("internal_event_selection", {}).get("label_event_codes")
            and choices["internal_event_selection"]
            != self._initial_choices.get("internal_event_selection")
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

    def _refresh_review_import_summary(
        self, render: _ReviewRender | None = None
    ) -> None:
        if hasattr(self, "review_grid"):
            self.review_grid.render_rows(self._review_import_status_rows(render))
            self._settle_review_step_layout()

    def _review_eeg_data_text(self) -> str:
        names = list(self.source.recordings.values())
        return eeg_data_summary(
            selected_names=names,
            file_count=self.source.file_count or len(names),
            preview_text=names[0] if len(names) == 1 else "",
        )

    def _review_label_source_text(self) -> str:
        if self._label_sources.skip_labels:
            return "Labels explicitly skipped"
        return label_source_summary(
            source_mode=self._label_source_mode(),
            internal_candidate_count=len(self.events.names) or len(self.events.roles),
            active_carrier_count=len(self._carrier_plans),
            has_bids_events=self._has_bids_events(),
            has_extra_sources=bool(self._label_sources.extra_sources),
        )

    def _review_label_placement_text(
        self, pairing: LabelPairingResult | None = None
    ) -> str:
        if self._label_sources.skip_labels:
            return (
                "Supervised epoching and training are unavailable "
                "without reviewed labels"
            )
        if self._label_source_mode() == "internal_events":
            return internal_label_placement_summary(
                selected_class_count=len(self.events.names),
                event_role_count=len(self.events.roles),
            )
        if not self._carrier_plans:
            return "No external labels selected"
        if self._should_show_label_table_fallback():
            return "Label format needs conversion before matching labels to EEG"
        if pairing := self._incomplete_label_pairing(pairing):
            total = len(self.source.recordings)
            return (
                f"{pairing.matched_count}/{total} EEG files paired · "
                f"{len(pairing.unmatched_eeg_files)} need label"
            )
        editor = self.event_value_editor
        field = self.rule_label_field_combo.currentText().strip() or "Label field"
        method_text = self._placement_method_text().strip()
        if editor is not None and editor.has_rows() and self.source.is_bids:
            method = method_text or "Placement needs review"
            unresolved = editor.unresolved_values()
            if unresolved:
                return f"{len(unresolved)} event values need review"
            return f"{field} · {method} · {editor.row_count()} event values reviewed"
        return self._placement_rule_summary(field, method_text)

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
            severity = "blocked" if blocked else "needs_confirmation"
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
                layout.addWidget(self._action_item_card(*row))
            self.review_actions_layout.addWidget(action_card)

    def _action_item_card(
        self,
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
        if (
            target_step != "Review and Import"
            and target_step in self._review_target_indices
        ):
            action_row = QHBoxLayout()
            action_row.setContentsMargins(0, 2, 0, 0)
            action_row.addStretch()
            button = QPushButton(presenter.action_button_text(target_step))
            button.setObjectName("DataImportInlineAction")
            button.clicked.connect(
                lambda _checked=False, step=target_step: self._go_to_review_target(step)
            )
            action_row.addWidget(button)
            layout.addLayout(action_row)
        return row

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
        if target_step == "Match Labels" and hasattr(self, "placement_card"):
            self.placement_card.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        if target_step == "Load Labels":
            self.labels.add_label_file_btn.setFocus(Qt.FocusReason.OtherFocusReason)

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
                selector.currentIndexChanged.connect(self._sync_edited_review)
                line.addWidget(label, 1)
                line.addWidget(selector, 1)

    def _refresh_review(self, render: _ReviewRender) -> None:
        final_step = self.step_stack.currentIndex() == self.step_stack.count() - 1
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
        self._refresh_review_import_summary(render)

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
        current_reason = (
            pairing or self._loaded_label_pairing_result()
        ).blocking_reason()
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
        if self.decision != "blocked" or not self._recipe_remaps:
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
