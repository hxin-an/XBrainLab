"""Confusion matrix widget for displaying classification results."""

from contextlib import suppress
from textwrap import fill
from typing import Any, cast

import matplotlib.pyplot as plt
import numpy as np
from matplotlib.figure import Figure
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFrame,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.application import EvaluationRenderData
from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.styles.theme import Theme

from .chart_canvas import EvaluationChartCanvas

CONFUSION_MATRIX_LOAD_FAILED_TEXT = (
    "Confusion matrix could not be displayed. "
    "Select another completed run or refresh Evaluation."
)


class ConfusionMatrixWidget(QWidget):
    """Widget for rendering a confusion matrix plot.

    Displays per-class classification performance using a color-coded
    matrix. Supports optional percentage display.

    Attributes:
        fig: Current ``matplotlib.figure.Figure`` instance.
        canvas: ``FigureCanvas`` embedding the figure into Qt.
        ax: The matplotlib ``Axes`` used for the initial placeholder.

    """

    def __init__(self, parent=None):
        """Initialize the confusion matrix widget.

        Args:
            parent: Optional parent widget.

        """
        super().__init__(parent)
        self.init_ui()

    def init_ui(self):
        """Build the initial layout with a placeholder plot."""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # Plot Area
        self.plot_container = QWidget()
        self.plot_layout = QVBoxLayout(self.plot_container)
        self.plot_layout.setContentsMargins(0, 0, 0, 0)

        # Initial Placeholder
        figure = Figure(figsize=(5, 4), dpi=100)
        canvas = EvaluationChartCanvas(figure)
        self.fig: Figure | None = figure
        self.canvas: EvaluationChartCanvas | None = canvas
        self.ax = figure.add_subplot(111)

        Theme.apply_matplotlib_dark_theme(self.fig, ax=self.ax)

        self.ax.text(
            0.5,
            0.5,
            "Select a group to view Confusion Matrix",
            color=Theme.TEXT_SECONDARY,
            ha="center",
            va="center",
        )
        self.ax.axis("off")

        self.plot_layout.addWidget(canvas)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.plot_container)
        layout.addWidget(scroll)

    def update_plot(
        self,
        data: EvaluationRenderData | None,
        show_percentage: bool = False,
    ):
        """Update the confusion matrix plot.

        Args:
            data: Detached Evaluation arrays and class labels.
            show_percentage: Whether to show percentage

        """
        try:
            self._clear_plot_widgets()
            self._close_current_figure()

            if data is None:
                self._show_message("No Data Available")
                return
            self._require_detached_data(data)

            self.fig = self._build_figure(
                data,
                show_percentage=show_percentage,
            )

            if self.fig:
                # Apply Dark Theme
                Theme.apply_matplotlib_dark_theme(self.fig)

                # Re-create canvas
                self.canvas = EvaluationChartCanvas(self.fig)
                self.plot_layout.addWidget(self.canvas)
                self.fit_plot_to_canvas()
            else:
                self._show_message("No data available for this plan.")

        except Exception as e:
            logger.error("Error plotting matrix: %s", e, exc_info=True)
            self._show_message(CONFUSION_MATRIX_LOAD_FAILED_TEXT, color=Theme.ERROR)

    @staticmethod
    def _require_detached_data(data: object) -> None:
        if not isinstance(data, EvaluationRenderData):
            raise TypeError("data must be detached EvaluationRenderData")

    @staticmethod
    def _build_figure(
        data: EvaluationRenderData,
        *,
        show_percentage: bool,
    ) -> Figure:
        outputs = np.asarray(data.outputs)
        labels = np.asarray(data.labels)
        class_count = outputs.shape[1]
        if class_count < 1:
            raise ValueError("Evaluation outputs contain no classes")
        integer_labels = labels.astype(np.int64)
        if not np.array_equal(labels, integer_labels) or np.any(integer_labels < 0):
            raise ValueError("Evaluation labels contain invalid class indices")
        if np.any(integer_labels >= class_count):
            raise ValueError("Evaluation labels exceed the model class count")
        predicted = outputs.argmax(axis=1)
        confusion = np.zeros((class_count, class_count), dtype=np.uint64)
        np.add.at(confusion, (integer_labels, predicted), 1)

        if show_percentage:
            row_sums = confusion.sum(axis=1, keepdims=True)
            plot_data = np.divide(
                confusion,
                row_sums,
                out=np.zeros_like(confusion, dtype=float),
                where=row_sums != 0,
            )
        else:
            plot_data = confusion

        figure = Figure(figsize=(6.4, 4.8), dpi=100)
        axis = figure.add_subplot(111)
        axis.set_title("Confusion matrix", color="#cccccc", pad=10)
        axis.set_xlabel("Predicted Label", labelpad=6, color="#cccccc")
        axis.set_ylabel("True Label", labelpad=6, color="#cccccc")
        image = axis.imshow(
            plot_data, cmap="magma", interpolation="nearest", aspect="auto"
        )
        threshold = (float(plot_data.max()) + float(plot_data.min())) / 2
        for row in range(class_count):
            for column in range(class_count):
                value = plot_data[row][column]
                axis.annotate(
                    f"{value:.1%}" if show_percentage else str(int(value)),
                    xy=(column, row),
                    horizontalalignment="center",
                    verticalalignment="center",
                    color="k" if value > threshold else "w",
                )
        colorbar = figure.colorbar(image)
        colorbar.ax.yaxis.set_tick_params(color="#cccccc")
        plt.setp(colorbar.ax.get_yticklabels(), color="#cccccc")
        class_names = [
            data.class_labels.get(index, f"Class {index}")
            for index in range(class_count)
        ]
        axis.set_xticks(
            range(class_count),
            [fill(name, width=10, break_long_words=False) for name in class_names],
            rotation=0,
            ha="center",
        )
        axis.set_yticks(
            range(class_count),
            [fill(name, width=18, break_long_words=False) for name in class_names],
            va="center",
        )
        axis.tick_params(axis="x", colors="#cccccc")
        axis.tick_params(axis="y", colors="#cccccc")
        for spine in axis.spines.values():
            spine.set_edgecolor("#444444")
        return figure

    def _show_message(self, message, color=Theme.TEXT_MUTED):
        """Display a centered text message in place of the plot.

        Args:
            message: The text to display.
            color: CSS color string for the message text.

        """
        lbl = QLabel(message)
        lbl.setStyleSheet(f"color: {color};")
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.plot_layout.addWidget(lbl)

    def _clear_plot_widgets(self) -> None:
        for i in reversed(range(self.plot_layout.count())):
            item = self.plot_layout.itemAt(i)
            if item:
                widget = item.widget()
                if widget:
                    if hasattr(widget, "_draw_pending"):
                        cast(Any, widget)._draw_pending = False
                    # Detaching a visible QTAgg canvas first can briefly make it
                    # a top-level widget and schedule one more native paint.
                    # Quiesce painting before changing ownership.
                    widget.setUpdatesEnabled(False)
                    widget.hide()
                    with suppress(RuntimeError):
                        widget.close()
                    widget.setParent(None)
                    widget.deleteLater()
        self.canvas = None

    def _close_current_figure(self) -> None:
        if self.fig is not None:
            plt.close(self.fig)
            self.fig = None

    def fit_plot_to_canvas(self) -> None:
        """Recompute plot margins for the canvas' current on-screen width."""
        if self.fig is None or self.canvas is None:
            return
        self.plot_layout.activate()
        self.canvas.fit_layout()

    def cleanup(self) -> None:
        """Synchronously quiesce Qt canvases before their parent is destroyed."""
        self._clear_plot_widgets()
        self._close_current_figure()

    def closeEvent(self, event):  # noqa: N802
        self.cleanup()
        super().closeEvent(event)
