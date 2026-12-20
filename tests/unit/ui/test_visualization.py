"""Coverage tests for saliency views: map, spectrogram, topomap, 3D engine basics."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import pyvistaqt
from PyQt6 import sip
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QLabel, QPushButton, QWidget

from tests.unit.ui.panel_support import forbid_calls
from tests.unit.ui.visualization.render_view_spy import (
    HeadPlotter,
    NativeInteractor,
    RecordingInteractor,
    displayed_message,
    load_test_meshes,
    method_coverage,
    single_channel_publication,
)
from XBrainLab.backend.application.saliency_render import (
    SaliencyRenderData,
    SaliencyRunIdentity,
)
from XBrainLab.backend.application.state import (
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
)
from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine
from XBrainLab.ui.panels.visualization.saliency_views import (
    base_saliency_view,
    plot_3d_view,
)
from XBrainLab.ui.panels.visualization.saliency_views.base_saliency_view import (
    _RenderOutcome,
    fit_figure_subplots_to_canvas,
)
from XBrainLab.ui.panels.visualization.saliency_views.map_view import SaliencyMapWidget
from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_head import Saliency3D
from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
    Saliency3DPlotWidget,
)
from XBrainLab.ui.panels.visualization.saliency_views.spectrogram_view import (
    SaliencySpectrogramWidget,
)
from XBrainLab.ui.panels.visualization.saliency_views.topomap_view import (
    SaliencyTopographicMapWidget,
)

# ============ Saliency3DEngine ============


def _three_channel_render_data(method, values):
    return SaliencyRenderData(
        method=method,
        saliency_by_class={0: values},
        class_map=((769, "769"),),
        event_ids={"769": 769},
        channel_names=("Cz", "C3", "C4"),
        channel_positions=(
            (0.0, 0.0, 0.0),
            (0.01, 0.02, 0.03),
            (0.02, 0.03, 0.04),
        ),
        sfreq=128.0,
        tmin=0.0,
    )


class TestSaliency3DEngine:
    def test_unloaded_engine_is_thread_agnostic_and_has_no_data(self):
        with patch.object(Saliency3DEngine, "_load_models"):
            engine = Saliency3DEngine()
        assert not isinstance(engine, QObject)
        assert engine.mesh_scale_scalar == 0.8
        assert engine.head_mesh is None
        assert engine.brain_mesh is None
        assert engine.update_scalars(0) is None

    def test_missing_3d_models_do_not_start_network_download(
        self, tmp_path, monkeypatch
    ):
        from XBrainLab.backend.utils.logger import logger

        warnings = []
        monkeypatch.setattr(logger, "warning", lambda *args: warnings.append(args))
        with monkeypatch.context() as m, forbid_calls(Saliency3DEngine, "_init_meshes"):
            m.setattr(
                "XBrainLab.backend.visualization.saliency_3d_engine.os.path.dirname",
                lambda *_: str(tmp_path),
            )
            engine = Saliency3DEngine()

        assert "not installed" in engine.model_error
        assert len(warnings) == 1

    def test_original_event_codes_select_the_right_class_on_translated_mesh(self):
        with patch.object(Saliency3DEngine, "_load_models", load_test_meshes):
            engine = Saliency3DEngine()
        values = np.ones((2, 3, 5))
        data = replace(
            _three_channel_render_data("Gradient", values),
            saliency_by_class={0: values, 1: values * 2},
            class_map=((769, "769"), (770, "770")),
            event_ids={"769": 769, "770": 770},
        )
        assert engine.process_data(data, "769") == 3
        np.testing.assert_allclose(engine.saliency, 1)
        assert engine.head_mesh is not None
        z = engine.head_mesh.bounds[5] - 0.10024 + 0.007
        expected = [
            (-0.0004, 0.00917, z),
            (0.0096, 0.02917, z + 0.03),
            (0.0196, 0.03917, z + 0.04),
        ]
        np.testing.assert_allclose(engine.pos_on_3d, expected)
        assert engine.process_data(data, "770") == 3
        np.testing.assert_allclose(engine.saliency, 2)

    def test_process_data_uses_selected_method_and_absolute_value(self):
        with patch.object(Saliency3DEngine, "_load_models", load_test_meshes):
            engine = Saliency3DEngine()
            values = np.array(
                [
                    [[-1, -2, -3, -4, -5]] * 3,
                    [[2, 3, 4, 5, 6]] * 3,
                ],
                dtype=float,
            )
            data = _three_channel_render_data("VarGrad", values)
            engine.process_data(
                data,
                "769",
                method="VarGrad",
                absolute=True,
            )

        assert engine.saliency is not None
        assert np.allclose(engine.saliency[0], np.array([1.5, 2.5, 3.5, 4.5, 5.5]))
        assert engine.scalar_bar_range == [0.0, 5.5]
        assert engine.cmap_name == "Reds"
        with pytest.raises(ValueError, match="contains VarGrad, not Gradient"):
            engine.process_data(data, "769", method="Gradient")


# ============ SaliencyMapWidget ============


class _RenderSource(QObject):
    """Exercise the view's runtime validation at an untyped Qt signal boundary."""

    published = pyqtSignal(object, bool)


@pytest.mark.parametrize(
    "view_type",
    [SaliencyMapWidget, SaliencySpectrogramWidget, SaliencyTopographicMapWidget],
)
def test_2d_saliency_views_require_published_coverage(qtbot, view_type):
    view = view_type()
    qtbot.addWidget(view)
    view.update_plot(single_channel_publication(), False)
    assert "has not been published" in view.error_label.text()


@pytest.mark.parametrize(
    "view_type",
    [SaliencyMapWidget, SaliencySpectrogramWidget, SaliencyTopographicMapWidget],
)
def test_2d_saliency_views_reject_invalid_publication(qtbot, view_type):
    view = view_type()
    qtbot.addWidget(view)
    if view_type is SaliencyMapWidget:
        view.set_saliency_coverage(method_coverage())
    assert isinstance(view, view_type)
    source = _RenderSource()
    source.published.connect(view.update_plot)
    source.published.emit(None, False)
    assert "publication is invalid" in view.error_label.text()


class TestSaliencyMapWidget:
    def test_update_plot_renders_off_the_gui_thread_and_replaces_canvas(
        self, qtbot, monkeypatch
    ):
        from threading import get_ident

        from XBrainLab.backend.visualization.saliency_map import SaliencyMapViz

        w = SaliencyMapWidget()
        qtbot.addWidget(w)
        w.set_saliency_coverage(method_coverage())
        publication = single_channel_publication()
        gui_thread = get_ident()
        renders = []
        render = SaliencyMapViz.get_plt

        def observe(visualizer, **options):
            figure = render(visualizer, **options)
            renders.append((get_ident(), visualizer.render_data, options, figure))
            return figure

        monkeypatch.setattr(SaliencyMapViz, "get_plt", observe)
        w.update_plot(publication, False)
        qtbot.waitUntil(lambda: bool(renders) and w.fig is renders[0][-1], timeout=3000)
        [(thread, data, options, figure)] = renders
        assert thread != gui_thread
        assert data is publication.data
        assert options == {
            "method": "Gradient",
            "absolute": False,
            "selected_label_key": None,
            "display_mode": "all",
        }
        np.testing.assert_array_equal(figure.axes[0].images[0].get_array(), [[1, 1, 1]])
        assert w.canvas is not None
        assert w._canvas_scroll_area is not None
        assert w.canvas.parent() is w._canvas_scroll_area.viewport()
        assert w._canvas_scroll_area.widgetResizable()
        assert w._canvas_scroll_area.horizontalScrollBarPolicy() is (
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        assert not w.error_label.isVisible()

    def test_overview_tile_emits_exact_canonical_class_key(self, qtbot):
        widget = SaliencyMapWidget()
        qtbot.addWidget(widget)
        canonical_key = ("subject", 7)
        publication = single_channel_publication(class_keys=(canonical_key,))
        data = replace(publication.data, class_map=((canonical_key, "left"),))
        figure = widget._render_plot(data, False)
        axis = next(axis for axis in figure.axes if axis.images)
        selected: list[object] = []
        widget.class_selected.connect(selected.append)

        widget._on_tile_activated(
            SimpleNamespace(button=1, inaxes=axis),
        )

        assert selected == [canonical_key]

    def test_update_plot_blocks_partial_class_coverage_before_renderer(self, qtbot):
        widget = SaliencyMapWidget()
        qtbot.addWidget(widget)
        widget.set_saliency_coverage(method_coverage(left=True, right=False))
        publication = single_channel_publication(class_names=("left", "right"))

        with forbid_calls(widget, "_render_figure_async"):
            widget.update_plot(publication, False)

        assert "missing for: right" in widget.error_label.text()
        assert "Recompute saliency" in widget.error_label.text()

    def test_close_releases_figure_and_canvas(self, qtbot):
        from PyQt6.QtGui import QCloseEvent

        w = SaliencyMapWidget()
        qtbot.addWidget(w)
        fig = w.fig

        with patch.object(base_saliency_view.plt, "close") as close_figure:
            w.closeEvent(QCloseEvent())

        close_figure.assert_called_once_with(fig)
        assert w.fig is None
        assert w.canvas is None

    def test_old_publication_result_cannot_overwrite_new_render(self, qtbot):
        from matplotlib.figure import Figure

        widget = SaliencyMapWidget()
        qtbot.addWidget(widget)
        old_figure = Figure()
        new_figure = Figure()
        widget._plot_generation = 2
        widget._render_publication_generation = 2

        original_figure = widget.fig
        widget._consume_render_outcome(
            _RenderOutcome(
                generation=2,
                context="saliency map",
                publication_generation=1,
                figure=old_figure,
            )
        )
        assert widget.fig is original_figure
        assert widget.canvas is not None
        assert widget.canvas.figure is original_figure

        widget._plot_generation = 3
        widget._consume_render_outcome(
            _RenderOutcome(
                generation=3,
                context="saliency map",
                publication_generation=2,
                figure=new_figure,
            )
        )

        assert widget.fig is new_figure
        assert widget.canvas is not None
        assert widget.canvas.figure is new_figure

    def test_replace_figure_releases_previous_canvas(self, qtbot):
        from matplotlib.figure import Figure

        w = SaliencyMapWidget()
        qtbot.addWidget(w)
        old_fig = w.fig
        old_canvas = w.canvas
        assert old_canvas is not None
        old_canvas._draw_pending = True
        new_fig = Figure(figsize=(5, 4), dpi=100)

        with patch.object(base_saliency_view.plt, "close") as close_figure:
            w._replace_figure(new_fig)

        close_figure.assert_called_once_with(old_fig)
        assert w.fig is new_fig
        assert w.canvas is not old_canvas
        assert old_canvas.parent() is None
        assert old_canvas._draw_pending is False

    def test_figure_fit_keeps_axis_labels_inside_canvas(self):
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure

        figure = Figure(figsize=(2, 2), dpi=100)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(111)
        axis.set_ylabel("frequency")
        figure.subplots_adjust(left=0.01)

        changed = fit_figure_subplots_to_canvas(figure, canvas)
        canvas.draw()
        bounds = axis.get_tightbbox(canvas.get_renderer())

        assert changed is True
        assert bounds is not None
        assert bounds.x0 >= 3.0


# ============ SaliencySpectrogramWidget ============


class TestSaliencySpectrogramWidget:
    @pytest.mark.parametrize(
        "changed_identity", ["subject", "publication", "training", "run", "method"]
    )
    def test_normalize_toggle_reuses_preparation_cache_and_publication_lineage(
        self,
        qtbot,
        changed_identity,
        monkeypatch,
    ):
        from XBrainLab.backend.visualization.saliency_spectrogram_map import (
            SaliencySpectrogramMapViz,
        )

        widget = SaliencySpectrogramWidget()
        qtbot.addWidget(widget)
        widget.set_saliency_coverage(method_coverage())
        publication = single_channel_publication()
        publication = replace(
            publication,
            request=replace(publication.request, subject_id=10),
            data=replace(
                publication.data,
                subject_choices=((10, "A"), (20, "B")),
                selected_subject_id=10,
            ),
        )
        if changed_identity == "subject":
            changed_publication = replace(
                publication,
                request=replace(publication.request, subject_id=20),
                data=replace(publication.data, selected_subject_id=20),
            )
        elif changed_identity == "publication":
            changed_publication = replace(
                publication,
                generation=publication.generation + 1,
                request=replace(
                    publication.request,
                    publication_generation=publication.generation + 1,
                ),
            )
        elif changed_identity == "training":
            changed_publication = replace(
                publication, training_generation=publication.training_generation + 1
            )
        elif changed_identity == "run":
            assert isinstance(publication.request.run, SaliencyRunIdentity)
            changed_publication = replace(
                publication,
                request=replace(
                    publication.request,
                    run=replace(publication.request.run, run_index=1),
                ),
            )
        else:
            changed_publication = replace(
                publication,
                request=replace(publication.request, method="Gradient * Input"),
                data=replace(publication.data, method="Gradient * Input"),
            )

        rendered = []
        prepared = []
        prepare = SaliencySpectrogramMapViz._prepare_spectrogram
        render = SaliencySpectrogramMapViz.get_plt

        def observe_preparation(renderer, *args, **kwargs):
            prepared.append(renderer.render_data)
            return prepare(renderer, *args, **kwargs)

        def observe_plot(renderer, **options):
            figure = render(renderer, **options)
            rendered.append((figure, options))
            return figure

        monkeypatch.setattr(
            SaliencySpectrogramMapViz, "_prepare_spectrogram", observe_preparation
        )
        monkeypatch.setattr(SaliencySpectrogramMapViz, "get_plt", observe_plot)
        keys = []
        for index, (current, normalized) in enumerate(
            [(publication, False), (publication, True), (changed_publication, False)]
        ):
            widget.set_saliency_coverage(method_coverage(current.data.method))
            widget.update_plot(
                current,
                False,
                display_normalized=normalized,
                selected_label_key=0,
                display_mode="single",
            )
            qtbot.waitUntil(
                lambda i=index: len(rendered) > i and widget.fig is rendered[i][0],
                timeout=3000,
            )
            figure, options = rendered[index]
            assert options["preparation_cache"] is widget._preparation_cache
            assert options["display_normalized"] is normalized
            assert options["selected_label_key"] == 0
            assert options["display_mode"] == "single"
            assert figure.axes[0].get_title() == "left"
            keys.append(options["preparation_key"])

        assert keys[0] == keys[1] != keys[2]
        assert len(prepared) == 2
        assert prepared[0] is publication.data
        assert prepared[1] is changed_publication.data


def _head_scene(plotter):
    scene = Saliency3D.__new__(Saliency3D)
    cast(Any, scene).engine = SimpleNamespace(
        saliency_cap=object(), brain_scaled=object(), scalar_bar_range=[0.0, 1.0]
    )
    scene.plotter = plotter
    scene.chs = []
    cast(Any, scene).cmap = "coolwarm"
    return scene


class TestSaliency3DPlotWidget:
    def test_prepared_scene_uses_owned_plotter_and_sidebar_toggles(self, widget):
        engine = SimpleNamespace(
            cmap_name="coolwarm",
            pos_on_3d=None,
            head_scaled=object(),
            update_scalars=lambda _index: None,
        )
        import pyvista as pv

        plotter = MagicMock()
        with (
            forbid_calls(Saliency3D, "prepare_engine"),
            forbid_calls(pv, "Plotter"),
        ):
            scene = Saliency3D(
                plotter=plotter,
                prepared_engine=cast(Any, engine),
                prepared_channel_count=0,
            )
        assert scene.engine is engine
        assert scene.plotter is plotter
        plotter.clear.assert_called_once_with()

        widget._saliency_scene = scene

        electrode = pv.Actor()
        scene.channelActor = [electrode]
        widget._toggle_electrodes(False)
        assert not electrode.GetVisibility()
        widget._toggle_electrodes(True)
        assert electrode.GetVisibility()
        head_actor = scene.headActor
        widget._toggle_head(False)
        plotter.remove_actor.assert_called_once_with(head_actor)
        assert scene.headActor is None
        widget._toggle_head(True)
        assert scene.headActor is not None
        assert plotter.add_mesh.call_count == 2

    @pytest.fixture
    def widget(self, qtbot):
        widget = Saliency3DPlotWidget(parent=None)
        qtbot.addWidget(widget)
        assert isinstance(widget, Saliency3DPlotWidget)
        return widget

    def test_render_data_does_not_replace_application_coverage(self, widget):
        with forbid_calls(widget, "_start_3d_engine_worker"):
            widget.update_plot(single_channel_publication(), False)

        assert "has not been published" in displayed_message(widget)

    def test_show_error_replaces_status_message(self, widget):
        from PyQt6.QtWidgets import QSizePolicy

        widget.show_message("Preparing scene")
        labels = widget.plot_container.findChildren(QLabel)
        assert [label.text() for label in labels] == ["Preparing scene"]
        assert labels[0].wordWrap()
        assert labels[0].sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Expanding
        assert labels[0].alignment() == Qt.AlignmentFlag.AlignCenter

        widget.show_error("Scene unavailable")

        labels = widget.plot_container.findChildren(QLabel)
        assert [label.text() for label in labels] == ["Error: Scene unavailable"]
        assert labels[0].isVisibleTo(widget)

    def test_finalize_twice_releases_children_and_closes_plotter_once(self, widget):
        from PyQt6.QtCore import QCoreApplication, QEvent

        label = QLabel("temporary")
        widget.plot_layout.addWidget(label)
        plotter = NativeInteractor(widget)
        widget._saliency_scene = Saliency3D.__new__(Saliency3D)
        widget.scene_controls.show()
        assert widget.scene_ready

        assert widget.finalize_native_render_resources()

        assert widget.plot_layout.count() == 0
        assert widget.plotter_widget is None
        assert widget._saliency_scene is None
        assert widget.scene_controls.isHidden()
        for child in (label, plotter):
            QCoreApplication.sendPostedEvents(child, QEvent.Type.DeferredDelete)
            assert sip.isdeleted(child)

        assert widget.finalize_native_render_resources()

        assert plotter.close_calls == 1
        assert widget.plot_layout.count() == 0

    def test_3d_scene_actions_are_owned_by_the_sidebar(self, widget):
        widget.resize(900, 600)
        widget.show()

        assert not hasattr(widget, "scene_overlay")
        assert widget.scene_controls.findChildren(QPushButton) == []
        assert widget.time_slider.parentWidget() is widget.scene_controls

    @pytest.fixture
    def started_class_keys(self, widget, monkeypatch):
        selected = []

        def start(_data, event, **options):
            selected.append(event)

        monkeypatch.setattr(
            widget, "_interactive_3d_runtime_available", lambda: (True, "")
        )
        monkeypatch.setattr(widget, "_start_3d_engine_worker", start)
        return selected

    def test_terminal_publication_starts_one_3d_scene_update(
        self, widget, started_class_keys
    ):
        publication = single_channel_publication()
        widget.set_saliency_coverage(method_coverage())
        phases = []
        widget.render_terminal.connect(lambda *args: phases.append(args))
        widget.update_plot(publication, absolute=False)
        generation = widget.active_render_generation
        widget.update_plot(publication, absolute=False)
        assert widget.active_render_generation == generation
        assert not phases
        assert started_class_keys == [0]

    def test_3d_pending_canonical_key_survives_first_duplicate_name_sync(
        self, widget, started_class_keys
    ):
        keys = ("left-run", "right-run")
        classes = [
            SaliencyClassCoverageSnapshot(
                class_index=i,
                display_name="motor",
                store_key=key,
                available=True,
            )
            for i, key in enumerate(keys)
        ]

        widget.select_class_key("right-run")
        widget.set_saliency_coverage(
            SaliencyMethodCoverageSnapshot(
                method="Gradient", available=True, complete=True, classes=classes
            )
        )
        publication = single_channel_publication(
            class_names=("motor", "motor"),
            class_keys=keys,
        )
        widget.update_plot(publication, False)
        assert started_class_keys == ["right-run"]

    def test_update_plot_blocks_offscreen_before_qtinteractor(self, qtbot, monkeypatch):
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        with forbid_calls(pyvistaqt, "QtInteractor"):
            w = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(w)
            w.set_saliency_coverage(method_coverage())

            w.update_plot(single_channel_publication(), False)

            assert "interactive OpenGL desktop session" in displayed_message(w)

    def test_3d_class_selector_restarts_render_for_selected_class(
        self, widget, started_class_keys
    ):
        publication = single_channel_publication(class_names=("left", "right"))
        widget.set_saliency_coverage(method_coverage(left=True, right=True))
        widget.update_plot(publication, False)
        widget.select_class_key(1)
        widget.update_plot(publication, False)
        assert started_class_keys == [0, 1]

    @pytest.mark.parametrize("requested_key", [None, 1, "missing"])
    def test_3d_shared_selection_falls_back_to_available_class(
        self, widget, started_class_keys, requested_key
    ):
        publication = single_channel_publication(class_names=("left", "right"))
        widget.set_saliency_coverage(method_coverage(left=True, right=False))
        if requested_key is not None:
            widget.select_class_key(requested_key)
        widget.update_plot(publication, False)
        assert started_class_keys == [0]

        widget.set_saliency_coverage(method_coverage(left=True, right=True))
        widget.select_class_key(1)
        widget.update_plot(publication, False)
        assert started_class_keys == [0, 1]

    @pytest.mark.parametrize("probe_ok", [False, True], ids=["blocked", "ready"])
    def test_wayland_probe_gates_scene_and_toggle_reuses_interactor(
        self, widget, qtbot, monkeypatch, probe_ok, local_saliency_meshes, tmp_path
    ):
        import sys

        monkeypatch.setenv("QT_QPA_PLATFORM", "wayland")
        monkeypatch.setenv("DISPLAY", ":0")
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        monkeypatch.delenv("PYVISTA_OFF_SCREEN", raising=False)
        monkeypatch.delenv("XBRAINLAB_ENABLE_INTERACTIVE_3D", raising=False)
        monkeypatch.setattr(
            plot_3d_view,
            "sys",
            SimpleNamespace(platform="linux", executable=sys.executable),
        )
        monkeypatch.setattr(plot_3d_view, "_INTERACTIVE_3D_PROBE_CACHE", {})
        monkeypatch.setattr(
            plot_3d_view.Saliency3DPlotWidget,
            "_active_qt_platform_name",
            staticmethod(lambda: "wayland"),
        )

        # Run the actual child process, replacing only the native GL call.
        probes = tmp_path / "platforms.txt"
        code = f"""
import os, sys
with open({str(probes)!r}, "a", encoding="utf-8") as log:
    print(os.environ["QT_QPA_PLATFORM"], file=log)
if not {probe_ok}:
    sys.exit("BadWindow")
print("plotter_created=True")
"""
        monkeypatch.setattr(plot_3d_view, "_INTERACTIVE_3D_PROBE_CODE", code)

        interactors = []

        def create_interactor(parent):
            plotter = RecordingInteractor(parent)
            interactors.append(plotter)
            return plotter

        monkeypatch.setattr(pyvistaqt, "QtInteractor", create_interactor)
        widget.set_saliency_coverage(method_coverage())
        widget.show()

        source = single_channel_publication()
        publication = replace(
            source,
            request=replace(source.request, view="three_dimensional"),
            data=replace(
                source.data,
                saliency_by_class={0: np.full((1, 3, 3), -2.0)},
                channel_names=("C3", "C4", "Fz"),
                channel_positions=((-0.04, 0, 0.08), (0.04, 0, 0.08), (0, 0.04, 0.08)),
            ),
        )

        def assert_visible_scene():
            # Qt can deliver the new layout child's show event after worker cleanup.
            assert widget.native_render_work_idle()
            assert widget.scene_ready
            assert widget.plotter_widget is not None
            assert widget.plotter_widget.isVisible()
            assert widget.time_slider.isVisible() and widget.time_slider.isEnabled()

        widget.update_plot(publication, False)
        if not probe_ok:
            qtbot.waitUntil(
                lambda: widget.native_render_work_idle()
                and any(
                    "BadWindow" in label.text() and label.isVisible()
                    for label in widget.findChildren(QLabel)
                ),
                timeout=3000,
            )
            assert probes.read_text(encoding="utf-8").splitlines() == ["wayland"]
            assert not interactors
            assert not widget.scene_ready
            return

        qtbot.waitUntil(assert_visible_scene, timeout=3000)
        [interactor] = interactors
        assert widget.plotter_widget is interactor
        [signed] = interactor.frames
        np.testing.assert_allclose(signed, [-2.0] * 3)

        widget.update_plot(publication, True)
        qtbot.waitUntil(assert_visible_scene, timeout=3000)
        assert probes.read_text(encoding="utf-8").splitlines() == ["wayland"]
        assert interactors == [interactor]
        assert widget.plotter_widget is interactor
        _, absolute = interactor.frames
        np.testing.assert_allclose(absolute, [2.0] * 3)

    def test_do_3d_plot_reports_scene_failure_without_raw_details(self, widget):
        class FailedSaliency:
            def __init__(self, *_args, **_kwargs):
                raise RuntimeError("private scene preparation detail")

        plotter = NativeInteractor(widget)

        with patch.object(plot_3d_view, "Saliency3D", FailedSaliency):
            widget._do_3d_plot_if_alive(
                widget.active_render_generation,
                widget.plotter_widget,
                prepared_engine=object(),
                prepared_channel_count=1,
            )

        assert plotter.close_calls == 1
        visible_labels = [
            label.text()
            for label in widget.findChildren(QLabel)
            if not label.isHidden() and label.text()
        ]
        assert any("Saliency could not be rendered" in text for text in visible_labels)
        assert all(
            "private scene preparation detail" not in text for text in visible_labels
        )

    @pytest.mark.parametrize("deleted", [True, False], ids=["deleted", "superseded"])
    def test_retired_request_cannot_install_a_scene(self, qtbot, deleted):
        widget = Saliency3DPlotWidget(parent=None)
        old = QWidget()
        if deleted:
            cast(Any, widget).plotter_widget = old
            cast(Any, widget)._engine_request_id = 1
            widget.deleteLater()
            qtbot.waitUntil(lambda: sip.isdeleted(widget), timeout=1000)
        else:
            qtbot.addWidget(widget)
            newer = QWidget()
            cast(Any, widget)._engine_request_id = 2
            cast(Any, widget).plotter_widget = newer
            widget.plot_layout.addWidget(newer)

        with forbid_calls(plot_3d_view, "Saliency3D"):
            widget._do_3d_plot_if_alive(
                1, old, prepared_engine=object(), prepared_channel_count=1
            )
        if not deleted:
            assert widget.plotter_widget is newer
            assert widget.plot_layout.indexOf(newer) >= 0

    def test_do_3d_plot_passes_exact_prepared_engine_to_scene(self, widget):
        captured_kwargs = {}
        engine = SimpleNamespace(
            time_axis_seconds=np.array([-0.2, 0.0]),
            time_range_seconds=(-0.2, 0.0),
            initial_time_seconds=-0.2,
        )

        class SuccessfulSaliency:
            def __init__(self, *_args, **kwargs):
                captured_kwargs.update(kwargs)
                self.engine = kwargs["prepared_engine"]

            def get_3d_head_plot(self):
                return None

        cast(Any, widget).plotter_widget = QWidget()

        with patch.object(plot_3d_view, "Saliency3D", SuccessfulSaliency):
            widget._do_3d_plot_if_alive(
                widget.active_render_generation,
                widget.plotter_widget,
                prepared_engine=engine,
                prepared_channel_count=2,
            )

        assert captured_kwargs["prepared_engine"] is engine
        assert captured_kwargs["prepared_channel_count"] == 2
        assert captured_kwargs["plotter"] is widget.plotter_widget
        assert widget.scene_controls.isHidden() is False

    def test_3d_head_plot_keeps_full_pixel_stable_xyz_widget_across_repeated_builds(
        self,
    ):
        from vtkmodules.vtkInteractionWidgets import vtkCameraOrientationRepresentation
        from vtkmodules.vtkRenderingCore import vtkRenderer

        class OrientationRepresentation(vtkCameraOrientationRepresentation):
            # A native render window belongs to the platform walkthrough.
            build_count = 0

            def BuildRepresentation(self):
                self.build_count += 1

        class OrientationWidget:
            def __init__(self, plotter, animate):
                self.representation = OrientationRepresentation()
                self.representation.AnchorToLowerLeft()
                self.default_renderer = vtkRenderer()
                self.representation.SetRenderer(self.default_renderer)
                self.interactor = plotter.iren.interactor
                self.parent_renderer = plotter.renderer
                self.animate = animate
                self.process_events = True
                self.keypress_activation = True
                self.square_resize_count = 0

            def GetRepresentation(self):
                return self.representation

            def ProcessEventsOff(self):
                self.process_events = False

            def KeyPressActivationOff(self):
                self.keypress_activation = False

            def SquareResize(self):
                self.square_resize_count += 1

        class PlotterStub(HeadPlotter):
            def __init__(self):
                self.interactor = object()  # Qt wrapper must never reach VTK.
                self.iren = SimpleNamespace(interactor=object())
                self.renderer = vtkRenderer()
                self.camera_widgets = []
                self.clear_camera_widget_calls = 0
                self.render_calls = 0

            def add_camera_orientation_widget(self, *, animate):
                widget = OrientationWidget(self, animate)
                self.camera_widgets.append(widget)
                return widget

            def clear_camera_widgets(self):
                self.clear_camera_widget_calls += 1

            def render(self):
                self.render_calls += 1

        saliency = _head_scene(PlotterStub())
        saliency.get_3d_head_plot()
        saliency.get_3d_head_plot()

        assert len(saliency.plotter.camera_widgets) == 2
        for widget in saliency.plotter.camera_widgets:
            representation = widget.representation
            assert (
                representation.GetAnchorPosition()
                == representation.AnchorType.UpperRight
            )
            assert representation.GetSize() == (112, 112)
            assert representation.GetPadding() == (16, 16)
            assert not widget.process_events
            assert not widget.keypress_activation
            assert widget.interactor is saliency.plotter.iren.interactor
            assert widget.parent_renderer is saliency.plotter.renderer
            assert widget.default_renderer is not saliency.plotter.renderer
            assert representation.GetRenderer() is widget.default_renderer
            assert representation.build_count == 1
            assert not widget.animate
            assert widget.square_resize_count == 1
        assert saliency.plotter.clear_camera_widget_calls == 2
        assert saliency.plotter.render_calls == 4

    def test_3d_widget_coalesces_orientation_refresh_after_resize(self, qtbot):
        class SceneStub:
            def __init__(self):
                self.refresh_count = 0

            def refresh_orientation_widget(self):
                self.refresh_count += 1

        widget = Saliency3DPlotWidget(parent=None)
        qtbot.addWidget(widget)
        plotter = QWidget(widget.plot_container)
        widget.plot_layout.addWidget(plotter)
        cast(Any, widget).plotter_widget = plotter
        scene = SceneStub()
        cast(Any, widget)._saliency_scene = scene

        widget.show()
        widget.resize(640, 480)
        widget.resize(660, 480)

        qtbot.waitUntil(lambda: scene.refresh_count == 1, timeout=1000)

    def test_3d_head_plot_centers_scene_after_adding_meshes(self):
        class CameraStub:
            def __init__(self, calls):
                self.calls = calls

            def zoom(self, amount):
                self.calls.append(("camera.zoom", amount))

        class PlotterStub(HeadPlotter):
            def __init__(self):
                self.calls: list[tuple[str, str | float | None]] = []
                self.camera = CameraStub(self.calls)
                self._camera_position = None

            @property
            def camera_position(self):
                return self._camera_position

            @camera_position.setter
            def camera_position(self, value):
                self._camera_position = value
                self.calls.append(("camera_position", value))

            def add_camera_orientation_widget(self, **_kwargs):
                raise AssertionError("An orientation widget needs a renderer")

            def clear_camera_widgets(self):
                pass

            def add_mesh(self, *_args, **_kwargs):
                self.calls.append(("add_mesh", None))
                return object()

            def reset_camera(self):
                self.calls.append(("reset_camera", None))

        saliency = _head_scene(PlotterStub())

        result = saliency.get_3d_head_plot()

        assert result is saliency.plotter
        assert saliency._orientation_widget is None
        calls = saliency.plotter.calls
        first_reset = calls.index(("reset_camera", None))
        assert first_reset > max(
            index for index, call in enumerate(calls) if call[0] == "add_mesh"
        )
        assert calls[first_reset + 1 : first_reset + 3] == [
            ("camera_position", "xy"),
            ("camera.zoom", 0.9),
        ]
