from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import numpy as np
from PyQt6.QtWidgets import QApplication, QDoubleSpinBox, QLabel, QWidget

from tests.unit.ui.visualization.render_view_spy import NativeInteractor
from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine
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


def test_3d_scene_has_no_overlay_slider_and_accepts_epoch_time_seconds() -> None:
    saliency = Saliency3D.__new__(Saliency3D)
    saliency_any = cast(Any, saliency)
    engine = _ready_time_scene(np.array([-0.2, -0.1, 0.0])).engine
    engine.saliency = np.zeros((3, 3))
    engine.saliency_cap = object()
    engine.brain_scaled = object()
    engine.scalar_bar_range = [0.0, 1.0]
    plotter = MagicMock(renderer=None)
    update = MagicMock()
    saliency_any.engine = engine
    saliency_any.plotter = plotter
    saliency_any.show_electrodes = True
    saliency_any.show_head = True
    saliency_any.chs = []
    saliency_any.cmap = "coolwarm"
    saliency_any.param = {"sample_index": 0}
    saliency_any.update = update
    saliency.get_3d_head_plot()

    plotter.add_camera_orientation_widget.assert_not_called()
    plotter.add_slider_widget.assert_not_called()
    plotter.add_scalar_bar.assert_called_once()
    args, kwargs = plotter.add_scalar_bar.call_args
    assert args == ("saliency",)
    assert kwargs["position_x"] == 0.1
    assert kwargs["width"] == 0.8
    assert kwargs["position_x"] + kwargs["width"] / 2 == 0.5

    with patch.object(
        engine, "sample_index_for_time", wraps=engine.sample_index_for_time
    ) as lookup:
        saliency._set_time_seconds(-0.04)
    lookup.assert_called_once_with(-0.04)
    assert saliency.param["sample_index"] == 2
    update.assert_called_once_with()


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


def _ready_time_scene(time_axis):
    engine = Saliency3DEngine.__new__(Saliency3DEngine)
    engine.time_axis_seconds = time_axis
    times = []
    return SimpleNamespace(engine=engine, times=times, _set_time_seconds=times.append)


def test_epoch_time_spin_tracks_slider_and_nearest_sample(qtbot, monkeypatch) -> None:
    widget = _new_widget(qtbot, monkeypatch)
    scene = _ready_time_scene(np.array([-0.25, -0.125, 0.0, 0.125]))

    widget._saliency_scene = scene
    widget._configure_epoch_time_controls()
    widget.scene_controls.show()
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

    widget.time_slider.setValue(700)

    assert scene.times == [0.0]
    assert spin.value() == 0.0

    scene.times.clear()
    spin.setValue(-0.13)

    assert scene.times == [-0.125]
    assert spin.value() == -0.125


def test_epoch_time_controls_reset_for_replaced_or_single_sample_scene(
    qtbot,
    monkeypatch,
) -> None:
    widget = _new_widget(qtbot, monkeypatch)
    first_scene = _ready_time_scene(np.array([-0.25, -0.125, 0.0, 0.125]))
    single_sample_scene = _ready_time_scene(np.array([-0.75]))

    widget._saliency_scene = first_scene
    widget._configure_epoch_time_controls()
    widget.epoch_time_spin.setValue(0.125)
    widget._saliency_scene = single_sample_scene
    widget._configure_epoch_time_controls()

    assert widget.epoch_time_spin.minimum() == -0.75
    assert widget.epoch_time_spin.maximum() == -0.75
    assert widget.epoch_time_spin.value() == -0.75
    assert widget.epoch_time_spin.isEnabled() is False
    assert widget.time_slider.isEnabled() is False


def test_epoch_time_spin_changes_only_the_existing_scene_time(
    qtbot, monkeypatch
) -> None:
    widget = _new_widget(qtbot, monkeypatch)
    scene = _ready_time_scene(np.array([-0.25, -0.125, 0.0, 0.125]))
    widget._saliency_scene = scene
    widget._configure_epoch_time_controls()
    plotter = NativeInteractor(widget)

    widget.epoch_time_spin.setValue(0.125)

    assert scene.times == [0.125]
    assert widget._engine_worker is None
    assert not plotter.camera_resets


def test_completed_3d_scene_resets_time_controls_from_its_engine(
    qtbot,
    monkeypatch,
) -> None:
    widget = _new_widget(qtbot, monkeypatch)
    scene = _ready_time_scene(np.array([-0.75, -0.5, -0.25]))
    widget.plotter_widget = QWidget()

    class SceneWithTimedEngine:
        def __init__(self, *_args, **_kwargs) -> None:
            self.engine = scene.engine

        def get_3d_head_plot(self) -> None:
            pass

        def _set_time_seconds(self, value: float) -> None:
            scene._set_time_seconds(value)

    with patch(
        "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.Saliency3D",
        SceneWithTimedEngine,
    ):
        widget._do_3d_plot_if_alive(
            widget.active_render_generation,
            widget.plotter_widget,
            prepared_engine=scene.engine,
            prepared_channel_count=2,
        )

    assert widget.scene_controls.isHidden() is False
    assert widget.epoch_time_spin.minimum() == -0.75
    assert widget.epoch_time_spin.maximum() == -0.25
    assert widget.epoch_time_spin.value() == -0.75
