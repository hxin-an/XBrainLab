from dataclasses import replace

from XBrainLab.backend.application.saliency_render import (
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

    _visualizer = SaliencySpectrogramMapViz

    def _plot_options(
        self, publication: SaliencyRenderPublication, display_normalized: bool | None
    ) -> dict[str, object]:
        return {
            "preparation_cache": self._preparation_cache,
            "preparation_key": (
                publication.training_generation,
                replace(publication.request, normalize=False),
            ),
            "display_normalized": publication.data.normalized
            if display_normalized is None
            else bool(display_normalized),
        }

    def closeEvent(self, event):  # noqa: N802
        self._preparation_cache.clear()
        super().closeEvent(event)
