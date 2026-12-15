"""Scrolling and measured layout for evaluation charts."""

from contextlib import suppress
from math import ceil

import matplotlib.pyplot as plt
from matplotlib.figure import Figure
from PyQt6.QtCore import QPointF
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtWidgets import QApplication, QFrame, QScrollArea, QVBoxLayout, QWidget

from XBrainLab.ui.core.figure_canvas import OwnedDrawFigureCanvas
from XBrainLab.ui.styles.theme import Theme


class EvaluationChartCanvas(OwnedDrawFigureCanvas):
    """Keep full-sized text readable; the containing viewport handles overflow."""

    def wheelEvent(self, event):  # noqa: N802
        # Evaluation has no wheel zoom. The chart is nested inside a container;
        # Reuse its existing scroll area rather than Matplotlib's wheel handler.
        parent = self.parentWidget()
        while parent is not None and not isinstance(parent, QScrollArea):
            parent = parent.parentWidget()
        viewport = parent.viewport() if parent is not None else None
        if parent is None or viewport is None:
            event.ignore()
            return
        pixels = event.pixelDelta()
        if not pixels.isNull():
            # Qt's scrollbar wheel path may ignore pixel-only touchpad events.
            # Deltas already include the platform's natural-scroll direction.
            moved = False
            for bar, delta in (
                (parent.horizontalScrollBar(), pixels.x()),
                (parent.verticalScrollBar(), pixels.y()),
            ):
                if bar is None:
                    continue
                previous = bar.value()
                bar.setValue(previous - delta)
                moved = moved or bar.value() != previous
            event.setAccepted(moved)
            return
        forwarded = QWheelEvent(
            QPointF(viewport.mapFromGlobal(event.globalPosition().toPoint())),
            event.globalPosition(),
            event.pixelDelta(),
            event.angleDelta(),
            event.buttons(),
            event.modifiers(),
            event.phase(),
            event.inverted(),
            device=event.pointingDevice(),
        )
        QApplication.sendEvent(viewport, forwarded)
        event.setAccepted(forwarded.isAccepted())

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if not any(axis.axison for axis in self.figure.axes):
            return
        self.fit_layout()

    def fit_layout(self) -> None:
        """Measure rendered labels instead of reducing fonts at fixed widths."""
        axis = next((axis for axis in self.figure.axes if axis.axison), None)
        if axis is None:
            self.setMinimumSize(0, 0)
            with suppress(RuntimeError):
                self.draw()
            return
        renderer = self.get_renderer()
        scale = self.device_pixel_ratio
        x_boxes = [
            label.get_window_extent(renderer) for label in axis.get_xticklabels()
        ]
        y_boxes = [
            label.get_window_extent(renderer) for label in axis.get_yticklabels()
        ]
        left = max((box.width / scale for box in y_boxes), default=0) + 40
        bottom = max((box.height / scale for box in x_boxes), default=0) + 35
        matrix = bool(axis.images)
        cell_width = max((box.width / scale for box in x_boxes), default=0) + 8
        cell_height = max((box.height / scale for box in y_boxes), default=0) + 8
        right: float = 65 if matrix else 20
        plot_width = max(160, len(x_boxes) * cell_width)
        plot_height = max(120, len(y_boxes) * cell_height) if matrix else 180
        if matrix:
            left = right = max(left, right)
            plot_width = plot_height = max(280, plot_width, plot_height)
        self.setMinimumSize(
            ceil(left + plot_width + right), ceil(bottom + plot_height + 35)
        )
        width, height = self.width(), self.height()
        available_width = max(1, width - left - right)
        available_height = max(1, height - bottom - 35)
        if matrix:
            side = min(available_width, available_height)
            left += (available_width - side) / 2
            bottom += (available_height - side) / 2
            available_width = available_height = side
        axis.set_position(
            (
                left / width,
                bottom / height,
                available_width / width,
                available_height / height,
            )
        )
        if matrix and len(self.figure.axes) > 1:
            bounds = axis.get_position()
            self.figure.axes[1].set_position(
                (bounds.x1 + 18 / width, bounds.y0, 16 / width, bounds.height)
            )
        if hasattr(self, "_draw_pending"):
            self._draw_pending = False
        with suppress(RuntimeError):
            self.draw()


class _EvaluationChart(QWidget):
    """Own the scroll area, the current figure and its pending Qt draws."""

    placeholder: str

    def __init__(self, parent=None):
        super().__init__(parent)
        figure = Figure(figsize=(5, 4), dpi=100)
        container = QWidget()
        plot_layout = QVBoxLayout(container)
        plot_layout.setContentsMargins(0, 0, 0, 0)
        canvas = EvaluationChartCanvas(figure)
        axis = figure.add_subplot(111)
        Theme.apply_matplotlib_dark_theme(figure, ax=axis)
        axis.text(
            0.5,
            0.5,
            self.placeholder,
            color=Theme.TEXT_SECONDARY,
            ha="center",
            va="center",
        )
        axis.axis("off")
        plot_layout.addWidget(canvas)

        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(container)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(scroll)
        self.plot_layout = plot_layout
        self.fig: Figure | None = figure
        self.canvas: EvaluationChartCanvas | None = canvas

    def cleanup(self) -> None:
        """Stop painting before closing or replacing the figure."""
        _clear_chart_layout(self.plot_layout)
        self.canvas = None
        if self.fig is not None:
            plt.close(self.fig)
            self.fig = None

    def closeEvent(self, event):  # noqa: N802
        self.cleanup()
        super().closeEvent(event)


def _clear_chart_layout(layout: QVBoxLayout) -> None:
    """Quiesce painting before a detached canvas can appear as a native window."""
    while layout.count():
        item = layout.takeAt(layout.count() - 1)
        if item is None:
            break
        widget = item.widget()
        if widget is None:
            continue
        if isinstance(widget, EvaluationChartCanvas):
            widget.cancel_pending_draw()
        widget.setUpdatesEnabled(False)
        widget.hide()
        with suppress(RuntimeError):
            widget.close()
        widget.setParent(None)
        widget.deleteLater()
