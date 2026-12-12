from dataclasses import replace
from functools import partial

from XBrainLab.backend.application.saliency_render import (
    SaliencyRenderData,
    SaliencyRenderPublication,
)
from XBrainLab.backend.visualization.saliency_spectrogram_map import (
    SaliencySpectrogramMapViz,
    SaliencySpectrogramPreparationCache,
)

from .base_saliency_view import BaseSaliencyView


class SaliencySpectrogramWidget(BaseSaliencyView):
    """Widget for visualizing Saliency Spectrograms.
    Useful for time-frequency analysis of importance.
    """

    _scrollable_canvas = True

    def init_ui(self):
        self._preparation_cache = SaliencySpectrogramPreparationCache()
        super().init_ui()

    _plot_context = "saliency spectrogram"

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
            self._preparation_cache,
            (
                publication.training_generation,
                replace(publication.request, normalize=False),
            ),
            publication.data.normalized
            if display_normalized is None
            else bool(display_normalized),
            selected_label_key,
            display_mode,
        )

    @staticmethod
    def _render_plot(
        data: SaliencyRenderData,
        preparation_cache: SaliencySpectrogramPreparationCache,
        preparation_key: tuple[object, ...],
        display_normalized: bool,
        selected_label_key: object | None = None,
        display_mode: str = "all",
    ):
        visualizer = SaliencySpectrogramMapViz(data)
        return visualizer.get_plt(
            method=data.method,
            display_normalized=display_normalized,
            preparation_cache=preparation_cache,
            preparation_key=preparation_key,
            selected_label_key=selected_label_key,
            display_mode=display_mode,
        )

    def closeEvent(self, event):  # noqa: N802
        self._preparation_cache.clear()
        super().closeEvent(event)
