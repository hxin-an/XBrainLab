from XBrainLab.backend.application.saliency_render import (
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

    _visualizer = SaliencyTopoMapViz

    def _plot_options(
        self, publication: SaliencyRenderPublication, display_normalized: bool | None
    ) -> dict[str, object] | None:
        positions = publication.data.channel_positions
        if positions is None or len(positions) == 0:
            self.show_warning(
                "Please Set Montage First\n(Go to Configuration -> Set Montage)"
            )
            return None
        return {}
