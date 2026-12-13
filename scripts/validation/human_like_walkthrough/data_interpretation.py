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
    QTreeWidgetItem,
    QWidget,
)

from scripts.validation.training_evidence_fixture import write_training_ready_raw_fif
from XBrainLab.ui.dialogs.dataset import DataInterpretationPreviewDialog


def write_synthetic_raw_fif(source_dir: Path, event_rows: tuple[str, ...]) -> Path:
    """Write the two deterministic EEG recordings into this capture's new directory."""
    source_dir.mkdir()
    source_path = source_dir / "sub-01_task-mi_run-1_raw.fif"
    _write_raw_file(source_path, seed=17)
    _write_raw_file(source_dir / "sub-01_task-mi_run-2_raw.fif", seed=23)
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


def _write_raw_file(path: Path, *, seed: int) -> None:
    write_training_ready_raw_fif(
        path, seed=seed, duration=6, onsets=(1, 2, 3, 4, 5, 5.5)
    )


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
    layout = dialog._review_import_rows_layout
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
    if [row[0] for row in rows] != [
        "EEG data",
        "Metadata",
        "Label source",
        "Label placement",
        "Resource check",
        "Recipe",
    ]:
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
        [key, selector.currentText(), dialog._eeg_label_status_widgets[key].text()]
        for key, selector in dialog._eeg_label_widgets.items()
    ]


def pairing_rows_state(dialog: DataInterpretationPreviewDialog) -> dict[str, Any]:
    """Capture geometry and values from the visible file-pairing controls."""
    widget = dialog.label_pairing_rows_widget
    overflowing_controls: set[str] = set()
    for eeg_file, control in [
        *dialog._eeg_label_widgets.items(),
        *dialog._eeg_label_status_widgets.items(),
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


def set_tree_cell(tree: QTreeWidget, item: Any, column: int, text: str) -> None:
    """Set a tree cell through its widget when the column has an editor."""
    widget = tree.itemWidget(item, column)
    if isinstance(widget, QComboBox):
        widget.setCurrentText(text)
    else:
        item.setText(column, text)


def apply_review_choices(dialog: DataInterpretationPreviewDialog) -> None:
    """Apply the review choices used by the Data Interpretation replay."""
    metadata_item = dialog.file_tree.topLevelItem(0)
    if metadata_item is not None:
        metadata_item.setText(1, "S01")
        metadata_item.setText(2, "session-01")
        metadata_item.setText(3, "motor-imagery")

    show_dialog_step(dialog, "Match Labels")
    selectors = dialog._eeg_label_widgets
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
        pairing_selector.setCurrentIndex(index)

    for selector, value in (
        (dialog.rule_label_field_combo, "trial_type"),
        (dialog.rule_use_as_combo, "class cue labels"),
    ):
        index = selector.findData(value)
        if index >= 0:
            selector.setCurrentIndex(index)

    value_editor = dialog.event_value_editor
    if value_editor is not None and value_editor.has_rows():
        class_names = {"left": "Left hand", "right": "Right hand"}
        unresolved = value_editor.unresolved_values()
        unexpected = [value for value in unresolved if value not in class_names]
        if unexpected:
            raise RuntimeError(
                "Walkthrough fixture exposed unexpected unresolved label value(s): "
                + ", ".join(unexpected)
            )
        for raw_value in unresolved:
            value_editor.set_value_decision(
                raw_value,
                role="stimulus",
                use="class",
                class_name=class_names[raw_value],
            )

    for index in range(dialog.event_tree.topLevelItemCount()):
        event_item = dialog.event_tree.topLevelItem(index)
        if (
            event_item is not None
            and dialog.event_tree.isVisibleTo(dialog)
            and source_event_field_matches(
                event_item,
                "trial_type",
            )
        ):
            set_tree_cell(dialog.event_tree, event_item, 2, "Class cue")

    dialog._refresh_pairing_status()


def source_event_field_matches(item: QTreeWidgetItem, source_field: str) -> bool:
    """Match a source event field after the UI has humanized its visible label."""
    tooltip_match = item.toolTip(0) == f"Source event field: {source_field}"
    legacy_visible_match = item.text(0) == source_field
    return tooltip_match or legacy_visible_match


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
            "events": tree_state(dialog.event_tree),
        }
    finally:
        show_dialog_step(dialog, current_step)
