"""Bar chart widget for per-class precision, recall, and F1-score visualization."""

from contextlib import suppress
from textwrap import fill
from typing import Any

import matplotlib.pyplot as plt
import numpy as np
from matplotlib.figure import Figure
from PyQt6.QtWidgets import QWidget

from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.styles.theme import Theme

from .chart_canvas import (
    EvaluationChartCanvas,
    add_chart_placeholder,
    clear_chart_layout,
)


class MetricsBarChartWidget(QWidget):
    """Widget for rendering a grouped bar chart of classification metrics.

    Displays precision, recall, and F1-score per class using a
    matplotlib bar chart with dark-theme styling.

    Attributes:
        fig: Current ``matplotlib.figure.Figure`` instance.
        canvas: ``FigureCanvas`` embedding the figure into Qt.
        ax: The matplotlib ``Axes`` used for plotting.

    """

    def __init__(self, parent=None):
        """Initialize the metrics bar chart widget.

        Args:
            parent: Optional parent widget.

        """
        super().__init__(parent)
        self.init_ui()

    def init_ui(self):
        """Build the initial layout with a placeholder bar chart."""
        figure = Figure(figsize=(5, 4), dpi=100)
        self.plot_layout, canvas = add_chart_placeholder(
            self, figure, "No Data Available"
        )
        self.fig: Figure | None = figure
        self.canvas: EvaluationChartCanvas | None = canvas
        self.ax: Any = figure.axes[0]

    def update_plot(self, metrics, *, class_names: dict[int, str] | None = None):
        """Update the bar chart with metrics data.

        Args:
            metrics: Dictionary containing per-class metrics from EvalRecord.

        """
        try:
            if self.fig is None or self.canvas is None or self.ax is None:
                return
            self.ax.clear()

            if not metrics:
                self.ax.text(
                    0.5,
                    0.5,
                    "No Data Available",
                    color=Theme.TEXT_MUTED,
                    ha="center",
                    va="center",
                )
                self.ax.axis("off")
                self._draw_canvas_now()
                return

            # Extract data
            classes = [k for k in metrics if isinstance(k, int)]
            classes.sort()

            if not classes:
                self.ax.text(
                    0.5,
                    0.5,
                    "No Class Data",
                    color=Theme.TEXT_MUTED,
                    ha="center",
                    va="center",
                )
                self.ax.axis("off")
                self._draw_canvas_now()
                return

            precision = [metrics[c]["precision"] for c in classes]
            recall = [metrics[c]["recall"] for c in classes]
            f1 = [metrics[c]["f1-score"] for c in classes]

            x = np.arange(len(classes))
            width = 0.25

            # Plot Bars
            # Keep semantic colors for bars as they are data-representative
            # (Precision/Recall/F1)
            self.ax.bar(
                x - width,
                precision,
                width,
                label="Precision",
                color=Theme.CHART_SECONDARY,
            )
            self.ax.bar(x, recall, width, label="Recall", color=Theme.CHART_PRIMARY)
            self.ax.bar(
                x + width,
                f1,
                width,
                label="F1-Score",
                color=Theme.CHART_TERTIARY,
            )

            # Styling
            self.ax.set_ylabel("Score")
            self.ax.set_title("Per-Class Metrics")
            self.ax.set_xticks(x)
            labels = [
                fill(
                    (class_names or {}).get(class_index, f"Class {class_index}"),
                    width=12,
                    break_long_words=False,
                )
                for class_index in classes
            ]
            self.ax.set_xticklabels(labels)
            self.ax.set_ylim(0, 1.1)

            # Legend
            legend = self.ax.legend(
                facecolor=Theme.BACKGROUND_MID,
                edgecolor=Theme.TEXT_MUTED,
            )

            # Apply theme after labels and legend are created. Matplotlib creates
            # those text objects with black defaults if the theme is applied first.
            Theme.apply_matplotlib_dark_theme(self.fig, ax=self.ax)
            self.ax.tick_params(axis="x", colors=Theme.TEXT_PRIMARY)
            self.ax.tick_params(axis="y", colors=Theme.TEXT_PRIMARY)
            for text in legend.get_texts():
                text.set_color(Theme.TEXT_PRIMARY)

            # Grid
            self.ax.grid(
                True,
                axis="y",
                linestyle="--",
                alpha=0.3,
                color=Theme.TEXT_MUTED,
            )

            self._draw_canvas_now()

        except Exception as e:
            logger.error("Error plotting bar chart: %s", e, exc_info=True)

    def _draw_canvas_now(self) -> None:
        """Draw synchronously so parent teardown cannot outlive a queued callback."""
        if self.canvas is None:
            return
        with suppress(RuntimeError):
            self.canvas.fit_layout()

    def cleanup(self) -> None:
        """Synchronously quiesce Qt canvases before their parent is destroyed."""
        clear_chart_layout(self.plot_layout)
        self.canvas = None
        if self.fig is not None:
            plt.close(self.fig)
            self.fig = None
        self.ax = None

    def closeEvent(self, event):  # noqa: N802
        self.cleanup()
        super().closeEvent(event)
