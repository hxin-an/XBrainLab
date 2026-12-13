"""Render detached Preprocess signal publications with PyQtGraph."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np
from scipy.signal import welch

from XBrainLab.backend.application.preprocess_render import (
    PreprocessRenderPublication,
    PreprocessSignalState,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.panels.preprocess.preview_widget import (
    PREVIEW_RENDER_FAILED_MESSAGE,
)

if TYPE_CHECKING:
    from XBrainLab.ui.panels.preprocess.preview_widget import PreviewWidget


class PreprocessPlotter:
    """Draw immutable application publications without reading backend objects."""

    def __init__(self, widget: PreviewWidget) -> None:
        self.widget = widget
        self._is_plotting = False

    @staticmethod
    def _align_original_baseline_for_preview(
        original_microvolts: np.ndarray,
        current_microvolts: np.ndarray,
    ) -> np.ndarray:
        """Align the raw trace baseline for overlay without mutating signal data."""
        original_finite = original_microvolts[np.isfinite(original_microvolts)]
        current_finite = current_microvolts[np.isfinite(current_microvolts)]
        if original_finite.size == 0 or current_finite.size == 0:
            return original_microvolts
        return (
            original_microvolts
            - float(np.median(original_finite))
            + float(np.median(current_finite))
        )

    @staticmethod
    def _plot_psd(curve: Any, signal: np.ndarray, sampling_frequency: float) -> None:
        frequencies, power = welch(
            signal,
            fs=sampling_frequency,
            nperseg=min(len(signal), 1024),
        )
        curve.setData(
            frequencies,
            10 * np.log10(np.maximum(power, np.finfo(float).tiny)),
        )

    def plot_sample_data(
        self,
        publication: PreprocessRenderPublication | None,
    ) -> None:
        """Render one detached publication with a non-reentrant redraw guard."""
        if self._is_plotting:
            return
        self._is_plotting = True
        try:
            self._plot_sample_data_impl(publication)
        finally:
            self._is_plotting = False

    def _plot_sample_data_impl(
        self,
        publication: PreprocessRenderPublication | None,
    ) -> None:
        self.widget.clear_plot_data()
        if publication is None:
            return
        data = publication.data
        if data.state is not PreprocessSignalState.RAW or data.current is None:
            return

        try:
            current = data.current
            original = data.original
            channel_name = data.selected_channel_name or "EEG"
            current_microvolts = current.values_volts * 1e6
            original_microvolts = (
                original.values_volts * 1e6 if original is not None else None
            )

            if original is not None and original_microvolts is not None:
                original_preview_microvolts = self._align_original_baseline_for_preview(
                    original_microvolts,
                    current_microvolts,
                )
                self.widget.time_original_curve.setData(
                    original.time_seconds,
                    original_preview_microvolts,
                )
            self.widget.time_current_curve.setData(
                current.time_seconds,
                current_microvolts,
            )
            self.widget.plot_time.setTitle(f"{channel_name} (Time)")
            plot_item: Any = self.widget.plot_time.getPlotItem()
            plot_item.setXRange(
                float(current.time_seconds[0]),
                float(current.time_seconds[-1]),
                padding=0,
            )

            y_scale = self.widget.yscale_spin.value()
            if y_scale > 0:
                self.widget.plot_time.setYRange(-y_scale, y_scale)
            else:
                self.widget.plot_time.enableAutoRange(axis="y")

            self.widget.show_time_event_markers(
                [
                    (
                        event.onset_seconds,
                        event.label,
                        event.duration_seconds,
                    )
                    for event in data.events[: self.widget.MAX_EVENT_MARKERS]
                ]
            )

            if self.widget.plot_tabs.currentIndex() == 1:
                self.widget.plot_freq.setTitle("Calculating PSD...")
                if original is not None and original_microvolts is not None:
                    self._plot_psd(
                        self.widget.freq_original_curve,
                        original_microvolts,
                        original.sampling_frequency,
                    )
                self._plot_psd(
                    self.widget.freq_current_curve,
                    current_microvolts,
                    current.sampling_frequency,
                )
                self.widget.plot_freq.setTitle(f"{channel_name} (PSD)")
        except Exception as error:
            logger.error("Plotting failed: %s", error, exc_info=True)
            self.widget.show_unavailable_message(PREVIEW_RENDER_FAILED_MESSAGE)
