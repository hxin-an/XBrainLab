"""Bar chart widget for per-class precision, recall, and F1-score visualization."""

from contextlib import suppress
from textwrap import fill

import numpy as np

from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.styles.theme import Theme

from .chart_canvas import _EvaluationChart


class MetricsBarChartWidget(_EvaluationChart):
    """Render per-class metrics on a single reusable axis."""

    placeholder = "No Data Available"

    @property
    def ax(self):
        return self.fig.axes[0] if self.fig is not None else None

    def update_plot(self, metrics, *, class_names: dict[int, str] | None = None):
        """Update the bar chart with metrics data.

        Args:
            metrics: Dictionary containing per-class metrics from EvalRecord.

        """
        try:
            axis = self.ax
            if self.fig is None or self.canvas is None or axis is None:
                return
            axis.clear()
            classes = (
                sorted(k for k in metrics if isinstance(k, int)) if metrics else []
            )
            if not classes:
                axis.text(
                    0.5,
                    0.5,
                    "No Class Data" if metrics else self.placeholder,
                    color=Theme.TEXT_MUTED,
                    ha="center",
                    va="center",
                )
                axis.axis("off")
                self._draw_canvas_now()
                return

            precision = [metrics[c]["precision"] for c in classes]
            recall = [metrics[c]["recall"] for c in classes]
            f1 = [metrics[c]["f1-score"] for c in classes]

            x = np.arange(len(classes))
            width = 0.25

            axis.bar(
                x - width,
                precision,
                width,
                label="Precision",
                color=Theme.CHART_SECONDARY,
            )
            axis.bar(x, recall, width, label="Recall", color=Theme.CHART_PRIMARY)
            axis.bar(
                x + width,
                f1,
                width,
                label="F1-Score",
                color=Theme.CHART_TERTIARY,
            )

            # Styling
            axis.set_ylabel("Score")
            axis.set_title("Per-Class Metrics")
            axis.set_xticks(x)
            labels = [
                fill(
                    (class_names or {}).get(class_index, f"Class {class_index}"),
                    width=12,
                    break_long_words=False,
                )
                for class_index in classes
            ]
            axis.set_xticklabels(labels)
            axis.set_ylim(0, 1.1)

            # Legend
            legend = axis.legend(
                facecolor=Theme.BACKGROUND_MID,
                edgecolor=Theme.TEXT_MUTED,
            )

            # Apply theme after labels and legend are created. Matplotlib creates
            # those text objects with black defaults if the theme is applied first.
            Theme.apply_matplotlib_dark_theme(self.fig, ax=axis)
            axis.tick_params(axis="x", colors=Theme.TEXT_PRIMARY)
            axis.tick_params(axis="y", colors=Theme.TEXT_PRIMARY)
            for text in legend.get_texts():
                text.set_color(Theme.TEXT_PRIMARY)

            # Grid
            axis.grid(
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
