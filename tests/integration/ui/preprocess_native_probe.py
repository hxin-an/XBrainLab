"""Isolated real GDF Time/PSD ownership checks. Never import in pytest collection."""

from __future__ import annotations

import hashlib
import os
import sys
import traceback
from pathlib import Path
from typing import Any

from scripts.dev.native_process_safety import disable_core_dumps

_NATIVE_PROCESS_SAFETY = disable_core_dumps()
if _NATIVE_PROCESS_SAFETY.core_dump_limit_supported is not (
    os.name == "posix"
) or _NATIVE_PROCESS_SAFETY.core_dumps_disabled is not (os.name == "posix"):
    raise RuntimeError("Unexpected core dump policy for Preprocess stress.")
if not __debug__:
    raise RuntimeError("The native probe requires assertions.")

from mne.io import BaseRaw
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import QApplication

from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.preprocess_render import (
    PreprocessRenderPublisher,
    PreprocessRenderRequest,
)
from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.application.view_publication import (
    ApplicationViewPublication,
)
from XBrainLab.backend.load_data.raw_data_loader import load_gdf_file
from XBrainLab.ui.panels.preprocess.plotters.preprocess_plotter import (
    PreprocessPlotter,
)
from XBrainLab.ui.panels.preprocess.preview_widget import PreviewWidget

DEFAULT_FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "data" / "A01T.gdf"


class _RealDataProjection:
    """Expose real fixture objects only to the application publisher under test."""

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def get_preprocessed_data_list(self) -> list[Any]:
        return [self._raw]

    def get_loaded_data_list(self) -> list[Any]:
        return [self._raw]


def _curve_sample_count(curve: Any) -> int:
    x_data = getattr(curve, "xData", None)
    return 0 if x_data is None else len(x_data)


def _owned_plot_item_roots(widget: PreviewWidget) -> list[tuple[str, Any, Any]]:
    return [
        (
            "time",
            widget.plot_time,
            [
                widget.time_original_curve,
                widget.time_current_curve,
                widget.v_line_time,
                widget.h_line_time,
                widget.label_time,
                *widget.time_event_markers,
                *widget.time_excluded_regions,
            ],
        ),
        (
            "frequency",
            widget.plot_freq,
            [
                widget.freq_original_curve,
                widget.freq_current_curve,
                widget.v_line_freq,
                widget.h_line_freq,
                widget.label_freq,
            ],
        ),
    ]


def _graphics_item_tree(item: Any):
    yield item
    for child in item.childItems():
        yield from _graphics_item_tree(child)


def _assert_plot_item_ownership(widget: PreviewWidget, *, attached: bool) -> int:
    checked = 0
    for plot_name, plot, roots in _owned_plot_item_roots(widget):
        scene = plot.scene()
        view_box = plot.getPlotItem().vb
        registered_roots = set(plot.getPlotItem().items)
        expected_roots = set(roots)
        if attached and registered_roots != expected_roots:
            raise RuntimeError(f"{plot_name} plot ownership inventory is incomplete.")
        if not attached and registered_roots:
            raise RuntimeError(
                f"{plot_name} plot retained registered items after shutdown."
            )
        for root in roots:
            for item in _graphics_item_tree(root):
                checked += 1
                get_view_box = getattr(item, "getViewBox", None)
                item_view_box = get_view_box() if callable(get_view_box) else None
                if attached:
                    if item.scene() is not scene or (
                        callable(get_view_box) and item_view_box is not view_box
                    ):
                        raise RuntimeError(
                            f"{plot_name} plot item was not restored to its ViewBox."
                        )
                elif item.scene() is not None or item_view_box is not None:
                    raise RuntimeError(
                        f"{plot_name} plot item retained deleted ViewBox ownership."
                    )
    return checked


def _exercise_plots(app, widget, publication) -> None:
    widget.resize(920, 620)
    widget.show()
    widget.update_channels(
        publication.data.channels, publication.data.selected_channel_index
    )
    plotter = PreprocessPlotter(widget)
    widget.plot_tabs.setCurrentIndex(0)
    plotter.plot_sample_data(publication)
    app.processEvents()
    assert _curve_sample_count(widget.time_current_curve) > 0
    widget.show_time_event_markers(
        [(0.25, "stress-event", 0.0), (0.5, "BAD_stress", 0.25)]
    )

    time_proxy, freq_proxy = widget.proxy_time, widget.proxy_freq
    widget.prepare_for_shutdown()
    assert time_proxy.slot is None and freq_proxy.slot is None
    assert not widget.plot_time.updatesEnabled()
    assert not widget.plot_freq.updatesEnabled()
    assert _assert_plot_item_ownership(widget, attached=False) >= 20
    widget.prepare_for_shutdown()

    widget.resume_after_cancelled_shutdown()
    assert widget.proxy_time is not time_proxy and widget.proxy_time.slot is not None
    assert widget.proxy_freq is not freq_proxy and widget.proxy_freq.slot is not None
    assert widget.plot_time.updatesEnabled() and widget.plot_freq.updatesEnabled()
    _assert_plot_item_ownership(widget, attached=True)

    widget.plot_tabs.setCurrentIndex(1)
    plotter.plot_sample_data(publication)
    app.processEvents()
    assert _curve_sample_count(widget.freq_current_curve) > 0
    updates = QSignalSpy(widget.request_plot_update)
    widget._on_plot_param_changed()
    if not len(updates) and not updates.wait(1_000):
        raise TimeoutError("Preprocess plot update did not arrive before timeout.")

    widget.prepare_for_shutdown()
    assert widget._native_plot_shutdown
    assert widget.proxy_time.slot is None and widget.proxy_freq.slot is None
    _assert_plot_item_ownership(widget, attached=False)
    widget.close()
    assert widget._native_plot_finalized
    assert widget.plot_time.closed and widget.plot_freq.closed


def run_stress(fixture: Path, cycles: int) -> None:
    app_instance = QApplication.instance()
    app = (
        app_instance
        if isinstance(app_instance, QApplication)
        else QApplication([sys.argv[0]])
    )
    app.setStyle("Fusion")
    uncaught_exceptions: list[str] = []
    original_hook = sys.excepthook

    def _record_exception(exctype, value, tb) -> None:
        uncaught_exceptions.append(
            "".join(traceback.format_exception(exctype, value, tb))
        )
        original_hook(exctype, value, tb)

    raw = load_gdf_file(str(fixture))
    if raw is None:
        raise RuntimeError(f"Could not load real GDF fixture: {fixture}")

    mne_raw = raw.get_mne()
    assert isinstance(mne_raw, BaseRaw)
    try:
        state = ApplicationStateSnapshot.empty()
        view_publication = ApplicationViewPublication(
            generation=1,
            state=state,
            capabilities=build_capability_policy(state),
        )
        render_publication = PreprocessRenderPublisher(
            dataset=_RealDataProjection(raw),
            get_publication=lambda: view_publication,
        ).publish(PreprocessRenderRequest(publication_generation=1))
        sys.excepthook = _record_exception
        for cycle in range(cycles):
            widget = PreviewWidget()
            try:
                _exercise_plots(app, widget, render_publication)
            finally:
                if not sip.isdeleted(widget):
                    if not widget._native_plot_finalized:
                        widget.prepare_for_shutdown()
                        widget.close()
                    widget.deleteLater()
                    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                    app.processEvents()
            assert sip.isdeleted(widget)
            assert not uncaught_exceptions, uncaught_exceptions
            print(f"Preprocess lifecycle passed {cycle + 1}", flush=True)
    finally:
        sys.excepthook = original_hook
        mne_raw.close()


if __name__ == "__main__":
    print("A01T.gdf", hashlib.sha256(DEFAULT_FIXTURE.read_bytes()).hexdigest())
    run_stress(DEFAULT_FIXTURE, cycles=8)
