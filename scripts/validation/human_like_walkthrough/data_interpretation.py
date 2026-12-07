"""Data Import wizard fixtures, actions and visible-state measurements for walkthroughs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import mne
import numpy as np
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
    """Write one deterministic synthetic EEG file."""
    sfreq = 128
    ch_names = ["C3", "C4", "Cz", "Pz"]
    info = mne.create_info(ch_names=ch_names, sfreq=sfreq, ch_types="eeg")
    data = np.random.default_rng(seed).normal(size=(len(ch_names), sfreq * 6))
    raw = mne.io.RawArray(data, info)
    events = np.array(
        [
            [128, 0, 1],
            [256, 0, 2],
            [384, 0, 1],
            [512, 0, 2],
            [640, 0, 1],
            [704, 0, 2],
        ],
    )
    raw.set_annotations(
        mne.annotations_from_events(
            events,
            sfreq=sfreq,
            event_desc={1: "left", 2: "right"},
        )
    )
    raw.save(path, overwrite=True)


def table_state(
    table: QTableWidget,
    *,
    panel: QWidget | None = None,
    right_boundary: QWidget | None = None,
) -> dict[str, Any]:
    """Return visible table text and resize policy for replay evidence."""
    header = table.horizontalHeader()
    headers: list[str] = []
    for column in range(table.columnCount()):
        header_item = table.horizontalHeaderItem(column)
        headers.append(header_item.text() if header_item is not None else "")
    rows: list[list[str]] = []
    for row in range(table.rowCount()):
        row_values: list[str] = []
        for column in range(table.columnCount()):
            item = table.item(row, column)
            row_values.append(item.text() if item is not None else "")
        rows.append(row_values)
    resize_modes = (
        [
            _resize_mode_name(header.sectionResizeMode(column))
            for column in range(table.columnCount())
        ]
        if header is not None
        else []
    )
    header_length = header.length() if header is not None else 0
    stretch_last_section = (
        bool(header.stretchLastSection()) if header is not None else False
    )
    viewport = table.viewport()
    horizontal_scrollbar = table.horizontalScrollBar()
    vertical_scrollbar = table.verticalScrollBar()
    state: dict[str, Any] = {
        "headers": headers,
        "rows": rows,
        "resize_modes": resize_modes,
        "stretch_last_section": stretch_last_section,
        "header_length": header_length,
        "viewport_width": viewport.width() if viewport is not None else 0,
        "widget_width": table.width(),
        "widget_x": table.x(),
        "column_widths": [
            table.columnWidth(column) for column in range(table.columnCount())
        ],
        "horizontal_scrollbar_max": (
            horizontal_scrollbar.maximum() if horizontal_scrollbar is not None else 0
        ),
        "vertical_scrollbar_max": (
            vertical_scrollbar.maximum() if vertical_scrollbar is not None else 0
        ),
        "partial_visible_rows": partial_visible_table_rows(table),
        "text_elide_mode": table.textElideMode().name,
    }
    if panel is not None:
        state["panel_width"] = panel.width()
        table_right = table.mapTo(panel, QPoint(table.width(), 0)).x()
        state["table_right_x"] = table_right
        if right_boundary is not None:
            boundary_left = right_boundary.mapTo(panel, QPoint(0, 0)).x()
            state["right_boundary_x"] = boundary_left
            state["right_gap_to_boundary"] = boundary_left - table_right
    return state


def _resize_mode_name(mode: QHeaderView.ResizeMode) -> str:
    return mode.name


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
        if not isinstance(item, QLabel) or item.objectName() != "DataImportReviewItem":
            continue
        values = []
        for col in range(3):
            cell = layout.itemAtPosition(row, col)
            label = cell.widget() if cell is not None else None
            if (
                not isinstance(label, QLabel)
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
    header = tree.header()
    headers: list[str] = []
    for column in range(tree.columnCount()):
        header_item = tree.headerItem()
        headers.append(header_item.text(column) if header_item is not None else "")
    resize_modes = (
        [
            _resize_mode_name(header.sectionResizeMode(column))
            for column in range(tree.columnCount())
        ]
        if header is not None
        else []
    )
    viewport = tree.viewport()
    horizontal_scrollbar = tree.horizontalScrollBar()
    vertical_scrollbar = tree.verticalScrollBar()
    return {
        "headers": headers,
        "rows": tree_rows(tree),
        "resize_modes": resize_modes,
        "stretch_last_section": (
            bool(header.stretchLastSection()) if header is not None else False
        ),
        "header_length": header.length() if header is not None else 0,
        "viewport_width": viewport.width() if viewport is not None else 0,
        "column_widths": [
            tree.columnWidth(column) for column in range(tree.columnCount())
        ],
        "horizontal_scrollbar_max": (
            horizontal_scrollbar.maximum() if horizontal_scrollbar is not None else 0
        ),
        "vertical_scrollbar_max": (
            vertical_scrollbar.maximum() if vertical_scrollbar is not None else 0
        ),
        "partial_visible_rows": partial_visible_tree_rows(tree),
        "text_elide_mode": tree.textElideMode().name,
        "alternating_row_colors": tree.alternatingRowColors(),
    }


def pairing_rows(dialog: DataInterpretationPreviewDialog) -> list[list[str]]:
    """Return the EEG-to-label rows that are actually visible to the user."""
    rows: list[list[str]] = []
    selectors = getattr(dialog, "_eeg_label_widgets", {})
    badges = getattr(dialog, "_eeg_label_status_widgets", {})
    for eeg_file, selector in selectors.items():
        if not isinstance(selector, QComboBox):
            continue
        badge = badges.get(eeg_file)
        status = badge.text() if isinstance(badge, QLabel) else ""
        rows.append([eeg_file, selector.currentText(), status])
    return rows


def pairing_rows_state(dialog: DataInterpretationPreviewDialog) -> dict[str, Any]:
    """Capture geometry and values from the visible file-pairing controls."""
    widget = dialog.label_pairing_rows_widget
    selectors = getattr(dialog, "_eeg_label_widgets", {})
    badges = getattr(dialog, "_eeg_label_status_widgets", {})
    overflowing_controls: list[str] = []
    for eeg_file, control in [*selectors.items(), *badges.items()]:
        if not isinstance(control, QWidget):
            continue
        top_left = control.mapTo(widget, QPoint(0, 0))
        if top_left.x() < 0 or top_left.x() + control.width() > widget.width():
            overflowing_controls.append(str(eeg_file))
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
        "overflowing_controls": sorted(set(overflowing_controls)),
        "text_elide_mode": "visible controls",
        "alternating_row_colors": False,
    }


def geometry_int_list(state: dict[str, Any], key: str) -> list[int]:
    """Read a list of integer geometry fields from an artifact row."""
    value = state.get(key, [])
    if not isinstance(value, list):
        return []
    rows: list[int] = []
    for item in value:
        try:
            rows.append(int(item))
        except (TypeError, ValueError):
            continue
    return rows


def partial_visible_tree_rows(tree: QTreeWidget) -> list[int]:
    """Return row indexes that are visibly clipped at the viewport bottom."""
    viewport = tree.viewport()
    if viewport is None:
        return []
    viewport_bottom = viewport.rect().bottom()
    partial: list[int] = []
    for row in range(tree.topLevelItemCount()):
        item = tree.topLevelItem(row)
        if item is None:
            continue
        rect = tree.visualItemRect(item)
        if rect.isValid() and rect.top() < viewport_bottom < rect.bottom():
            partial.append(row)
    return partial


def partial_visible_table_rows(table: QTableWidget) -> list[int]:
    """Return row indexes that are visibly clipped at the viewport bottom."""
    viewport = table.viewport()
    if viewport is None:
        return []
    viewport_bottom = viewport.rect().bottom()
    partial: list[int] = []
    for row in range(table.rowCount()):
        top = table.rowViewportPosition(row)
        bottom = top + table.rowHeight(row)
        if top < viewport_bottom < bottom:
            partial.append(row)
    return partial


def set_tree_cell(tree: QTreeWidget, item: Any, column: int, text: str) -> None:
    """Set a tree cell through its widget when the column has an editor."""
    widget = tree.itemWidget(item, column)
    if isinstance(widget, QComboBox):
        widget.setCurrentText(text)
    else:
        item.setText(column, text)


def apply_review_choices(
    dialog: DataInterpretationPreviewDialog,
) -> dict[str, Any]:
    """Apply the review choices used by the Data Interpretation replay."""
    metadata_item = dialog.file_tree.topLevelItem(0)
    if metadata_item is not None:
        metadata_item.setText(1, "S01")
        metadata_item.setText(2, "session-01")
        metadata_item.setText(3, "motor-imagery")

    app = QApplication.instance()
    if app is not None:
        show_dialog_step(dialog, "Match Labels", app)
    pairing_selector = getattr(dialog, "_eeg_label_widgets", {}).get(
        "sub-01_task-mi_run-2_raw.fif"
    )
    if not isinstance(pairing_selector, QComboBox):
        selectors = list(getattr(dialog, "_eeg_label_widgets", {}).values())
        pairing_selector = selectors[-1] if selectors else None
    if isinstance(pairing_selector, QComboBox):
        label_path = next(
            (
                p
                for p in dialog.scan_result.get("label_carriers", [])
                if Path(p).name == "events.tsv"
            ),
            None,
        )
        desired_index = pairing_selector.findData(label_path) if label_path else -1
        if desired_index < 0:
            desired_index = 1 if pairing_selector.count() > 1 else 0
        pairing_selector.setCurrentIndex(desired_index)

    for selector_name, value in (
        ("rule_label_field_combo", "trial_type"),
        ("rule_use_as_combo", "class cue labels"),
    ):
        selector = getattr(dialog, selector_name, None)
        if isinstance(selector, QComboBox):
            index = selector.findData(value)
            if index >= 0:
                selector.setCurrentIndex(index)

    value_editor = getattr(dialog, "event_value_editor", None)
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
    dialog_result = dialog.get_result()
    choices = dialog_result.get("choices", {})
    if not isinstance(choices, dict):
        return {}
    selected_eeg_files = dialog.preview.get("selected_eeg_files")
    if isinstance(selected_eeg_files, list) and selected_eeg_files:
        choices["selected_eeg_files"] = [
            str(path) for path in selected_eeg_files if str(path).strip()
        ]
    return choices


def source_event_field_matches(item: QTreeWidgetItem, source_field: str) -> bool:
    """Match a source event field after the UI has humanized its visible label."""
    tooltip_match = item.toolTip(0) == f"Source event field: {source_field}"
    legacy_visible_match = item.text(0) == source_field
    return tooltip_match or legacy_visible_match


def show_dialog_step(
    dialog: DataInterpretationPreviewDialog,
    step_title: str,
    app: Any,
) -> None:
    """Show one wizard step before screenshot or geometry capture."""
    step_titles = getattr(dialog, "_step_titles", [])
    if step_title in step_titles:
        dialog._go_to_step(step_titles.index(step_title))
    process_events = getattr(app, "processEvents", None)
    if callable(process_events):
        process_events()
        return
    qt_app = QApplication.instance()
    if qt_app is not None:
        qt_app.processEvents()


def tree_state_for_step(
    dialog: DataInterpretationPreviewDialog,
    step_title: str,
    tree: QTreeWidget,
    app: QApplication,
) -> dict[str, Any]:
    """Capture geometry for the tree while its wizard panel is visible."""
    show_dialog_step(dialog, step_title, app)
    dialog._fit_all_tree_columns_to_viewport()
    app.processEvents()
    return tree_state(tree)


def pairing_rows_state_for_step(
    dialog: DataInterpretationPreviewDialog,
    step_title: str,
    app: Any,
) -> dict[str, Any]:
    """Capture the user-facing pairing grid while its wizard step is visible."""
    show_dialog_step(dialog, step_title, app)
    process_events = getattr(app, "processEvents", None)
    if callable(process_events):
        process_events()
    else:
        qt_app = QApplication.instance()
        if qt_app is not None:
            qt_app.processEvents()
    return pairing_rows_state(dialog)


def wizard_tables(
    dialog: DataInterpretationPreviewDialog, app: QApplication
) -> dict[str, Any]:
    """Measure each wizard table and return to the captured step."""
    current_step = dialog._step_titles[dialog.step_stack.currentIndex()]
    try:
        return {
            "metadata": tree_state_for_step(
                dialog, "Review Metadata", dialog.file_tree, app
            ),
            "file_pairing": pairing_rows_state_for_step(dialog, "Match Labels", app),
            "events": tree_state_for_step(
                dialog, "Match Labels", dialog.event_tree, app
            ),
        }
    finally:
        show_dialog_step(dialog, current_step, app)
