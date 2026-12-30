"""Aggregate information panel displaying dataset summary statistics."""

from collections.abc import Callable, Mapping, Sequence

from PyQt6.QtCore import QEvent, QRect, Qt
from PyQt6.QtGui import QShowEvent
from PyQt6.QtWidgets import (
    QAbstractScrollArea,
    QFrame,
    QGroupBox,
    QHeaderView,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.status import show_status_message
from XBrainLab.ui.styles.stylesheets import Stylesheets
from XBrainLab.ui.styles.theme import Theme

INFO_ROW_MIN_HEIGHT = 22
INFO_ROW_VERTICAL_PADDING = 8
INFO_TABLE_FRAME_BUFFER = 6
INFO_GROUP_VERTICAL_BUFFER = 42
INFO_KEY_COLUMN_PADDING = 16
INFO_VALUE_COLUMN_PADDING = 16
INFO_PANEL_MIN_WIDTH = 200

_SUMMARY_KEYS = (
    "Type",
    "EEG files",
    "Subjects",
    "Sessions",
    "EEG epochs",
    "EEG events",
    "Channels",
    "Sampling rate",
    "EEG epoch start",
    "EEG epoch duration",
    "High-pass filter",
    "Low-pass filter",
    "Training classes",
)

_SUMMARY_LABELS = {
    "EEG epochs": "Epochs",
    "EEG events": "Events",
    "EEG epoch start": "Epoch start",
    "EEG epoch duration": "Epoch length",
    "Sampling rate": "Sample rate",
    "High-pass filter": "High pass",
    "Low-pass filter": "Low pass",
    "Training classes": "Classes",
}


class SidebarScrollArea(QScrollArea):
    """Single responsive scroll owner for an action-bearing sidebar."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("SidebarScrollArea")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setSizeAdjustPolicy(
            QAbstractScrollArea.SizeAdjustPolicy.AdjustIgnored,
        )
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        viewport = self.viewport()
        if viewport is not None:
            viewport.setStyleSheet(
                f"background-color: {Theme.BACKGROUND_MID}; border: none;",
            )

        self.content = QWidget(self)
        self.content.setObjectName("SidebarScrollContent")
        self.content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.content.setStyleSheet(
            f"background-color: {Theme.BACKGROUND_MID}; border: none;",
        )
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(10, 20, 10, 20)
        self.setWidget(self.content)
        self._fit_content_to_viewport()

    def add_separator(self) -> None:
        """Separate the summary from the sidebar controls."""
        layout = self.content_layout
        layout.addSpacing(10)
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        line.setStyleSheet(Stylesheets.SEPARATOR_HORIZONTAL)
        line.setFixedHeight(1)
        layout.addWidget(line)
        layout.addSpacing(10)

    def resizeEvent(self, event) -> None:  # noqa: N802
        """Keep the single sidebar surface at the live viewport width."""
        super().resizeEvent(event)
        self._fit_content_to_viewport()

    def _fit_content_to_viewport(self) -> None:
        """Ignore native child width hints that would create hidden overflow."""
        if not hasattr(self, "content"):
            return
        viewport = self.viewport()
        if viewport is None or viewport.width() <= 0:
            return
        target_width = viewport.width()
        if (
            self.content.minimumWidth() != target_width
            or self.content.maximumWidth() != target_width
        ):
            self.content.setFixedWidth(target_width)


class AggregateInfoPanel(QGroupBox):
    """A grouped information panel displaying aggregate dataset statistics.

    Shows key dataset metrics (type, subjects, channels, sample rate, etc.)
    in a two-column table format. Auto-registers with ``InfoPanelService``
    when available on the parent widget.

    Attributes:
        table: QTableWidget displaying key-value data rows.
        row_map: Dictionary mapping metric names to table row indices.

    """

    def __init__(self, parent=None):
        """Initialize the aggregate info panel.

        Args:
            parent: Optional parent widget. If the parent has an
                ``info_service`` attribute, the panel auto-registers.

        """
        super().__init__("Data Summary", parent)
        self._has_data = False
        self._refreshing_metrics = False
        self.init_ui()

        # Auto-register with InfoPanelService if available
        if parent and hasattr(parent, "info_service"):
            parent.info_service.register(self)

    def init_ui(self):
        """Build the table layout with predefined metric rows."""
        # Main Layout for the GroupBox
        main_layout = QVBoxLayout(self)
        main_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        main_layout.setContentsMargins(0, 8, 0, 0)  # Space for title

        # Use QTableWidget to match TrainingPanel's Configuration Summary
        self.table = QTableWidget()
        self.table.setColumnCount(2)
        v_header = self.table.verticalHeader()
        if v_header is not None:
            v_header.setVisible(False)
        h_header = self.table.horizontalHeader()
        if h_header is not None:
            h_header.setVisible(False)
            h_header.setMinimumSectionSize(20)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setWordWrap(True)
        # Native fonts can make a single token wider than the fixed sidebar.
        # Elide that exceptional token instead of silently clipping it; every
        # cell keeps the complete value in its tooltip.
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
        )
        self.table.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
        )

        self.table.setStyleSheet(
            f"""
            QTableWidget {{
                background-color: {Theme.BACKGROUND_MID};
                border: 1px solid #3e3e42;
                border-radius: 4px;
                color: {Theme.TEXT_MUTED};
            }}
            QTableWidget::item {{
                padding: 4px 2px;
                border: none;
            }}
            """,
        )

        header = self.table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)

        self.table.setRowCount(len(_SUMMARY_KEYS))
        self.row_map = {}

        for i, key in enumerate(_SUMMARY_KEYS):
            label = _SUMMARY_LABELS.get(key, key)
            # Key Item
            key_item = QTableWidgetItem(label)
            key_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            key_item.setToolTip(label)
            self.table.setItem(i, 0, key_item)

            # Value Item
            val_item = QTableWidgetItem("-")
            val_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            val_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
            self.table.setItem(i, 1, val_item)

            self.row_map[key] = i

        main_layout.addWidget(self.table)

        v_header = self.table.verticalHeader()
        if v_header is not None:
            v_header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self._refresh_table_metrics()

        self.setMinimumWidth(INFO_PANEL_MIN_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.table.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )

        # Apply GroupBox Style
        self.setStyleSheet(Stylesheets.GROUP_BOX_MINIMAL)
        self.render_summary({})

    def changeEvent(self, event: QEvent | None) -> None:  # noqa: N802
        """Keep metric labels readable after font or DPI-related changes."""
        super().changeEvent(event)
        if (
            event is not None
            and event.type()
            in {
                QEvent.Type.FontChange,
                QEvent.Type.ApplicationFontChange,
            }
            and hasattr(self, "table")
        ):
            self._refresh_table_metrics()

    def showEvent(self, event: QShowEvent | None) -> None:  # noqa: N802
        """Restore deterministic column geometry when a hidden page returns."""
        super().showEvent(event)
        self._refresh_table_metrics()

    def resizeEvent(self, event) -> None:  # noqa: N802
        """Refit columns and wrapped rows to the settled sidebar viewport."""
        super().resizeEvent(event)
        if hasattr(self, "table"):
            self._refresh_table_metrics()

    @property
    def has_data(self) -> bool:
        """Return whether this presentation currently contains dataset metrics."""
        return self._has_data

    def _refresh_table_metrics(self) -> None:
        """Keep the accepted fixed 13-row summary readable at the active font."""
        if self._refreshing_metrics:
            return
        self._refreshing_metrics = True
        try:
            key_texts = self._column_texts(0)
            value_texts = self._column_texts(1)
            viewport = self.table.viewport()
            available_width = viewport.width() if viewport is not None else 0
            if available_width <= 0:
                available_width = max(
                    self.table.contentsRect().width() - (self.table.frameWidth() * 2),
                    1,
                )

            key_width, value_width = self._responsive_column_widths(
                available_width,
                key_texts,
                value_texts,
            )
            horizontal_header = self.table.horizontalHeader()
            if horizontal_header is not None:
                horizontal_header.setSectionResizeMode(
                    0,
                    QHeaderView.ResizeMode.Fixed,
                )
                horizontal_header.setSectionResizeMode(
                    1,
                    QHeaderView.ResizeMode.Fixed,
                )
            self.table.setColumnWidth(0, key_width)
            self.table.setColumnWidth(1, value_width)

            row_heights = self._wrapped_row_heights((key_width, value_width))
            vertical_header = self.table.verticalHeader()
            if vertical_header is not None:
                vertical_header.setMinimumSectionSize(INFO_ROW_MIN_HEIGHT)
                for row, row_height in enumerate(row_heights):
                    vertical_header.resizeSection(row, row_height)

            rendered_rows_height = (
                vertical_header.length()
                if vertical_header is not None
                else sum(row_heights)
            )
            total_height = rendered_rows_height + max(
                INFO_TABLE_FRAME_BUFFER,
                self.table.frameWidth() * 2,
            )
            self.table.setFixedHeight(total_height)
            self.setFixedHeight(total_height + INFO_GROUP_VERTICAL_BUFFER)
            self.table.updateGeometries()
            self.table.updateGeometry()
            self.updateGeometry()
        finally:
            self._refreshing_metrics = False

    def _column_texts(self, column: int) -> list[str]:
        return [
            item.text()
            for row in range(self.table.rowCount())
            if not self.table.isRowHidden(row)
            and (item := self.table.item(row, column)) is not None
        ]

    def _responsive_column_widths(
        self,
        available_width: int,
        key_texts: Sequence[str],
        value_texts: Sequence[str],
    ) -> tuple[int, int]:
        """Allocate the viewport using the active font's real text metrics."""
        metrics = self.table.fontMetrics()
        key_desired = (
            max(
                (metrics.horizontalAdvance(text) for text in key_texts),
                default=0,
            )
            + INFO_KEY_COLUMN_PADDING
        )
        value_desired = (
            max(
                (metrics.horizontalAdvance(text) for text in value_texts),
                default=0,
            )
            + INFO_VALUE_COLUMN_PADDING
        )
        key_floor = self._minimum_wrapped_text_width(
            key_texts,
            INFO_KEY_COLUMN_PADDING,
        )
        value_floor = self._minimum_wrapped_text_width(
            value_texts,
            INFO_VALUE_COLUMN_PADDING,
        )

        if key_desired + value_desired <= available_width:
            return key_desired, available_width - key_desired
        if key_floor + value_floor <= available_width:
            value_width = min(
                value_desired,
                max(value_floor, available_width - key_floor),
            )
            return available_width - value_width, value_width

        floor_total = max(key_floor + value_floor, 1)
        value_width = max(
            1,
            min(
                available_width - 1,
                round(available_width * value_floor / floor_total),
            ),
        )
        return available_width - value_width, value_width

    def _minimum_wrapped_text_width(
        self,
        texts: Sequence[str],
        padding: int,
    ) -> int:
        metrics = self.table.fontMetrics()
        tokens = [token for text in texts for token in text.split()]
        return (
            max(
                (metrics.horizontalAdvance(token) for token in tokens),
                default=0,
            )
            + padding
        )

    def _wrapped_row_heights(self, column_widths: tuple[int, int]) -> list[int]:
        metrics = self.table.fontMetrics()
        wrap_flags = (
            int(Qt.AlignmentFlag.AlignLeft)
            | int(Qt.AlignmentFlag.AlignTop)
            | int(Qt.TextFlag.TextWordWrap)
        )
        heights: list[int] = []
        for row in range(self.table.rowCount()):
            text_height = metrics.height()
            for column, column_width in enumerate(column_widths):
                item = self.table.item(row, column)
                if item is None:
                    continue
                text_rect = metrics.boundingRect(
                    QRect(0, 0, max(column_width - 8, 1), 10_000),
                    wrap_flags,
                    item.text(),
                )
                text_height = max(text_height, text_rect.height())
            heights.append(
                max(
                    INFO_ROW_MIN_HEIGHT,
                    text_height + INFO_ROW_VERTICAL_PADDING,
                )
            )
        return heights

    def render_summary(self, values: Mapping[str, str | None]) -> None:
        """Show the same detached values on every sidebar, including an empty table."""
        for key, row in self.row_map.items():
            item = self.table.item(row, 1)
            value = values.get(key) or "-"
            if item is not None:
                if item.text() != value:
                    item.setText(value)
                if item.toolTip() != value:
                    item.setToolTip(value)
        self._has_data = any(values.values())
        self._refresh_table_metrics()


class PanelSidebar(QWidget):
    """Shared scrolling summary and status delivery for workflow controls."""

    def __init__(self, panel, parent=None):
        super().__init__(parent)
        self.panel = panel
        self.application_runtime = getattr(panel, "application_runtime", None)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedWidth(260)
        self.setObjectName("RightPanel")
        self.setStyleSheet(Stylesheets.SIDEBAR_CONTAINER)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.scroll_area = SidebarScrollArea(self)
        layout.addWidget(self.scroll_area)
        self.info_panel = AggregateInfoPanel(self.main_window)
        self.scroll_area.content_layout.addWidget(self.info_panel)

    @property
    def main_window(self):
        return self.panel.main_window

    def _show_status(self, message: str) -> None:
        show_status_message(self.panel, message)


def sidebar_group(
    title: str, *, primary: bool = False
) -> tuple[QGroupBox, QVBoxLayout]:
    group = QGroupBox(title)
    group.setStyleSheet(Stylesheets.GROUP_BOX_MINIMAL)
    if primary:
        group.setMinimumHeight(Stylesheets.SIDEBAR_PRIMARY_GROUP_MIN_HEIGHT)
    layout = QVBoxLayout(group)
    layout.setContentsMargins(0, 10, 0, 0)
    layout.setAlignment(Qt.AlignmentFlag.AlignTop)
    return group, layout


def add_sidebar_button(
    layout: QVBoxLayout,
    label: str,
    action: Callable,
    style: str = Stylesheets.SIDEBAR_BTN,
) -> QPushButton:
    button = QPushButton(label)
    button.setStyleSheet(style)
    button.clicked.connect(action)
    layout.addWidget(button)
    return button
