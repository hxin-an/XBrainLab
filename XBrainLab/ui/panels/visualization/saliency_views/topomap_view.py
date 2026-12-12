from functools import partial

from XBrainLab.backend.application.saliency_render import (
    SaliencyRenderData,
    SaliencyRenderPublication,
)
from XBrainLab.backend.visualization.saliency_topomap import SaliencyTopoMapViz
from XBrainLab.ui.styles.theme import Theme

from .base_saliency_view import BaseSaliencyView


class SaliencyTopographicMapWidget(BaseSaliencyView):
    """Widget for visualizing Topographic Saliency Maps.
    Requires channel locations (montage) to be set.
    """

    def show_warning(self, msg):
        """Show a warning message (yellow/orange)."""
        self._cancel_pending_render()
        if self.canvas is not None:
            self.canvas.hide()
        self.error_label.setText(msg)
        self.error_label.setStyleSheet(
            f"color: {Theme.WARNING}; font-size: 16px; font-weight: bold;",
        )
        self.error_label.show()

    _plot_context = "topographic saliency map"

    def _figure_task(
        self,
        publication: SaliencyRenderPublication,
        absolute,
        selected_label_key,
        display_mode,
        display_normalized,
    ):
        positions = publication.data.channel_positions
        if positions is None or len(positions) == 0:
            self.show_warning(
                "Please Set Montage First\n(Go to Configuration -> Set Montage)"
            )
            return None
        return partial(
            self._render_plot,
            publication.data,
            absolute,
            selected_label_key,
            display_mode,
        )

    @staticmethod
    def _render_plot(
        data: SaliencyRenderData,
        absolute: bool,
        selected_label_key: object | None = None,
        display_mode: str = "all",
    ):
        visualizer = SaliencyTopoMapViz(data)
        return visualizer.get_plt(
            method=data.method,
            absolute=absolute,
            selected_label_key=selected_label_key,
            display_mode=display_mode,
        )
