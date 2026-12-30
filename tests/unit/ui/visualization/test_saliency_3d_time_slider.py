from __future__ import annotations

from dataclasses import replace
from unittest.mock import call, patch

import numpy as np
from PyQt6.QtWidgets import QApplication, QDoubleSpinBox, QLabel

from tests.unit.ui.visualization.render_view_spy import RecordingInteractor, scalp_data
from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_head import Saliency3D
from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
    Saliency3DPlotWidget,
)
from XBrainLab.ui.styles.theme import Theme


def _new_widget(qtbot, monkeypatch) -> Saliency3DPlotWidget:
    monkeypatch.setattr(
        "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view."
        "Saliency3DPlotWidget._active_qt_platform_name",
        staticmethod(lambda: "offscreen"),
    )
    widget = Saliency3DPlotWidget(parent=None)
    qtbot.addWidget(widget)
    return widget


def test_initial_3d_prompt_uses_warning_color(qtbot, monkeypatch) -> None:
    widget = _new_widget(qtbot, monkeypatch)

    prompt = next(
        label
        for label in widget.findChildren(QLabel)
        if label.text() == "Select a fold and method to visualize"
    )

    assert "color: " + Theme.WARNING in prompt.styleSheet()


def _prepare(tmin, sfreq, samples):
    data = replace(
        scalp_data(),
        tmin=tmin,
        sfreq=sfreq,
        saliency_by_class={0: np.tile(np.arange(1.0, samples + 1), (1, 3, 1))},
    )
    return Saliency3D.prepare_engine(data, 0)


def test_3d_scene_has_no_overlay_slider_and_accepts_epoch_time_seconds(
    qtbot, local_saliency_meshes
) -> None:
    engine, channels = _prepare(-0.2, 10.0, 3)
    plotter = RecordingInteractor(None)
    qtbot.addWidget(plotter)
    scene = Saliency3D(
        plotter=plotter, prepared_engine=engine, prepared_channel_count=channels
    )
    with patch.object(plotter, "add_scalar_bar", wraps=plotter.add_scalar_bar) as bar:
        scene.get_3d_head_plot()

    assert scene._orientation_widget is None
    bar.assert_called_once()
    args, kwargs = bar.call_args
    assert args == ("saliency",)
    assert kwargs["position_x"] == 0.1
    assert kwargs["width"] == 0.8
    assert kwargs["position_x"] + kwargs["width"] / 2 == 0.5

    np.testing.assert_allclose(engine.saliency_cap["scalars"], 1.0)
    with patch.object(engine, "update_scalars", wraps=engine.update_scalars) as update:
        scene._set_time_seconds(-0.04)
    update.assert_called_once_with(2)
    assert scene.param["sample_index"] == 2
    np.testing.assert_allclose(engine.saliency_cap["scalars"], 3.0)


def test_epoch_time_controls_fill_available_width_at_wide_and_narrow_widths(
    qtbot,
    monkeypatch,
) -> None:
    widget = _new_widget(qtbot, monkeypatch)
    widget.scene_controls.show()

    time_label = widget.epoch_time_label
    time_spin = widget.epoch_time_spin

    for width in (1180, 800):
        widget.resize(width, 600)
        widget.show()
        QApplication.processEvents()

        assert time_label.parentWidget() is widget.scene_controls
        assert widget.time_slider.parentWidget() is widget.scene_controls
        assert time_spin.parentWidget() is widget.scene_controls
        assert time_label.geometry().left() == 8
        assert time_label.geometry().right() < widget.time_slider.geometry().left()
        assert widget.time_slider.geometry().right() < time_spin.geometry().left()
        assert widget.scene_controls.width() - time_spin.geometry().right() - 1 == 8
        assert widget.time_slider.width() >= width - 280


def _install_scene(widget, *, tmin=-0.25, sfreq=8.0, samples=4):
    engine, channels = _prepare(tmin, sfreq, samples)
    if widget.plotter_widget is None:
        widget.plotter_widget = RecordingInteractor(widget.plot_container)
        widget.plot_layout.addWidget(widget.plotter_widget)
    widget._do_3d_plot_if_alive(
        widget.active_render_generation,
        widget.plotter_widget,
        prepared_engine=engine,
        prepared_channel_count=channels,
    )
    assert widget._saliency_scene.engine is engine
    return engine


def test_epoch_time_spin_tracks_slider_and_nearest_sample(
    qtbot, monkeypatch, local_saliency_meshes
) -> None:
    widget = _new_widget(qtbot, monkeypatch)
    engine = _install_scene(widget)
    widget.resize(900, 600)
    widget.show()
    QApplication.processEvents()

    spin = widget.epoch_time_spin
    assert isinstance(spin, QDoubleSpinBox)
    assert spin.isVisible()
    assert spin.keyboardTracking() is False
    assert spin.minimum() == -0.25
    assert spin.maximum() == 0.125
    assert spin.singleStep() == 0.125
    assert spin.decimals() == 3
    assert spin.value() == -0.25

    with patch.object(engine, "update_scalars", wraps=engine.update_scalars) as update:
        widget.time_slider.setValue(700)
        np.testing.assert_allclose(engine.saliency_cap["scalars"], 3.0)
        assert spin.value() == 0.0
        spin.setValue(-0.13)

    assert update.call_args_list == [call(2), call(1)]
    np.testing.assert_allclose(engine.saliency_cap["scalars"], 2.0)
    assert spin.value() == -0.125


def test_epoch_time_controls_reset_for_replaced_or_single_sample_scene(
    qtbot,
    monkeypatch,
    local_saliency_meshes,
) -> None:
    widget = _new_widget(qtbot, monkeypatch)
    _install_scene(widget)
    widget.epoch_time_spin.setValue(0.125)
    _install_scene(widget, tmin=-0.75, samples=1)

    assert widget.epoch_time_spin.minimum() == -0.75
    assert widget.epoch_time_spin.maximum() == -0.75
    assert widget.epoch_time_spin.value() == -0.75
    assert widget.epoch_time_spin.isEnabled() is False
    assert widget.time_slider.isEnabled() is False


def test_epoch_time_spin_changes_only_the_existing_scene_time(
    qtbot, monkeypatch, local_saliency_meshes
) -> None:
    widget = _new_widget(qtbot, monkeypatch)
    engine = _install_scene(widget)
    scene = widget._saliency_scene
    with (
        patch.object(widget.plotter_widget, "reset_camera", create=True) as reset,
        patch.object(engine, "update_scalars", wraps=engine.update_scalars) as update,
    ):
        widget.epoch_time_spin.setValue(0.125)
    update.assert_called_once_with(3)
    reset.assert_not_called()
    assert widget._saliency_scene is scene
    np.testing.assert_allclose(engine.saliency_cap["scalars"], 4.0)
    assert widget._engine_worker is None


def test_completed_3d_scene_resets_time_controls_from_its_engine(
    qtbot,
    monkeypatch,
    local_saliency_meshes,
) -> None:
    widget = _new_widget(qtbot, monkeypatch)
    _install_scene(widget, tmin=-0.75, sfreq=4.0, samples=3)
    assert widget.scene_controls.isHidden() is False
    assert widget.epoch_time_spin.minimum() == -0.75
    assert widget.epoch_time_spin.maximum() == -0.25
    assert widget.epoch_time_spin.value() == -0.75
