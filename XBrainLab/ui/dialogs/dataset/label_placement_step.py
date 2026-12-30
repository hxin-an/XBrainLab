"""Loaded-label placement step helpers for the Data Import wizard."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import QSignalBlocker
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QRadioButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.dialogs.dataset.internal_event_step import event_code_list_text
from XBrainLab.ui.dialogs.dataset.placement_panels import (
    METHODS,
    PlacementPanels,
    method_selector,
    placement_page,
    rule_control,
    set_combo_current_data,
    sync_options,
    target_page,
)
from XBrainLab.ui.dialogs.dataset.placement_review import PlacementReview
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    combo_current_data,
    label_choice_display,
    rule_combo,
    wizard_label,
)

from .pairing_view import PairingView
from .placement_options import PlacementOptions
from .placement_panels import FIELD_PAGES, field_controls
from .source_summary import SourceSummary


class LabelPlacementStep:
    """Edit placement rules and project them onto each reviewed label file."""

    def __init__(
        self,
        parent: QWidget,
        source: SourceSummary,
        pairing: PairingView,
        options: PlacementOptions,
        advanced: Callable[[QWidget], None],
        changed: Callable[[], None],
    ) -> None:
        self._parent = parent
        self.source = source
        self.pairing = pairing
        self.options = options
        self._advanced = advanced
        self._changed = changed
        # An empty selection explicitly clears all targets. None follows defaults.
        self._target_event_code_selection: list[str] | None = None
        self._time_model_rule_touched = False
        self._label_rule_controls_changed = False

    def refresh_carriers(self, options: PlacementOptions) -> None:
        self.options = options
        self.panels.refresh_carriers(self._evidence())

    placement_method_buttons: dict[str, QRadioButton]
    target_event_buttons: dict[str, QCheckBox]

    def build_values(self, layout: QVBoxLayout) -> None:
        self.rule_label_field_combo = rule_combo(
            self._parent,
            self.options.label_field_rule_choices(),
            self.options.common_carrier_value("selected_label_field"),
            "",
        )
        self.rule_use_as_combo = rule_combo(
            self._parent,
            self.options.label_use_choices(),
            self.options.common_carrier_value("role") or "external labels",
            "Choose how these labels will be used downstream.",
        )

        values_grid = QGridLayout()
        values_grid.setContentsMargins(0, 0, 0, 0)
        values_grid.setHorizontalSpacing(10)
        values_grid.setVerticalSpacing(8)
        label_field_control = rule_control(
            "Read labels from",
            self.rule_label_field_combo,
        )
        has_value_decisions = any(
            isinstance(draft.reviewed.get("value_decisions"), dict)
            and bool(draft.reviewed.get("value_decisions"))
            for draft in self.options.plans.values()
        )
        values_grid.addWidget(
            label_field_control,
            0,
            0,
            1,
            2 if has_value_decisions else 1,
        )
        if not has_value_decisions:
            carrier_use_control = rule_control(
                "Use as",
                self.rule_use_as_combo,
            )
            values_grid.addWidget(carrier_use_control, 0, 1)
        else:
            self.rule_use_as_combo.hide()
        self.label_values_status_label = wizard_label("RuleStatus", wrap=True)
        values_grid.addWidget(self.label_values_status_label, 1, 0, 1, 2)
        layout.addLayout(values_grid)
        self._refresh_label_values_status()

        for selector in (
            self.rule_label_field_combo,
            self.rule_use_as_combo,
        ):
            selector.currentIndexChanged.connect(self._apply_label_rule_to_preview)
            selector.setEnabled(bool(self.options.plans))

    def build_controls(self, layout: QVBoxLayout) -> None:
        self._placement_method = self.options.default_placement_method()
        self._alignment_selectors: dict[str, QComboBox] = {}
        self._eeg_event_anchor = self.options.default_alignment_value("eeg_event")
        self._label_granularity = (
            self.options.common_carrier_value("granularity") or "trial"
        )
        self.rule_time_model_combo = rule_combo(
            self._parent,
            self.options.time_model_choices(),
            self.options.default_time_model_value(self._placement_method),
            "Choose how to interpret actual time or sample numbers.",
        )
        self.placement_card = QWidget()
        self.placement_card.setObjectName("DataImportPlacementControls")
        placement_layout = QVBoxLayout(self.placement_card)
        placement_layout.setContentsMargins(0, 0, 0, 0)
        placement_layout.setSpacing(10)

        selector, self.placement_method_buttons = method_selector(
            self._placement_method, self._select_placement_method
        )
        placement_layout.addWidget(selector)
        self.placement_detail_stack = QStackedWidget()
        self.placement_detail_stack.setObjectName("DataImportPlacementDetailStack")
        self.placement_detail_stack.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.panels = PlacementPanels()
        self._build_placement_detail_pages()
        placement_layout.addWidget(self.placement_detail_stack)

        self.placement_status_label = wizard_label(
            "RuleStatus", self._placement_status_text(self._evidence()), wrap=True
        )
        placement_layout.addWidget(self.placement_status_label)
        self.placement_status_label.setVisible(bool(self.placement_status_label.text()))
        layout.addWidget(self.placement_card)

        self.rule_time_model_combo.currentIndexChanged.connect(
            self._handle_time_model_change
        )

        self.rule_time_model_combo.setEnabled(bool(self.options.plans))
        self._sync_placement_detail_stack()

    def fallback_reason(self) -> str:
        if not self.options.plans:
            return ""
        # Mixed per-run fields deliberately start on an empty prompt. A
        # selectable field is sufficient to resolve them in this step.
        fields = self.rule_label_field_combo
        if not any(fields.itemData(index) for index in range(fields.count())):
            return (
                "The file was loaded, but XBrainLab cannot tell which column or "
                "variable contains the labels."
            )
        if not self._placement_alignment():
            return (
                "The file was loaded, but XBrainLab cannot tell where each label "
                "belongs in the EEG."
            )
        # A blocked placement review is an editable matching decision, not an
        # unreadable file format. Keep the placement controls visible so the
        # user can select target events, timing, intervals, or event codes.
        return ""

    def _build_placement_detail_pages(self) -> None:
        for method, (title, _) in METHODS.items():
            if method == "eeg_event":
                page, self.target_event_buttons, self.target_event_status_label = (
                    target_page(
                        self.options.targets,
                        set(self._event_order_target_codes()),
                        self._target_event_status_text(),
                        self._advanced,
                        self._handle_target_event_selection_change,
                    )
                )
            else:
                page = self._field_page(method, title)
            self.placement_detail_stack.addWidget(page)

    def _field_page(self, method: str, title: str) -> QFrame:
        """Build one alignment selector and any companion field for this method."""
        detail, caption, tooltip = FIELD_PAGES[method]
        page, layout = placement_page(title, detail)
        choices = self.options.alignment_rule_choices(method)
        selector = rule_combo(
            self._parent,
            choices,
            self.options.default_alignment_value(method, choices),
            tooltip,
        )
        self._alignment_selectors[method] = selector
        fields = [(caption, selector)]
        if method == "time_field":
            self.time_field_combo = selector
            selector.setObjectName("DataImportTimeFieldSelector")
            fields.append(("Time numbers mean", self.rule_time_model_combo))
        elif method == "interval":
            self.interval_duration_combo = rule_combo(
                self._parent,
                self.options.duration_field_choices(),
                self.options.common_carrier_value("selected_duration_field"),
                "Choose a duration or end-time field.",
            )
            self.interval_duration_combo.currentIndexChanged.connect(
                self._apply_label_rule_to_preview
            )
            fields.append(("Duration / end field", self.interval_duration_combo))
        else:
            self.event_code_combo = selector
        selector.currentIndexChanged.connect(
            self._handle_time_field_selector_change
            if method == "time_field"
            else self._apply_label_rule_to_preview
        )

        layout.addLayout(field_controls(fields))
        if method == "time_field":
            self.sample_index_base_combo = self._sample_combo(
                "sample_index_base",
                [("Zero-based", "zero_based"), ("One-based", "one_based")],
                "Choose whether sample numbering starts at 0 or 1.",
            )
            self.sample_index_origin_combo = self._sample_combo(
                "sample_index_origin",
                [
                    ("Relative to EEG start", "recording_relative"),
                    ("Absolute", "absolute"),
                ],
                "Absolute indexes include the recording's first sample offset.",
            )
            self._sample_controls = QWidget()
            self._sample_controls.setLayout(
                field_controls(
                    [
                        ("Sample index base", self.sample_index_base_combo),
                        ("Sample origin", self.sample_index_origin_combo),
                    ]
                )
            )
            layout.addWidget(self._sample_controls)
        self.panels.add_to(layout, method, self._evidence())
        layout.addStretch(1)
        return page

    def _sample_combo(
        self, field: str, choices: list[tuple[str, str]], tooltip: str
    ) -> QComboBox:
        # A missing choice on even one recording requires explicit review.
        values = {
            str(draft.reviewed.get(field) or "").strip()
            for draft in self.options.plans.values()
        }
        combo = rule_combo(self._parent, [("Choose…", ""), *choices], "", tooltip)
        if len(values) == 1:
            combo.setCurrentIndex(max(0, combo.findData(values.pop())))
        combo.currentIndexChanged.connect(self._refresh_rule_preview)
        return combo

    def _refresh_label_values_status(self) -> None:
        field = str(self.rule_label_field_combo.currentData() or "").strip()
        message = ""
        recommendation = ""
        if not self.options.plans:
            message = "No loaded label files are available."
        elif not field:
            message = "Choose the field that contains the label values."
        elif self.source.is_bids:
            recommendation = self.options.bids_label_field_recommendation_text(
                self.options.common_label_field_recommendation(field)
            )
            if self.options.bids_class_names_need_review():
                message = (
                    "Choose which values are training classes and check their names."
                )
        self.rule_label_field_combo.setToolTip(
            recommendation or "Choose the field containing the label values."
        )
        self.label_values_status_label.setText(message)
        self.label_values_status_label.setVisible(bool(message))

    def _target_event_status_text(self) -> str:
        if not self.options.plans:
            return "No loaded label files are available."
        placement_method = self._placement_method
        if placement_method != "eeg_event":
            return ""
        targets = self._event_order_target_codes()
        if targets:
            count = self.options.targets.selected_count(targets)
            count_text = f"{count} events" if count is not None else "unknown count"
            target_text = ", ".join(targets)
            return f"Target EEG events: {target_text} · {count_text}."
        return (
            "Target EEG events: choose the event set that this label sequence "
            "should follow in order."
        )

    def _placement_status_text(self, evidence: PlacementReview) -> str:
        if not self.options.plans:
            return "No loaded label files are available."
        placement_method = self._placement_method
        if placement_method == "eeg_event":
            paired = (
                f"{self.pairing.matched_count()}/{len(self.source.recordings)} paired"
            )
            return "Check: " + self.options.event_order_check_text(
                paired,
                self._event_order_target_codes(),
                self._placement_alignment_text().strip(),
                self.rule_label_field_combo.currentText(),
            )
        if placement_method == "time_field":
            return ""
        review_text = evidence.backend_placement_review_text(placement_method)
        if review_text:
            return review_text
        method = self.method_text()
        target = self._placement_alignment_text()
        duration = str(self.interval_duration_combo.currentData() or "").strip()
        label_rows = self.options.label_rows
        label_rows_text = (
            f" · {label_rows} label rows" if label_rows is not None else ""
        )
        if placement_method == "interval":
            duration_text = (
                f"duration/end field {self.interval_duration_combo.currentText()}"
                if duration
                else "duration/end field needs review"
            )
            return (
                f"Check: {method} · start {target} · {duration_text}{label_rows_text}."
            )
        if placement_method == "event_code":
            return f"Check: {method} · code field {target}{label_rows_text}."
        return f"Check: {method} · time field {target}{label_rows_text}."

    def _evidence(self) -> PlacementReview:
        duration = getattr(self, "interval_duration_combo", None)
        return PlacementReview(
            self.options.plans,
            self._placement_alignment(),
            combo_current_data(self.rule_label_field_combo),
            combo_current_data(self.rule_time_model_combo),
            self.options.targets.rows,
            combo_current_data(duration) if duration is not None else "",
        )

    def refresh_status(self) -> None:
        self._refresh_label_values_status()
        self.target_event_status_label.setText(self._target_event_status_text())
        evidence = self._evidence()
        self.panels.refresh_time(evidence)
        status_text = self._placement_status_text(evidence)
        self.placement_status_label.setText(status_text)
        self.placement_status_label.setVisible(bool(status_text))
        self._sync_placement_detail_stack()

    def _select_placement_method(self, method: str) -> None:
        self._placement_method = method
        if not self._time_model_rule_touched:
            self._sync_time_model_from_current_alignment()
        sync_options(self.placement_method_buttons, {method})
        self._apply_label_rule_to_preview()

    def carrier_choices(
        self, value_decisions: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        choices: dict[str, dict[str, Any]] = {}
        placement = self._placement_method
        anchor = self._placement_alignment()
        rule = {
            "placement_method": placement,
            "duration_field": combo_current_data(self.interval_duration_combo),
        }
        if placement == "time_field":
            rule["time_model"] = combo_current_data(self.rule_time_model_combo)
            if rule["time_model"] == "sample_index":
                rule["sample_index_base"] = combo_current_data(
                    self.sample_index_base_combo
                )
                rule["sample_index_origin"] = combo_current_data(
                    self.sample_index_origin_combo
                )
        if self._label_rule_controls_changed:
            rule.update(
                label_field=combo_current_data(self.rule_label_field_combo),
                granularity=self._label_granularity,
                role=combo_current_data(self.rule_use_as_combo),
            )
            if (
                placement != "eeg_event"
                or self._target_event_code_selection is not None
            ):
                rule["anchor"] = anchor
        defaults = (
            self._event_order_target_codes()
            if placement == "eeg_event" and self.options.targets.choices
            else []
        )
        for key, draft in self.options.plans.items():
            changes = draft.edited_choices(
                rule,
                displayed_anchor=anchor,
                selection=self._target_event_code_selection,
                defaults=defaults,
                decisions=value_decisions.get(key),
            )
            if changes:
                choices[key] = changes
        return choices

    def incomplete(self) -> bool:
        use_as = combo_current_data(self.rule_use_as_combo)
        granularity = self._label_granularity
        placement_method = self._placement_method
        if not (use_as and granularity and placement_method):
            return True
        if placement_method == "eeg_event":
            return not bool(self._event_order_target_codes())
        anchor = self._placement_alignment()
        if not anchor:
            return True
        if placement_method == "interval":
            return not bool(combo_current_data(self.interval_duration_combo))
        if placement_method == "time_field":
            model = combo_current_data(self.rule_time_model_combo)
            if model == "sample_index":
                return not (
                    combo_current_data(self.sample_index_base_combo)
                    and combo_current_data(self.sample_index_origin_combo)
                )
            return not model
        return placement_method not in {"event_code"}

    def summary(self, field: str, method_text: str) -> str:
        method = self._placement_method
        if method == "eeg_event":
            targets = event_code_list_text(self._event_order_target_codes())
            if targets:
                return f"{field} · {method_text} · target EEG events {targets}"
            return f"{field} · {method_text} · target EEG events need review"
        if method == "time_field":
            time_field = self._placement_alignment_text().strip()
            time_model = self.rule_time_model_combo.currentText().strip()
            return f"{field} · {method_text} · {time_field} · {time_model}"
        if method == "interval":
            start = self._placement_alignment_text().strip()
            duration = self.interval_duration_combo.currentText().strip()
            return f"{field} · {method_text} · start {start} · duration/end {duration}"
        if method == "event_code":
            code_field = self._placement_alignment_text().strip()
            return f"{field} · {method_text} · event code field {code_field}"
        # An unrecognized saved method still needs its original review wording.
        total = len(self.source.recordings)
        matched = self.pairing.matched_count()
        missing = max(total - matched, 0)
        suffix = f"{missing} need review" if missing else "all covered"
        return " · ".join(
            (
                f"{matched}/{total} paired",
                self.rule_label_field_combo.currentText(),
                f"{self.method_text()} · time field {self._placement_alignment_text()}",
                self.rule_use_as_combo.currentText(),
                suffix,
            )
        )

    def method_text(self) -> str:
        button = self.placement_method_buttons.get(self._placement_method)
        return button.text() if button else label_choice_display(self._placement_method)

    def _placement_alignment(self) -> str:
        method = self._placement_method
        if method == "eeg_event":
            return self._eeg_event_anchor
        selector = self._alignment_selectors.get(method)
        if selector is None:
            # Detail panels format their initial checks while the pages are being built.
            return self.options.default_alignment_value(method)
        return combo_current_data(selector)

    def _placement_alignment_text(self) -> str:
        selector = self._alignment_selectors.get(self._placement_method)
        if selector is not None:
            return selector.currentText()
        anchor = self._placement_alignment()
        return next(
            (
                text
                for text, value in self.options.alignment_rule_choices(
                    self._placement_method
                )
                if value == anchor
            ),
            label_choice_display(anchor),
        )

    def _sync_placement_detail_stack(self) -> None:
        method = self._placement_method
        self._sample_controls.setVisible(
            combo_current_data(self.rule_time_model_combo) == "sample_index"
        )
        if method in METHODS:
            index = tuple(METHODS).index(method)
            self.placement_detail_stack.setCurrentIndex(index)
            page = self.placement_detail_stack.widget(index)
            if page is not None:
                self.placement_detail_stack.setFixedHeight(page.sizeHint().height())
        sync_options(self.target_event_buttons, set(self._event_order_target_codes()))

    def _handle_target_event_selection_change(self) -> None:
        self._target_event_code_selection = [
            value
            for value, checkbox in self.target_event_buttons.items()
            if checkbox.isChecked()
        ]
        if self._target_event_code_selection:
            self._eeg_event_anchor = self._target_event_code_selection[0]
        self._apply_label_rule_to_preview()

    def _handle_time_field_selector_change(self) -> None:
        if not self._time_model_rule_touched:
            self._sync_time_model_from_current_alignment()
        self._apply_label_rule_to_preview()

    def _handle_time_model_change(self) -> None:
        self._time_model_rule_touched = True
        self._refresh_rule_preview()

    def _sync_time_model_from_current_alignment(self) -> None:
        value = self.options.inferred_time_model_for_anchor(self._placement_alignment())
        with QSignalBlocker(self.rule_time_model_combo):
            set_combo_current_data(self.rule_time_model_combo, value)

    def field_changed(self) -> bool:
        if not self._label_rule_controls_changed or not self.options.plans:
            return False
        selected = combo_current_data(self.rule_label_field_combo)
        if not selected:
            return False
        return any(
            selected != str(draft.original.get("selected_label_field") or "").strip()
            for draft in self.options.plans.values()
        )

    def _apply_label_rule_to_preview(self) -> None:
        self._label_rule_controls_changed = True
        self._refresh_rule_preview()

    def _refresh_rule_preview(self) -> None:
        # Unit and coordinate edits leave per-file fields, anchors and roles intact.
        self.refresh_status()
        self._changed()

    def _event_order_target_codes(self) -> list[str]:
        if self._target_event_code_selection is not None:
            return list(self._target_event_code_selection)
        if self.options.target_codes:
            return list(self.options.target_codes)
        current = self._placement_alignment()
        return [current] if current and current != "trial order" else []
