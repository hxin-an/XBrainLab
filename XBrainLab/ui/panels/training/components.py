"""Reusable metric-tab component for training loss and accuracy plots."""

from contextlib import suppress
from typing import Any

import matplotlib.pyplot as plt
from matplotlib.figure import Figure
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

from XBrainLab.ui.core.figure_canvas import OwnedDrawFigureCanvas
from XBrainLab.ui.styles.theme import Theme


class MetricTab(QWidget):
    """A tab component containing a Matplotlib plot for a specific training metric.
    Updates dynamically with epoch data.
    """

    def __init__(self, metric_name, color=Theme.ACCENT_SUCCESS, parent=None):
        """Initialize the metric tab.

        Args:
            metric_name: Display name of the metric (e.g., ``'Accuracy'``,
                ``'Loss'``).
            color: Matplotlib-compatible color string for the train curve.

        """
        super().__init__(parent)
        self.metric_name = metric_name
        self.color = color
        self.init_ui()

    def init_ui(self):
        """Build the layout with a matplotlib figure and empty axes."""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 10, 0, 0)

        self.empty_state_label = QLabel(
            "Training metrics will appear after the first training epoch.",
            self,
        )
        self.empty_state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state_label.setWordWrap(True)
        self.empty_state_label.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self.empty_state_label.setStyleSheet(
            f"color: {Theme.TEXT_MUTED}; background: transparent;"
        )
        layout.addWidget(self.empty_state_label, stretch=1)

        figure = Figure(figsize=(5, 3), dpi=100)
        self.fig: Figure | None = figure
        canvas = OwnedDrawFigureCanvas(figure)
        self.canvas: OwnedDrawFigureCanvas | None = canvas
        self.ax: Any = figure.add_subplot(111)

        self._style_axes()
        layout.addWidget(canvas, stretch=1)
        canvas.hide()

        self.epochs = []
        self.train_vals = []
        self.val_vals = []
        self.test_vals = []

    def set_series(self, epochs, train_vals, val_vals, test_vals=None):
        """Replace the full metric series and redraw once."""
        self.epochs = list(epochs)
        self.train_vals = list(train_vals)
        self.val_vals = list(val_vals)
        self.test_vals = list(test_vals or [])
        self._draw_series()

    def _draw_series(self) -> None:
        """Render the current metric series in one canvas pass."""
        if self.fig is None or self.canvas is None or self.ax is None:
            return
        self.ax.clear()

        # Final-only test scores belong to the last published training epochs.
        test_epochs = self.epochs[-len(self.test_vals) :]
        test_values = self.test_vals[-len(self.epochs) :]
        for label, epochs, values, marker, size, style, color in (
            ("Train", self.epochs, self.train_vals, "o", 4, "-", self.color),
            ("Val", self.epochs, self.val_vals, "o", 4, "--", Theme.TEXT_SECONDARY),
            ("Test", test_epochs, test_values, "D", 5, ":", Theme.ACCENT_PRIMARY),
        ):
            points = [
                (epoch, value)
                for epoch, value in zip(epochs, values, strict=False)
                if value is not None
            ]
            if points:
                xs, ys = zip(*points, strict=False)
                self.ax.plot(
                    xs,
                    ys,
                    marker=marker,
                    markersize=size,
                    linestyle=style,
                    color=color,
                    label=f"{label} {self.metric_name}",
                )

        self._set_empty_state_visible(not self.ax.lines)
        if self.ax.lines:
            self._style_axes(legend=True)
            self._draw_canvas_now()

    def _style_axes(self, *, legend: bool = False) -> None:
        if self.fig is None:
            return
        self.ax.set_title(f"{self.metric_name} vs Training Epoch")
        self.ax.set_xlabel("Training epoch")
        suffix = " (%)" if "Accuracy" in self.metric_name else ""
        self.ax.set_ylabel(self.metric_name + suffix)
        self.ax.grid(True, linestyle="--", alpha=0.3, color=Theme.TEXT_SECONDARY)
        if legend:
            self.ax.legend(facecolor=Theme.BACKGROUND_MID, edgecolor=Theme.TEXT_MUTED)
        Theme.apply_matplotlib_dark_theme(self.fig, ax=self.ax)
        self.fig.subplots_adjust(left=0.14, right=0.95, top=0.88, bottom=0.16)

    def _set_empty_state_visible(self, visible: bool) -> None:
        self.empty_state_label.setVisible(visible)
        if self.canvas is not None:
            self.canvas.setVisible(not visible)

    def _draw_canvas_now(self) -> None:
        """Draw without leaving a callback that can outlive the Qt canvas."""
        canvas = getattr(self, "canvas", None)
        if canvas is None:
            return
        with suppress(RuntimeError):
            canvas.draw()

    def clear(self, *, redraw: bool = True):
        """Clear the plot and reset accumulated data history."""
        if self.fig is None or self.canvas is None or self.ax is None:
            return
        self.ax.clear()
        self._style_axes()
        if redraw:
            self._draw_canvas_now()
        self.epochs = []
        self.train_vals = []
        self.val_vals = []
        self.test_vals = []
        self._set_empty_state_visible(True)

    def _release_canvas(self) -> None:
        canvas = getattr(self, "canvas", None)
        if canvas is None:
            return
        figure = getattr(canvas, "figure", None)
        cancel_pending_draw = getattr(canvas, "cancel_pending_draw", None)
        if callable(cancel_pending_draw):
            cancel_pending_draw()
        elif hasattr(canvas, "_draw_pending"):
            canvas._draw_pending = False
        layout = self.layout()
        if layout is not None:
            with suppress(RuntimeError):
                layout.removeWidget(canvas)
        with suppress(RuntimeError):
            canvas.setParent(None)
        with suppress(RuntimeError):
            canvas.close()
        if figure is not None and getattr(figure, "canvas", None) is canvas:
            figure.canvas = None
        canvas.figure = None
        with suppress(RuntimeError):
            canvas.deleteLater()
        self.canvas = None

    def _close_figure(self) -> None:
        fig = getattr(self, "fig", None)
        if fig is not None:
            plt.close(fig)
            self.fig = None

    def closeEvent(self, event):  # noqa: N802
        self._release_canvas()
        self._close_figure()
        super().closeEvent(event)
