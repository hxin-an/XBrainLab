"""Present the method-specific field checks and time preview in Match Labels."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import QSignalBlocker, Qt
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.dialogs.dataset.converted_label_table_dialog import (
    ConvertedLabelTableDialog,
)
from XBrainLab.ui.dialogs.dataset.internal_event_step import event_count_text
from XBrainLab.ui.dialogs.dataset.placement_review import PlacementReview
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    empty_state,
    event_rules_table,
    label_choice_display,
    pairing_header_label,
    wizard_column,
    wizard_label,
    wizard_row,
)

from .placement_options import TargetEvents


class PlacementPanels:
    """Only time rows change when editing fields in a reviewed carrier set."""

    def add_to(
        self, layout: QVBoxLayout, method: str, evidence: PlacementReview
    ) -> None:
        if method == "time_field":
            layout.addWidget(self._time_field_preview_table(evidence))
        layout.addWidget(self._field_review_panel(method, evidence))

    def refresh_carriers(self, evidence: PlacementReview) -> None:
        # Interval and code summaries depend only on backend carrier evidence.
        self.interval_check_label.setText(
            evidence.interval_check_text(evidence.placement_review("interval"))
        )
        self.event_code_check_label.setText(
            evidence.event_code_check_text(evidence.placement_review("event_code"))
        )

    def _time_field_preview_table(self, evidence: PlacementReview) -> QFrame:
        table, layout = wizard_column(
            "TimePreviewTable", spacing=6, margins=(12, 10, 12, 12), fixed=True
        )

        title = wizard_label("SourceTitle", "Preview rows")
        layout.addWidget(title)

        header, header_layout = wizard_row("TimePreviewHeader", spacing=8)
        time_header = wizard_label("PairingHeaderLabel", "Time in EEG")
        time_header.setFixedWidth(150)
        label_header = wizard_label("PairingHeaderLabel", "Label value")
        header_layout.addWidget(time_header)
        header_layout.addWidget(label_header, stretch=1)
        layout.addWidget(header)

        self.time_rows = []
        for _row_index in range(3):
            row, row_layout = wizard_row(
                "TimePreviewRow", spacing=10, margins=(9, 5, 9, 5)
            )
            time_label = wizard_label("TimePreviewTime", "")
            time_label.setFixedWidth(150)
            label_value = wizard_label("TimePreviewValue", "", wrap=True)
            row_layout.addWidget(time_label)
            row_layout.addWidget(label_value, stretch=1)
            layout.addWidget(row)
            self.time_rows.append((time_label, label_value))

        self.caption = wizard_label(
            "SourceDetail", evidence.time_field_preview_caption_text(), wrap=True
        )
        layout.addWidget(self.caption)

        self.empty = QLabel(
            "Preview rows will appear after the selected time and label fields can "
            "be read."
        )
        self.empty.setObjectName("DataImportSourceDetail")
        self.empty.setWordWrap(True)
        layout.addWidget(self.empty)

        self._refresh_rows(evidence)
        return table

    def _field_review_panel(self, method: str, evidence: PlacementReview) -> QFrame:
        panel = QFrame()
        panel.setObjectName("DataImportTimeCheckPanel")
        panel.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 10, 12, 11)
        layout.setSpacing(5 if method == "time_field" else 6)
        title = QLabel(
            {
                "time_field": "Check",
                "interval": "Interval check",
                "event_code": "Code mapping review",
            }[method]
        )
        title.setObjectName("DataImportSourceTitle")
        layout.addWidget(title)
        review = evidence.placement_review(method)
        if method == "time_field":
            status = self.time_field_check_label = QLabel(
                evidence.time_field_check_text(review)
            )
        elif method == "interval":
            status = self.interval_check_label = QLabel(
                evidence.interval_check_text(review)
            )
            layout.addWidget(
                event_rules_table(
                    ["Field", "Rows", "Review"],
                    evidence.interval_review_rows(review),
                )
            )
        else:
            status = self.event_code_check_label = QLabel(
                evidence.event_code_check_text(review)
            )
            layout.addWidget(
                event_rules_table(
                    ["Label code", "Label value", "EEG events", "Review"],
                    evidence.event_code_mapping_rows(review),
                )
            )
            unlabeled_rows = evidence.unlabeled_eeg_event_rows(review)
            if unlabeled_rows:
                layout.addWidget(wizard_label("SourceTitle", "EEG events not labeled"))
                layout.addWidget(
                    event_rules_table(
                        ["Event", "Use as", "Occurrences"],
                        unlabeled_rows,
                    )
                )
        status.setObjectName("DataImportRuleStatus")
        status.setWordWrap(True)
        layout.addWidget(status)
        return panel

    def refresh_time(self, evidence: PlacementReview) -> None:
        self.time_field_check_label.setText(
            evidence.time_field_check_text(evidence.placement_review("time_field"))
        )
        self.caption.setText(evidence.time_field_preview_caption_text())
        self._refresh_rows(evidence)

    def _refresh_rows(self, evidence: PlacementReview) -> None:
        rows = evidence.time_label_preview_rows()
        for index, (time_label, label_value) in enumerate(self.time_rows):
            visible = index < len(rows)
            frame = time_label.parentWidget()
            if frame is not None:
                frame.setVisible(visible)
            time_label.setText(rows[index]["time"] if visible else "")
            label_value.setText(rows[index]["label"] if visible else "")
            time_label.setVisible(visible)
            label_value.setVisible(visible)
        self.empty.setVisible(not rows)
        self.caption.setVisible(bool(rows))


def placement_page(title: str, detail: str) -> tuple[QFrame, QVBoxLayout]:
    page, layout = wizard_column(
        "PlacementDetail", spacing=8, margins=(12, 10, 12, 11), fixed=True
    )
    layout.addWidget(_placement_section_title(title, detail))
    return page, layout


def _placement_section_title(title: str, detail: str) -> QWidget:
    block, layout = wizard_column("PlacementSectionTitle", spacing=2, fixed=True)
    title_label = wizard_label("SourceTitle", title)
    detail_label = wizard_label("SourceDetail", detail, wrap=True)
    layout.addWidget(title_label)
    layout.addWidget(detail_label)
    return block


def rule_control(label: str, selector: QComboBox) -> QFrame:
    frame, layout = wizard_column(
        "RuleControl", spacing=4, margins=(8, 5, 8, 6), fixed=True
    )
    title = wizard_label("RuleLabel", label)
    layout.addWidget(title)
    layout.addWidget(selector)
    return frame


def sync_options(
    buttons: dict[str, QCheckBox] | dict[str, QRadioButton], selected: set[str]
) -> None:
    for value, button in buttons.items():
        active = value in selected
        if active != button.isChecked():
            with QSignalBlocker(button):
                button.setChecked(active)
        frame = button.parentWidget()
        if frame is not None and frame.property("selected") != active:
            frame.setProperty("selected", active)
            style = frame.style()
            if style is not None:
                style.unpolish(frame)
                style.polish(frame)


def set_combo_current_data(selector: QComboBox, value: str) -> None:
    index = selector.findData(value)
    if index < 0:
        selector.addItem(
            label_choice_display(value),
            value,
        )
        index = selector.findData(value)
    if index >= 0:
        selector.setCurrentIndex(index)


def target_header(register: Callable[[QWidget], None]) -> QFrame:
    header, layout = wizard_row("PairingHeader", spacing=10, margins=(10, 0, 10, 0))
    layout.addWidget(pairing_header_label("Target", 64))
    layout.addWidget(pairing_header_label("Event", 58))
    layout.addWidget(pairing_header_label("Use as"), stretch=2)
    evidence_header = pairing_header_label("Source evidence")
    layout.addWidget(evidence_header, stretch=3)
    register(evidence_header)
    layout.addWidget(pairing_header_label("Occurrences", 92))
    return header


def target_row(
    display: str,
    value: str,
    selected: bool,
    event: dict[str, Any],
    register: Callable[[QWidget], None],
    changed: Callable[[], None],
) -> tuple[QFrame, QCheckBox]:
    row = QFrame()
    row.setObjectName("DataImportTargetEventRow")
    row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    row.setProperty("selected", selected)
    layout = QHBoxLayout(row)
    layout.setContentsMargins(10, 7, 10, 7)
    layout.setSpacing(10)
    checkbox = QCheckBox("Use")
    checkbox.setObjectName("DataImportTargetEventCheckbox")
    checkbox.setProperty("event_code", value)
    checkbox.setChecked(selected)
    checkbox.setFixedWidth(64)
    checkbox.toggled.connect(changed)
    layout.addWidget(checkbox)
    code = wizard_label("TargetEventCode", value)
    code.setFixedWidth(58)
    layout.addWidget(code)
    meaning = wizard_label(
        "SourceTitle",
        str(event.get("use_as") or event.get("reason") or display),
        wrap=True,
    )
    layout.addWidget(meaning, stretch=2)
    evidence = wizard_label(
        "SourceDetail",
        str(event.get("evidence") or event.get("reason") or ""),
        wrap=True,
    )
    layout.addWidget(evidence, stretch=3)
    register(evidence)
    count = wizard_label("PairingBadge", event_count_text(event) or "")
    count.setAlignment(Qt.AlignmentFlag.AlignCenter)
    count.setFixedWidth(92)
    layout.addWidget(count)
    return row, checkbox


METHODS = {
    "eeg_event": (
        "EEG event order",
        "Use label rows in order across selected EEG events.",
    ),
    "time_field": ("Label time", "Use a time column from the label file."),
    "interval": ("Label interval", "Use onset plus duration or end time."),
    "event_code": ("Label event code", "Match label rows by event code values."),
}


def method_selector(
    current: str, select: Callable[[str], None]
) -> tuple[QFrame, dict[str, QRadioButton]]:
    frame = QFrame()
    frame.setObjectName("DataImportPlacementSelector")
    layout = QGridLayout(frame)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setHorizontalSpacing(8)
    layout.setVerticalSpacing(8)
    title = wizard_label("RuleLabel", "Place labels by")
    layout.addWidget(title, 0, 0, 1, 4)
    buttons = {}
    group = QButtonGroup(frame)
    group.setExclusive(True)
    for column, (value, (option_title, hint)) in enumerate(METHODS.items()):
        option = QFrame()
        option.setObjectName("DataImportPlacementOption")
        option.setProperty("selected", value == current)
        option_layout = QVBoxLayout(option)
        option_layout.setContentsMargins(10, 8, 10, 9)
        option_layout.setSpacing(4)
        radio = QRadioButton(option_title)
        radio.setObjectName("DataImportPlacementRadio")
        radio.setChecked(value == current)
        radio.toggled.connect(
            lambda checked, method=value: (select(method) if checked else None)
        )
        group.addButton(radio)
        option_layout.addWidget(radio)
        detail = wizard_label("PlacementOptionDetail", hint, wrap=True)
        option_layout.addWidget(detail)
        layout.addWidget(option, 1, column)
        buttons[value] = radio
    return frame, buttons


def conversion_card(
    parent: QWidget, go_back: Callable[[], None]
) -> tuple[QFrame, QLabel]:
    card = QFrame()
    card.setObjectName("DataImportConversionActionCard")
    card.setVisible(False)
    layout = QGridLayout(card)
    layout.setContentsMargins(13, 12, 13, 12)
    layout.setHorizontalSpacing(14)
    layout.setVerticalSpacing(9)

    text_layout = QVBoxLayout()
    text_layout.setContentsMargins(0, 0, 0, 0)
    text_layout.setSpacing(4)
    title = wizard_label("ActionIssue", "XBrainLab cannot match this label file yet")
    reason = wizard_label("ActionText", "", wrap=True)
    text_layout.addWidget(title)
    text_layout.addWidget(reason)
    layout.addLayout(text_layout, 0, 0, 1, 2)

    action_layout = QVBoxLayout()
    action_layout.setContentsMargins(0, 0, 0, 0)
    action_layout.setSpacing(6)
    back = QPushButton("Go to Load Labels")
    back.setObjectName("DataImportToolButton")
    back.clicked.connect(go_back)
    action_layout.addWidget(back)

    show = QPushButton("View required format")
    show.setObjectName("DataImportTertiaryButton")
    show.clicked.connect(lambda: _show_format(parent))
    action_layout.addWidget(show)
    layout.addLayout(
        action_layout,
        0,
        2,
        alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    )
    layout.setColumnStretch(0, 2)
    layout.setColumnStretch(1, 1)
    layout.setColumnStretch(2, 1)
    return card, reason


def _show_format(parent: QWidget) -> None:
    dialog = ConvertedLabelTableDialog(parent)
    dialog.setStyleSheet(parent.styleSheet())
    dialog.exec()


FIELD_PAGES = {
    "time_field": (
        "Use this when each label row has a time or sample position. "
        "If rows simply follow EEG events, use EEG event order.",
        "Time column",
        "Choose the label-file time field.",
    ),
    "interval": (
        "Use a start field plus duration or end time from the label file.",
        "Start field",
        "Choose the interval start field.",
    ),
    "event_code": (
        "Use a code field in the label file to match EEG event codes.",
        "Label event code field",
        "Choose the label-file event code field.",
    ),
}


def field_controls(fields: list[tuple[str, QComboBox]]) -> QGridLayout:
    controls = QGridLayout()
    controls.setContentsMargins(0, 0, 0, 0)
    controls.setHorizontalSpacing(10)
    controls.setVerticalSpacing(8)
    for column, (label, combo) in enumerate(fields):
        controls.addWidget(rule_control(label, combo), 0, column)
        controls.setColumnStretch(column, 1)
    return controls


def target_page(
    targets: TargetEvents,
    selected: set[str],
    status_text: str,
    advanced: Callable[[QWidget], None],
    changed: Callable[[], None],
) -> tuple[QFrame, dict[str, QCheckBox], QLabel]:
    page, layout = placement_page(
        "Target EEG events",
        "Label rows are assigned in file order across the selected EEG events.",
    )
    buttons: dict[str, QCheckBox] = {}
    choices = targets.choices
    if choices:
        layout.addWidget(target_header(advanced))
        for display, value in choices:
            row, checkbox = target_row(
                display,
                value,
                value in selected,
                targets.by_code[value],
                advanced,
                changed,
            )
            buttons[value] = checkbox
            layout.addWidget(row)
    else:
        layout.addWidget(
            empty_state(
                "No EEG event candidates are available yet. Review labels after "
                "the recording exposes event markers.",
            )
        )
    status = wizard_label("RuleStatus", status_text, wrap=True)
    layout.addWidget(status)
    return page, buttons, status
