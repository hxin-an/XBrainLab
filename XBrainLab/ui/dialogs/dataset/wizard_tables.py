"""Shared import table palette and column sizing."""

from __future__ import annotations

from collections.abc import Sequence

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QComboBox, QHeaderView, QTreeWidget

from XBrainLab.ui.styles.theme import Theme
from XBrainLab.ui.table_sizing import scaled_column_widths


def configure_tree(
    tree: QTreeWidget, roles: Sequence[tuple[QComboBox, str, str]] | None = None
) -> None:
    tree.setTextElideMode(Qt.TextElideMode.ElideRight)
    tree.setWordWrap(False)
    tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    tree.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    _apply_tree_palette(tree)
    header = tree.header()
    if header is None:
        return
    header.setMinimumSectionSize(56)
    header.setDefaultAlignment(
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
    )
    header.setStretchLastSection(False)
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    fit_columns(tree, roles)


def fit_columns(
    tree: QTreeWidget, roles: Sequence[tuple[QComboBox, str, str]] | None = None
) -> None:
    widths = (260, 110, 120, 150, 70) if roles is None else (220, 150, 420)
    viewport = tree.viewport()
    if viewport is None:
        return
    header = tree.header()
    min_width = header.minimumSectionSize() if header is not None else 56
    scaled = scaled_column_widths(
        widths,
        viewport.width(),
        min_width=min_width,
    )
    if roles:
        # Only the final event column contains embedded selectors. Reserve
        # their current captions, borrowing from the widest column first.
        needed = max(
            widget.fontMetrics().horizontalAdvance(widget.currentText()) + 42
            for widget, _, _ in roles
        )
        if scaled[2] < needed <= viewport.width() - 2 * min_width:
            deficit = needed - scaled[2]
            for index in sorted((0, 1), key=scaled.__getitem__, reverse=True):
                shrink = min(scaled[index] - min_width, deficit)
                scaled[index] -= shrink
                deficit -= shrink
            scaled[2] = needed
    for column, width in enumerate(scaled):
        tree.setColumnWidth(column, width)
    scrollbar = tree.horizontalScrollBar()
    if scrollbar is not None:
        scrollbar.setRange(0, 0)


def fit_compact_height(
    tree: QTreeWidget,
    *,
    min_height: int,
    row_height_extra: int = 0,
) -> None:
    tree.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    row_count = max(1, tree.topLevelItemCount())
    heights = (tree.sizeHintForRow(i) for i in range(row_count))
    row_height = max((h for h in heights if h > 0), default=23) + row_height_extra
    header = tree.header()
    header_height = header.height() if header is not None else 28
    frame_padding = tree.frameWidth() * 2
    target_height = header_height + (row_count * row_height) + frame_padding + 4
    tree.setFixedHeight(max(target_height, min_height))


def _apply_tree_palette(tree: QTreeWidget) -> None:
    palette = tree.palette()
    base = QColor("#202020")
    palette.setColor(QPalette.ColorRole.Base, base)
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#242424"))
    palette.setColor(QPalette.ColorRole.Window, base)
    palette.setColor(QPalette.ColorRole.Button, base)
    palette.setColor(QPalette.ColorRole.Text, QColor(Theme.TEXT_MUTED))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(Theme.TABLE_SELECTION))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(Theme.TEXT_MUTED))
    tree.setPalette(palette)
    viewport = tree.viewport()
    if viewport is not None:
        viewport.setPalette(palette)
        viewport.setAutoFillBackground(True)
