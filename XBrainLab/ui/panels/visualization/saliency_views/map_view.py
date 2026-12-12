from functools import partial

from PyQt6.QtCore import pyqtSignal

from XBrainLab.backend.application.saliency_render import (
    SaliencyRenderData,
    SaliencyRenderPublication,
)
from XBrainLab.backend.visualization.saliency_map import SaliencyMapViz

from .base_saliency_view import BaseSaliencyView


class SaliencyMapWidget(BaseSaliencyView):
    """Widget for visualizing 2D Saliency Maps.
    Uses Matplotlib backend.
    """

    class_selected = pyqtSignal(object)
    _scrollable_canvas = True

    _plot_context = "saliency map"

    def _figure_task(
        self,
        publication: SaliencyRenderPublication,
        absolute,
        selected_label_key,
        display_mode,
        display_normalized,
    ):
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
        visualizer = SaliencyMapViz(data)
        return visualizer.get_plt(
            method=data.method,
            absolute=absolute,
            selected_label_key=selected_label_key,
            display_mode=display_mode,
        )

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
