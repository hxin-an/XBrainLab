from PyQt6.QtCore import pyqtSignal

from XBrainLab.backend.visualization.saliency_map import SaliencyMapViz

from .base_saliency_view import BaseSaliencyView


class SaliencyMapWidget(BaseSaliencyView):
    """Widget for visualizing 2D Saliency Maps.
    Uses Matplotlib backend.
    """

    class_selected = pyqtSignal(object)
    _scrollable_canvas = True

    _plot_context = "saliency map"

    _visualizer = SaliencyMapViz

    def _install_canvas_interactions(self, canvas) -> None:
        super()._install_canvas_interactions(canvas)
        canvas.mpl_connect("button_release_event", self._on_tile_activated)

    def _on_tile_activated(self, event: object) -> None:
        axis = getattr(event, "inaxes", None)
        if getattr(event, "button", None) != 1 or axis is None:
            return
        key = getattr(axis, "_xbrainlab_class_key", None)
        if key is not None:
            self.class_selected.emit(key)
