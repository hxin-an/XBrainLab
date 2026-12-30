"""Data Import wizard fixtures, actions and visible-state measurements for walkthroughs."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QPoint
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTreeWidget,
    QWidget,
)

from scripts.validation.data_import_capture_contract import REVIEW_ITEMS
from scripts.validation.training_evidence_fixture import write_training_ready_raw_fif
from XBrainLab.ui.dialogs.dataset import DataInterpretationPreviewDialog


def write_synthetic_raw_fif(source_dir: Path, event_rows: tuple[str, ...]) -> Path:
    """Write the two deterministic EEG recordings into this capture's new directory."""
    source_dir.mkdir()
    source_path = source_dir / "sub-01_task-mi_run-1_raw.fif"
    for path, seed in (
        (source_path, 17),
        (source_dir / "sub-01_task-mi_run-2_raw.fif", 23),
    ):
        write_training_ready_raw_fif(
            path, seed=seed, duration=6, onsets=(1, 2, 3, 4, 5, 5.5)
        )
    (source_dir / "events.tsv").write_text(
        "onset\tduration\ttrial_type\n" + "\n".join(event_rows) + "\n",
        encoding="utf-8",
    )
    (source_dir / "events.json").write_text(
        json.dumps(
            {
                "trial_type": {
                    "Levels": {
                        "left": "Left hand",
                        "right": "Right hand",
                    },
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return source_path


def _view_geometry(
    view: QTableWidget | QTreeWidget, header: QHeaderView | None
) -> dict[str, Any]:
    """Measure a table or tree while its owning wizard page is visible."""
    viewport = view.viewport()
    horizontal = view.horizontalScrollBar()
    vertical = view.verticalScrollBar()
    columns = range(view.columnCount())
    partial = []
    if viewport is not None:
        edge = viewport.rect().bottom()
        partial = [i for i, top, bottom in _row_bounds(view) if top < edge < bottom]
    return {
        "resize_modes": [header.sectionResizeMode(i).name for i in columns]
        if header is not None
        else [],
        "stretch_last_section": header is not None and header.stretchLastSection(),
        "header_length": header.length() if header is not None else 0,
        "viewport_width": viewport.width() if viewport is not None else 0,
        "column_widths": [view.columnWidth(i) for i in columns],
        "horizontal_scrollbar_max": horizontal.maximum()
        if horizontal is not None
        else 0,
        "vertical_scrollbar_max": vertical.maximum() if vertical is not None else 0,
        "partial_visible_rows": partial,
        "text_elide_mode": view.textElideMode().name,
    }


def _row_bounds(view: QTableWidget | QTreeWidget) -> Iterator[tuple[int, int, int]]:
    if isinstance(view, QTableWidget):
        for row in range(view.rowCount()):
            top = view.rowViewportPosition(row)
            yield row, top, top + view.rowHeight(row)
    else:
        for row in range(view.topLevelItemCount()):
            item = view.topLevelItem(row)
            if item is not None and (rect := view.visualItemRect(item)).isValid():
                yield row, rect.top(), rect.bottom()


def table_state(
    table: QTableWidget,
    *,
    panel: QWidget | None = None,
    right_boundary: QWidget | None = None,
) -> dict[str, Any]:
    """Return visible table text and resize policy for replay evidence."""
    columns = range(table.columnCount())
    state: dict[str, Any] = {
        "headers": [
            item.text() if (item := table.horizontalHeaderItem(i)) is not None else ""
            for i in columns
        ],
        "rows": [
            [
                item.text() if (item := table.item(row, i)) is not None else ""
                for i in columns
            ]
            for row in range(table.rowCount())
        ],
        **_view_geometry(table, table.horizontalHeader()),
        "widget_width": table.width(),
        "widget_x": table.x(),
    }
    if panel is not None:
        state["panel_width"] = panel.width()
        table_right = table.mapTo(panel, QPoint(table.width(), 0)).x()
        state["table_right_x"] = table_right
        if right_boundary is not None:
            boundary_left = right_boundary.mapTo(panel, QPoint()).x()
            state["right_boundary_x"] = boundary_left
            state["right_gap_to_boundary"] = boundary_left - table_right
    return state


def tree_rows(tree: QTreeWidget) -> list[list[str]]:
    """Return visible rows from a QTreeWidget."""
    rows: list[list[str]] = []
    for index in range(tree.topLevelItemCount()):
        item = tree.topLevelItem(index)
        if item is None:
            continue
        row: list[str] = []
        for column in range(tree.columnCount()):
            widget = tree.itemWidget(item, column)
            if isinstance(widget, QComboBox):
                row.append(widget.currentText())
            else:
                row.append(item.text(column))
        rows.append(row)
    return rows


def review_summary_rows(dialog: DataInterpretationPreviewDialog) -> list[list[str]]:
    """Read the six item, status and summary labels from the displayed review."""
    layout = dialog.review.review_grid
    rows = []
    for row in range(layout.rowCount()):
        first = layout.itemAtPosition(row, 0)
        item = first.widget() if first is not None else None
        if item is None or item.objectName() != "DataImportReviewItem":
            continue
        values = []
        for col in range(3):
            cell = layout.itemAtPosition(row, col)
            label = cell.widget() if cell is not None else None
            if (
                label is None
                or not isinstance(label, QLabel)
                or not label.isVisibleTo(dialog)
                or not label.text()
            ):
                raise RuntimeError(
                    f"Missing visible import review cell ({row}, {col})."
                )
            values.append(label.text())
        rows.append(values)
    if tuple(row[0] for row in rows) != REVIEW_ITEMS:
        raise RuntimeError("The import review must display all six status rows.")
    return rows


def tree_state(tree: QTreeWidget) -> dict[str, Any]:
    """Return visible tree text and geometry evidence for replay artifacts."""
    item = tree.headerItem()
    return {
        "headers": [
            item.text(i) if item is not None else "" for i in range(tree.columnCount())
        ],
        "rows": tree_rows(tree),
        **_view_geometry(tree, tree.header()),
        "alternating_row_colors": tree.alternatingRowColors(),
    }


def pairing_rows(dialog: DataInterpretationPreviewDialog) -> list[list[str]]:
    """Return the EEG-to-label rows that are actually visible to the user."""
    return [
        [key, selector.currentText(), dialog.match.pairing.badges[key].text()]
        for key, selector in dialog.match.pairing.selectors.items()
    ]


def pairing_rows_state(dialog: DataInterpretationPreviewDialog) -> dict[str, Any]:
    """Capture geometry and values from the visible file-pairing controls."""
    widget = dialog.match.pairing.rows
    overflowing_controls: set[str] = set()
    for eeg_file, control in [
        *dialog.match.pairing.selectors.items(),
        *dialog.match.pairing.badges.items(),
    ]:
        top_left = control.mapTo(widget, QPoint(0, 0))
        if top_left.x() < 0 or top_left.x() + control.width() > widget.width():
            overflowing_controls.add(eeg_file)
    width = max(widget.width(), 0)
    return {
        "headers": ["EEG file", "Label file", "Status"],
        "rows": pairing_rows(dialog),
        "visible": widget.isVisibleTo(dialog),
        "header_length": width,
        "viewport_width": width,
        "widget_width": width,
        "horizontal_scrollbar_max": 0,
        "vertical_scrollbar_max": 0,
        "partial_visible_rows": [],
        "overflowing_controls": sorted(overflowing_controls),
        "text_elide_mode": "visible controls",
        "alternating_row_colors": False,
    }


def _select_trial_type_role(tree: QTreeWidget) -> None:
    """Use the source field, even when the visible event label is humanized."""
    for index in range(tree.topLevelItemCount()):
        item = tree.topLevelItem(index)
        if item is None or item.toolTip(0) != "Source event field: trial_type":
            continue
        selector = tree.itemWidget(item, 2)
        if isinstance(selector, QComboBox):
            selector.setCurrentText("Class cue")
        else:
            item.setText(2, "Class cue")


def apply_review_choices(dialog: DataInterpretationPreviewDialog) -> None:
    """Apply the review choices used by the Data Interpretation replay."""
    show_dialog_step(dialog, "Review Metadata")
    metadata_item = dialog.file_tree.topLevelItem(0)
    if metadata_item is not None and dialog.file_tree.isVisibleTo(dialog):
        metadata_item.setText(1, "S01")
        metadata_item.setText(2, "session-01")
        metadata_item.setText(3, "motor-imagery")

    show_dialog_step(dialog, "Match Labels")
    selectors = dialog.match.pairing.selectors
    if selectors:
        pairing_selector = selectors.get("sub-01_task-mi_run-2_raw.fif")
        if pairing_selector is None:
            if len(selectors) != 1:
                raise RuntimeError("Missing second walkthrough recording.")
            pairing_selector = next(iter(selectors.values()))
        index = next(
            (
                i
                for i in range(pairing_selector.count())
                if Path(str(pairing_selector.itemData(i))).name == "events.tsv"
            ),
            -1,
        )
        if index < 0:
            raise RuntimeError("Missing walkthrough label file events.tsv.")
        if pairing_selector.isVisibleTo(dialog) and pairing_selector.isEnabled():
            pairing_selector.setCurrentIndex(index)

    for selector, value in (
        (dialog.match.placement.rule_label_field_combo, "trial_type"),
        (dialog.match.placement.rule_use_as_combo, "class cue labels"),
    ):
        if not selector.isVisibleTo(dialog) or not selector.isEnabled():
            continue
        index = selector.findData(value)
        if index >= 0:
            selector.setCurrentIndex(index)

    _resolve_event_values(dialog)
    if dialog.match.internal.event_tree.isVisibleTo(dialog):
        _select_trial_type_role(dialog.match.internal.event_tree)


def _resolve_event_values(dialog: DataInterpretationPreviewDialog) -> None:
    editor = dialog.match.event_value_editor
    unresolved = editor.unresolved_values()
    if not unresolved:
        return
    class_names = {"left": "Left hand", "right": "Right hand"}
    unexpected = [value for value in unresolved if value not in class_names]
    if unexpected:
        raise RuntimeError(
            "Walkthrough fixture exposed unexpected unresolved label value(s): "
            + ", ".join(unexpected)
        )
    toggle = dialog.match.match_advanced_toggle
    if not editor.isVisibleTo(dialog) or not editor.isEnabled():
        raise RuntimeError("Walkthrough event decisions are unavailable.")
    restore = not toggle.isChecked()
    if restore:
        if not toggle.isVisibleTo(dialog) or not toggle.isEnabled():
            raise RuntimeError("Walkthrough event roles are unavailable.")
        toggle.click()
    try:
        for raw_value in unresolved:
            editor.set_value_decision(
                raw_value,
                role="stimulus",
                use="class",
                class_name=class_names[raw_value],
            )
    finally:
        if restore:
            toggle.click()


def show_dialog_step(dialog: DataInterpretationPreviewDialog, step_title: str) -> None:
    """Show one wizard step before screenshot or geometry capture."""
    dialog._go_to_step(dialog._step_titles.index(step_title))
    QApplication.processEvents()


def wizard_tables(dialog: DataInterpretationPreviewDialog) -> dict[str, Any]:
    """Measure each wizard table and return to the captured step."""
    current_step = dialog._step_titles[dialog.step_stack.currentIndex()]
    try:
        show_dialog_step(dialog, "Review Metadata")
        dialog._fit_all_tree_columns_to_viewport()
        QApplication.processEvents()
        metadata = tree_state(dialog.file_tree)
        show_dialog_step(dialog, "Match Labels")
        QApplication.processEvents()
        pairing = pairing_rows_state(dialog)
        dialog._fit_all_tree_columns_to_viewport()
        QApplication.processEvents()
        return {
            "metadata": metadata,
            "file_pairing": pairing,
            "events": tree_state(dialog.match.internal.event_tree),
        }
    finally:
        show_dialog_step(dialog, current_step)
