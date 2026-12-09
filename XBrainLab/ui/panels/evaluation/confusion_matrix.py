"""Confusion matrix widget for displaying classification results."""

from textwrap import fill

import matplotlib.pyplot as plt
import numpy as np
from matplotlib.figure import Figure
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QLabel, QWidget

from XBrainLab.backend.application import EvaluationRenderData
from XBrainLab.backend.evaluation.metrics import calculate_confusion
from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.styles.theme import Theme

from .chart_canvas import (
    EvaluationChartCanvas,
    add_chart_placeholder,
    clear_chart_layout,
)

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
        figure = Figure(figsize=(5, 4), dpi=100)
        self.plot_layout, canvas = add_chart_placeholder(
            self, figure, "Select a group to view Confusion Matrix"
        )
        self.fig: Figure | None = figure
        self.canvas: EvaluationChartCanvas | None = canvas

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
            self.cleanup()

            if data is None:
                self._show_message("No Data Available")
                return

            self.fig = self._build_figure(
                data,
                show_percentage=show_percentage,
            )

            Theme.apply_matplotlib_dark_theme(self.fig)
            self.canvas = EvaluationChartCanvas(self.fig)
            self.plot_layout.addWidget(self.canvas)
            self.fit_plot_to_canvas()

        except Exception as e:
            logger.error("Error plotting matrix: %s", e, exc_info=True)
            self._show_message(CONFUSION_MATRIX_LOAD_FAILED_TEXT, color=Theme.ERROR)

    @staticmethod
    def _build_figure(
        data: EvaluationRenderData,
        *,
        show_percentage: bool,
    ) -> Figure:
        if not isinstance(data, EvaluationRenderData):
            raise TypeError("data must be detached EvaluationRenderData")
        confusion = calculate_confusion(data.outputs, data.labels)
        class_count = confusion.shape[0]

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

    def fit_plot_to_canvas(self) -> None:
        """Recompute plot margins for the canvas' current on-screen width."""
        if self.fig is None or self.canvas is None:
            return
        self.plot_layout.activate()
        self.canvas.fit_layout()

    def cleanup(self) -> None:
        """Synchronously quiesce Qt canvases before their parent is destroyed."""
        clear_chart_layout(self.plot_layout)
        self.canvas = None
        if self.fig is not None:
            plt.close(self.fig)
            self.fig = None

    def closeEvent(self, event):  # noqa: N802
        self.cleanup()
        super().closeEvent(event)
