"""Shared Qt building blocks for the import steps."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import NamedTuple

from PyQt6.QtCore import QRect, Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


def wizard_label(style: str, text: str | None = None, *, wrap: bool = False) -> QLabel:
    label = QLabel() if text is None else QLabel(text)
    label.setObjectName(f"DataImport{style}")
    if wrap:
        label.setWordWrap(True)
    return label


def _wizard_frame(style: str, fixed: bool) -> QFrame:
    frame = QFrame()
    frame.setObjectName(f"DataImport{style}")
    if fixed:
        frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    return frame


def wizard_row(
    style: str,
    *,
    spacing: int,
    margins: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> tuple[QFrame, QHBoxLayout]:
    frame = _wizard_frame(style, False)
    layout = QHBoxLayout(frame)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return frame, layout


def wizard_column(
    style: str,
    *,
    spacing: int,
    margins: tuple[int, int, int, int] = (0, 0, 0, 0),
    fixed: bool = False,
) -> tuple[QFrame, QVBoxLayout]:
    frame = _wizard_frame(style, fixed)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return frame, layout


def panel_header(
    title: str,
    *,
    action: QWidget | None = None,
) -> QFrame:
    header, layout = wizard_row("PanelHeader", spacing=12)
    title_label = wizard_label("PanelTitle", title)
    layout.addWidget(title_label, 1)
    if action is not None:
        layout.addWidget(action, 0, Qt.AlignmentFlag.AlignTop)
    return header


def card(title: str, *, action: QWidget | None = None) -> tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setObjectName("DataImportCard")
    card.setSizePolicy(
        QSizePolicy.Policy.Preferred,
        QSizePolicy.Policy.Maximum,
    )
    layout = QVBoxLayout(card)
    layout.setContentsMargins(14, 12, 14, 12)
    layout.setSpacing(10 if action is None else 8)
    title_label = wizard_label("CardTitle", title)
    if action is None:
        layout.addWidget(title_label)
    else:
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)
        header.addWidget(title_label, alignment=Qt.AlignmentFlag.AlignTop)
        header.addStretch()
        header.addWidget(action)
        layout.addLayout(header)
    return card, layout


def pairing_header_label(text: str, width: int | None = None) -> QLabel:
    label = wizard_label("PairingHeaderLabel", text)
    label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    label.setSizePolicy(
        QSizePolicy.Policy.Expanding if width is None else QSizePolicy.Policy.Fixed,
        QSizePolicy.Policy.Minimum,
    )
    if width is not None:
        label.setFixedWidth(width)
    return label


def wrapped_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def label_choice_display(value: str) -> str:
    cleaned = value.replace("_", " ").strip()
    return cleaned[:1].upper() + cleaned[1:] if cleaned else value


def prepare_table_combo(selector: QComboBox) -> None:
    selector.setSizeAdjustPolicy(
        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
    )
    selector.setMinimumContentsLength(1)
    selector.setSizePolicy(
        QSizePolicy.Policy.Ignored,
        QSizePolicy.Policy.Fixed,
    )


def clear_layout(layout: QVBoxLayout, *, keep: QWidget | None = None) -> None:
    # The event tree stays mounted between the heading and the editable rows.
    index = 0
    while index < layout.count():
        item = layout.itemAt(index)
        widget = item.widget() if item is not None else None
        if keep is not None and widget is keep:
            index += 1
            continue
        layout.takeAt(index)
        if widget is not None:
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()


def empty_state(text: str) -> QLabel:
    label = wizard_label("EmptyState", text, wrap=True)
    return label


def list_preview(values: list[str], *, total: int) -> str:
    remaining = total - len(values)
    return ", ".join(values) + (f" +{remaining} more" if remaining else "")


def event_grid(name: str, headers: Sequence[str]) -> tuple[QFrame, QGridLayout]:
    table = QFrame()
    table.setObjectName(name)
    table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    grid = QGridLayout(table)
    grid.setContentsMargins(10, 7, 10, 8)
    for column, header in enumerate(headers):
        label = wizard_label("PairingHeaderLabel", header)
        grid.addWidget(label, 0, column)
    return table, grid


def event_rules_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> QWidget:
    table, grid = event_grid("DataImportEventRulesTable", headers)
    table.setMinimumHeight(32 + max(len(rows), 1) * 24)
    grid.setHorizontalSpacing(12)
    grid.setVerticalSpacing(5)
    for row_index, row in enumerate(rows, start=1):
        for column, value in enumerate(row):
            label = QLabel(value)
            label.setObjectName(
                "DataImportPairingFile" if column == 0 else "DataImportSourceDetail"
            )
            label.setWordWrap(column == len(row) - 1)
            label.setMinimumHeight(18)
            grid.addWidget(label, row_index, column)
    for column in range(len(headers)):
        grid.setColumnStretch(column, 2 if column == len(headers) - 1 else 1)
    return table


def grid_text(
    grid: QGridLayout,
    row: int,
    column: int,
    text: str,
    *,
    word_wrap: bool | None = None,
) -> QLabel:
    label = QLabel(text)
    if row == 0:
        label.setObjectName("DataImportPairingHeaderLabel")
    else:
        label.setObjectName(
            "DataImportPairingFile" if column == 0 else "DataImportSourceDetail"
        )
        label.setMinimumHeight(24)
    should_wrap = column in {1, 2} if word_wrap is None else word_wrap
    label.setWordWrap(should_wrap)
    label.setMinimumWidth(0)
    if should_wrap:
        label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
    grid.addWidget(label, row, column)
    return label


def rule_combo(
    parent: QWidget,
    choices: list[tuple[str, str]],
    current_value: str,
    tooltip: str,
) -> QComboBox:
    selector = QComboBox(parent)
    prepare_table_combo(selector)
    selector.setToolTip(tooltip)
    seen_values: set[str] = set()
    for display, value in choices:
        if value in seen_values:
            continue
        selector.addItem(display, value)
        seen_values.add(value)
    if current_value and current_value not in seen_values:
        selector.addItem(label_choice_display(current_value), current_value)
    current_index = selector.findData(current_value)
    if current_index >= 0:
        selector.setCurrentIndex(current_index)
    elif selector.count() > 0:
        selector.setCurrentIndex(0)
    return selector


def combo_current_data(selector: QComboBox) -> str:
    value = selector.currentData()
    return str(value).strip() if value is not None else ""


def label_source_selector(
    parent: QWidget, layout: QVBoxLayout, *, loaded: bool, bids: bool, embedded: bool
) -> QComboBox:
    loaded_label = "BIDS events.tsv" if bids else "Loaded label files"
    choices = [
        ("Labels inside EEG files", "internal_events"),
        (loaded_label, "loaded_label_files"),
    ]
    if loaded:
        choices.reverse()
    current = "internal_events" if embedded else choices[0][1]
    combo = rule_combo(
        parent,
        choices,
        current,
        "Choose whether labels come from the EEG files or from loaded label files.",
    )
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(10)
    row.addWidget(_source_control(combo))
    row.addStretch(1)
    layout.addLayout(row)
    return combo


def _source_control(combo: QComboBox) -> QFrame:
    frame = QFrame()
    frame.setObjectName("DataImportLabelSourceModeControl")
    frame.setFixedWidth(280)
    frame.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    layout = QHBoxLayout(frame)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(7)
    title = wizard_label("LabelSourceChoiceLabel", "Source")
    title.setFixedWidth(48)
    title.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    layout.addWidget(title, alignment=Qt.AlignmentFlag.AlignVCenter)
    combo.setMinimumContentsLength(24)
    combo.setMinimumWidth(225)
    combo.setMaximumWidth(225)
    combo.setSizePolicy(
        QSizePolicy.Policy.Fixed,
        QSizePolicy.Policy.Fixed,
    )
    layout.addWidget(
        combo,
        alignment=Qt.AlignmentFlag.AlignVCenter,
    )
    return frame


def remap_choices(selectors: dict[str, QComboBox]) -> dict[str, str]:
    return {
        saved: str(value)
        for saved, selector in selectors.items()
        if (value := selector.currentData()) is not None and str(value)
    }


class _ReviewCell(NamedTuple):
    badge: QLabel
    summary: QLabel
    button: QPushButton | None


class ReviewGrid(QGridLayout):
    """Keep each fixed row's labels and action together across refreshes."""

    def __init__(self, save: QPushButton, navigate: Callable[[str], None]) -> None:
        super().__init__()
        self._save = save
        self._navigate = navigate
        self.cells: dict[str, _ReviewCell] = {}
        self.setContentsMargins(0, 0, 0, 0)
        self.setHorizontalSpacing(10)
        self.setVerticalSpacing(6)
        self.setColumnMinimumWidth(0, 118)
        self.setColumnMinimumWidth(1, 132)
        self.setColumnStretch(2, 1)

    def _mount_review_row(self, index: int, row: dict[str, str]) -> None:
        """Mount the fixed rows once, after the grid has a parent widget."""
        item = row["item"]
        center = Qt.AlignmentFlag.AlignVCenter
        left = Qt.AlignmentFlag.AlignLeft | center
        name = wizard_label("ReviewItem", item)
        name.setAlignment(left)
        self.addWidget(name, index, 0, alignment=center)

        badge = QLabel()
        badge.setObjectName(self._status_name(row["status"]))
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(132, max(badge.fontMetrics().height() + 14, 30))
        self.addWidget(badge, index, 1, alignment=left)

        summary = wizard_label("ReviewSummary", wrap=True)
        summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        summary.setAlignment(left)
        summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.addWidget(summary, index, 2)

        button = None
        if item == "Recipe":
            button = self._save
        elif target := row.get("target_step"):
            button = QPushButton()
            button.setObjectName("DataImportReviewAction")
            button.clicked.connect(lambda _checked=False: self._navigate(target))
        if button is not None:
            self.addWidget(
                button, index, 3, alignment=Qt.AlignmentFlag.AlignRight | center
            )
        self.cells[item] = _ReviewCell(badge, summary, button)

    def render_rows(self, rows: list[dict[str, str]]) -> None:
        for index, row in enumerate(rows):
            item = row["item"]
            if item not in self.cells:
                self._mount_review_row(index, row)
            badge, summary, button = self.cells[item]
            badge.setText(row["status"])
            name = self._status_name(row["status"])
            if badge.objectName() != name:
                badge.setObjectName(name)
                if style := badge.style():
                    style.unpolish(badge)
                    style.polish(badge)
            summary.setText(row["summary"])
            summary.setToolTip(row.get("detail", ""))
            summary.setAccessibleDescription(summary.toolTip())
            height = max(badge.height(), self._wrapped_review_height(summary, 220) + 10)
            summary.setMinimumHeight(height)
            self.setRowMinimumHeight(index, height)
            if button is not None:
                button.setText(row.get("action", ""))
                button.setVisible(bool(button.text()))
        self.activate()

    @staticmethod
    def _wrapped_review_height(summary: QLabel, width: int) -> int:
        return (
            summary.fontMetrics()
            .boundingRect(
                QRect(0, 0, width, 10_000),
                int(
                    Qt.AlignmentFlag.AlignLeft
                    | Qt.AlignmentFlag.AlignVCenter
                    | Qt.TextFlag.TextWordWrap
                ),
                summary.text(),
            )
            .height()
        )

    def fit_rows(self) -> None:
        """Fit wrapped review summaries without inflating compact final steps."""
        self.activate()
        for row, cell in enumerate(self.cells.values()):
            summary = cell.summary
            width = summary.width()
            if width <= 0:
                continue
            summary.setMinimumHeight(0)
            height = max(
                summary.heightForWidth(width),
                self._wrapped_review_height(summary, width),
                summary.fontMetrics().height() + 14,
            )
            summary.setMinimumHeight(height)
            self.setRowMinimumHeight(row, height)
        self.activate()

    @staticmethod
    def _status_name(status: str) -> str:
        return {
            "Ready": "DataImportReviewStatusReady",
            "Completed": "DataImportReviewStatusReady",
            "Safe": "DataImportReviewStatusReady",
            "Saved": "DataImportReviewStatusReady",
            "Loaded": "DataImportReviewStatusNeutral",
            "Skipped": "DataImportReviewStatusNeutral",
            "Ready with notes": "DataImportReviewStatusReadyWithNotes",
            "Will save": "DataImportReviewStatusNeutral",
            "Warning": "DataImportReviewStatusNeedsReview",
            "Blocking": "DataImportReviewStatusMissing",
            "Too large": "DataImportReviewStatusMissing",
            "Unknown": "DataImportReviewStatusNeedsReview",
            "Needs review": "DataImportReviewStatusNeedsReview",
            "Missing": "DataImportReviewStatusMissing",
            "Incomplete": "DataImportReviewStatusIncomplete",
            "Action required": "DataImportReviewStatusIncomplete",
            "Not saved": "DataImportReviewStatusNeutral",
        }.get(status, "DataImportReviewStatus")
