"""Coverage tests for saliency views: map, spectrogram, topomap, 3D engine basics."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QLabel, QPushButton

from XBrainLab.backend.application.saliency_render import (
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublication,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
)
from XBrainLab.backend.application.state import (
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
)

if TYPE_CHECKING:
    from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine


def _published_method_coverage(
    method: str = "Gradient",
    **classes: bool,
) -> SaliencyMethodCoverageSnapshot:
    class_availability = classes or {"left": True}
    published_classes = [
        SaliencyClassCoverageSnapshot(
            class_index=index,
            display_name=name,
            available=available,
        )
        for index, (name, available) in enumerate(class_availability.items())
    ]
    return SaliencyMethodCoverageSnapshot(
        method=method,
        available=any(class_availability.values()),
        complete=all(class_availability.values()),
        classes=published_classes,
    )


def _render_publication(
    *,
    method: str = "Gradient",
    class_names: tuple[str, ...] = ("left",),
    class_keys: tuple[object, ...] | None = None,
    generation: int = 2,
) -> SaliencyRenderPublication:
    request = SaliencyRenderRequest(
        publication_generation=generation,
        run=SaliencyRunIdentity(
            plan=SaliencyPlanIdentity(plan_index=0),
            run_index=0,
        ),
        method=method,
    )
    keys = tuple(range(len(class_names))) if class_keys is None else class_keys
    data = SaliencyRenderData(
        method=method,
        saliency_by_class={key: np.ones((1, 1, 3)) for key in keys},
        class_map=tuple(enumerate(class_names)),
        event_ids={name: index for index, name in enumerate(class_names)},
        channel_names=("C3",),
        channel_positions=((0.0, 0.0, 0.1),),
        sfreq=128.0,
        tmin=0.0,
    )
    return SaliencyRenderPublication(
        request=request,
        generation=generation,
        training_generation=4,
        data=data,
    )


# ============ Saliency3DEngine ============


def _load_test_meshes(engine: Saliency3DEngine) -> None:
    import pyvista as pv

    head = pv.Sphere(radius=0.1)
    brain = pv.Sphere(radius=0.08)
    assert isinstance(head, pv.PolyData)
    assert isinstance(brain, pv.PolyData)
    engine.head_mesh = engine.head_scaled = head
    engine.brain_mesh = engine.brain_scaled = brain


class TestSaliency3DEngine:
    def test_engine_is_qt_thread_agnostic_for_background_preparation(self):
        """Heavy 3-D preparation must not return a thread-bound Qt object."""
        with patch(
            "XBrainLab.backend.visualization.saliency_3d_engine.Saliency3DEngine._load_models"
        ):
            from XBrainLab.backend.visualization.saliency_3d_engine import (
                Saliency3DEngine,
            )

            engine = Saliency3DEngine()

        assert not isinstance(engine, QObject)

    def test_creates(self):
        """Engine creates with default scale and begins async model loading."""
        with patch(
            "XBrainLab.backend.visualization.saliency_3d_engine.Saliency3DEngine._load_models"
        ):
            from XBrainLab.backend.visualization.saliency_3d_engine import (
                Saliency3DEngine,
            )

            engine = Saliency3DEngine(mesh_scale_scalar=0.8)
            assert engine.mesh_scale_scalar == 0.8
            assert engine.head_mesh is None
            assert engine.brain_mesh is None

    def test_update_scalars_returns_none_when_no_data(self):
        with patch(
            "XBrainLab.backend.visualization.saliency_3d_engine.Saliency3DEngine._load_models"
        ):
            from XBrainLab.backend.visualization.saliency_3d_engine import (
                Saliency3DEngine,
            )

            engine = Saliency3DEngine()
            result = engine.update_scalars(0)
            assert result is None

    def test_missing_3d_models_do_not_start_network_download(self, tmp_path):
        from XBrainLab.backend.visualization.saliency_3d_engine import (
            Saliency3DEngine,
        )

        with (
            patch(
                "XBrainLab.backend.visualization.saliency_3d_engine.os.path.dirname",
                return_value=str(tmp_path),
            ),
            patch.object(Saliency3DEngine, "_init_meshes") as init_meshes,
            patch(
                "XBrainLab.backend.visualization.saliency_3d_engine.logger",
            ) as logger,
        ):
            engine = Saliency3DEngine()

        assert "not installed" in engine.model_error
        logger.warning.assert_called_once()
        init_meshes.assert_not_called()

    def test_resolves_original_event_code_to_gradient_class_index(self):
        with patch(
            "XBrainLab.backend.visualization.saliency_3d_engine.Saliency3DEngine._load_models"
        ):
            from XBrainLab.backend.visualization.saliency_3d_engine import (
                Saliency3DEngine,
            )

            eval_record = MagicMock()
            eval_record.gradient = {
                0: np.zeros((2, 4, 16)),
                1: np.ones((2, 4, 16)),
            }
            epoch_data = MagicMock()
            epoch_data.event_id = {"769": 769, "770": 770}

            key = Saliency3DEngine._resolve_saliency_label_key(
                eval_record.gradient,
                epoch_data,
                "769",
            )

        assert key == 0

    def test_translated_channel_position_accepts_tuple_and_list(self):
        with patch(
            "XBrainLab.backend.visualization.saliency_3d_engine.Saliency3DEngine._load_models"
        ):
            from XBrainLab.backend.visualization.saliency_3d_engine import (
                Saliency3DEngine,
            )

            translated = Saliency3DEngine._translated_channel_position(
                (0.1, 0.2, 0.3),
                [-0.01, 0.02, 0.03],
            )

        assert np.allclose(translated, np.array([0.09, 0.22, 0.33]))

    def test_process_data_maps_tuple_montage_positions_without_type_error(self):
        from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine

        with patch.object(Saliency3DEngine, "_load_models", _load_test_meshes):
            engine = Saliency3DEngine()
            data = SaliencyRenderData(
                method="Gradient",
                saliency_by_class={0: np.ones((2, 3, 5))},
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
            channel_count = engine.process_data(data, "769")

        assert channel_count == 3
        assert engine.pos_on_3d is not None
        assert engine.pos_on_3d.shape == (3, 3)

    def test_process_data_uses_selected_method_and_absolute_value(self):
        from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine

        with patch.object(Saliency3DEngine, "_load_models", _load_test_meshes):
            engine = Saliency3DEngine()
            values = np.array(
                [
                    [[-1, -2, -3, -4, -5]] * 3,
                    [[2, 3, 4, 5, 6]] * 3,
                ],
                dtype=float,
            )
            data = SaliencyRenderData(
                method="VarGrad",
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


def test_2d_saliency_views_require_published_coverage(qtbot):
    from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
        SaliencyMapWidget,
    )
    from XBrainLab.ui.panels.visualization.saliency_views.spectrogram_view import (
        SaliencySpectrogramWidget,
    )
    from XBrainLab.ui.panels.visualization.saliency_views.topomap_view import (
        SaliencyTopographicMapWidget,
    )

    for view_type in (
        SaliencyMapWidget,
        SaliencySpectrogramWidget,
        SaliencyTopographicMapWidget,
    ):
        view = view_type()
        qtbot.addWidget(view)

        view.update_plot(_render_publication(), False)

        assert "has not been published" in view.error_label.text()


class TestSaliencyMapWidget:
    def test_creates(self, qtbot):
        from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
            SaliencyMapWidget,
        )

        w = SaliencyMapWidget()
        qtbot.addWidget(w)
        w.set_saliency_coverage(_published_method_coverage())
        assert isinstance(w, SaliencyMapWidget)

    def test_update_plot_rejects_invalid_publication(self, qtbot):
        from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
            SaliencyMapWidget,
        )

        w = SaliencyMapWidget()
        qtbot.addWidget(w)
        w.set_saliency_coverage(_published_method_coverage())
        source = _RenderSource()
        source.published.connect(w.update_plot)
        source.published.emit(None, False)
        assert "publication is invalid" in w.error_label.text()

    def test_update_plot_renders_off_the_gui_thread_and_replaces_canvas(self, qtbot):
        from threading import get_ident

        from matplotlib.figure import Figure

        from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
            SaliencyMapWidget,
        )

        w = SaliencyMapWidget()
        qtbot.addWidget(w)
        w.set_saliency_coverage(_published_method_coverage())

        publication = _render_publication()

        visualizer = MagicMock()
        new_fig = Figure(figsize=(4, 3), dpi=100)
        gui_thread = get_ident()
        render_threads = []

        def render(**kwargs):
            render_threads.append(get_ident())
            return new_fig

        visualizer.get_plt.side_effect = render

        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.map_view.SaliencyMapViz"
        ) as visualizer_type:
            visualizer_type.return_value = visualizer
            w.update_plot(publication, False)
            qtbot.waitUntil(lambda: w.fig is new_fig, timeout=3000)

            visualizer_type.assert_called_once_with(publication.data)
            visualizer.get_plt.assert_called_once_with(
                method="Gradient",
                absolute=False,
                selected_label_key=None,
                display_mode="all",
            )
        assert len(render_threads) == 1 and render_threads[0] != gui_thread
        assert w.fig is new_fig
        assert w.canvas is not None
        assert w._canvas_scroll_area is not None
        assert w.canvas.parent() is w._canvas_scroll_area.viewport()
        assert w._canvas_scroll_area.widgetResizable()
        assert w._canvas_scroll_area.horizontalScrollBarPolicy() is (
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        assert not w.error_label.isVisible()

    def test_overview_tile_emits_exact_canonical_class_key(self, qtbot):
        from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
            SaliencyMapWidget,
        )

        widget = SaliencyMapWidget()
        qtbot.addWidget(widget)
        canonical_key = ("subject", 7)
        publication = _render_publication(class_keys=(canonical_key,))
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
        from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
            SaliencyMapWidget,
        )

        widget = SaliencyMapWidget()
        qtbot.addWidget(widget)
        widget.set_saliency_coverage(_published_method_coverage(left=True, right=False))
        publication = _render_publication(class_names=("left", "right"))

        with patch.object(widget, "_render_figure_async") as render:
            widget.update_plot(publication, False)

        render.assert_not_called()
        assert "missing for: right" in widget.error_label.text()
        assert "Recompute saliency" in widget.error_label.text()

    def test_close_releases_figure_and_canvas(self, qtbot):
        from PyQt6.QtGui import QCloseEvent

        from XBrainLab.ui.panels.visualization.saliency_views import base_saliency_view
        from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
            SaliencyMapWidget,
        )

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

        from XBrainLab.ui.panels.visualization.saliency_views.base_saliency_view import (
            _RenderOutcome,
        )
        from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
            SaliencyMapWidget,
        )

        widget = SaliencyMapWidget()
        qtbot.addWidget(widget)
        old_figure = Figure()
        new_figure = Figure()
        widget._plot_generation = 2
        widget._render_publication_generation = 2
        widget._render_workers[2] = MagicMock()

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
        widget._render_workers[3] = MagicMock()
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

        from XBrainLab.ui.panels.visualization.saliency_views import base_saliency_view
        from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
            SaliencyMapWidget,
        )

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

        from XBrainLab.ui.panels.visualization.saliency_views.base_saliency_view import (
            fit_figure_subplots_to_canvas,
        )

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
    def test_creates(self, qtbot):
        from XBrainLab.ui.panels.visualization.saliency_views.spectrogram_view import (
            SaliencySpectrogramWidget,
        )

        w = SaliencySpectrogramWidget()
        qtbot.addWidget(w)
        assert isinstance(w, SaliencySpectrogramWidget)

    def test_update_plot_rejects_invalid_publication(self, qtbot):
        from XBrainLab.ui.panels.visualization.saliency_views.spectrogram_view import (
            SaliencySpectrogramWidget,
        )

        w = SaliencySpectrogramWidget()
        qtbot.addWidget(w)
        source = _RenderSource()
        source.published.connect(w.update_plot)
        source.published.emit(None, False)
        assert "publication is invalid" in w.error_label.text()

    @pytest.mark.parametrize(
        "changed_identity", ["subject", "publication", "training", "run", "method"]
    )
    def test_normalize_toggle_reuses_preparation_cache_and_publication_lineage(
        self,
        qtbot,
        changed_identity,
    ):
        from XBrainLab.ui.panels.visualization.saliency_views.spectrogram_view import (
            SaliencySpectrogramWidget,
        )

        widget = SaliencySpectrogramWidget()
        qtbot.addWidget(widget)
        widget.set_saliency_coverage(_published_method_coverage())
        publication = _render_publication()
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

        with patch.object(widget, "_render_figure_async") as render_async:
            widget.update_plot(
                publication,
                False,
                display_normalized=False,
                selected_label_key=0,
                display_mode="single",
            )
            widget.update_plot(
                publication,
                False,
                display_normalized=True,
                selected_label_key=0,
                display_mode="single",
            )
            widget.set_saliency_coverage(
                _published_method_coverage(changed_publication.data.method)
            )
            widget.update_plot(
                changed_publication,
                False,
                display_normalized=False,
                selected_label_key=0,
                display_mode="single",
            )

        assert render_async.call_count == 3
        render_callables = [call.args[0] for call in render_async.call_args_list]
        assert all(
            render_callable.args[1] is widget._preparation_cache
            for render_callable in render_callables
        )
        preparation_keys = [call.args[2] for call in render_callables]
        assert preparation_keys[0] == preparation_keys[1]
        assert preparation_keys[2] != preparation_keys[0]
        assert len(set(preparation_keys)) == 2
        assert [render_callable.args[3] for render_callable in render_callables] == [
            False,
            True,
            False,
        ]
        assert [render_callable.args[4] for render_callable in render_callables] == [
            0,
            0,
            0,
        ]
        assert [render_callable.args[5] for render_callable in render_callables] == [
            "single",
            "single",
            "single",
        ]


# ============ SaliencyTopographicMapWidget ============


class TestSaliencyTopographicMapWidget:
    def test_creates(self, qtbot):
        from XBrainLab.ui.panels.visualization.saliency_views.topomap_view import (
            SaliencyTopographicMapWidget,
        )

        w = SaliencyTopographicMapWidget()
        qtbot.addWidget(w)
        assert isinstance(w, SaliencyTopographicMapWidget)

    def test_update_plot_rejects_invalid_publication(self, qtbot):
        from XBrainLab.ui.panels.visualization.saliency_views.topomap_view import (
            SaliencyTopographicMapWidget,
        )

        w = SaliencyTopographicMapWidget()
        qtbot.addWidget(w)
        source = _RenderSource()
        source.published.connect(w.update_plot)
        source.published.emit(None, False)
        assert "publication is invalid" in w.error_label.text()


# ============ Saliency3DPlotWidget ============


class TestSaliency3DPlotWidget:
    def test_prepared_scene_uses_owned_plotter_and_sidebar_toggles(self, qtbot):
        from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_head import (
            Saliency3D,
        )
        from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
            Saliency3DPlotWidget,
        )

        engine = SimpleNamespace(
            cmap_name="coolwarm",
            pos_on_3d=None,
            head_scaled=object(),
            update_scalars=lambda _index: None,
        )
        plotter = MagicMock()
        with (
            patch.object(Saliency3D, "prepare_engine") as prepare,
            patch(
                "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_head.pv.Plotter"
            ) as new_plotter,
        ):
            scene = Saliency3D(
                plotter=plotter,
                prepared_engine=cast(Any, engine),
                prepared_channel_count=0,
            )
        prepare.assert_not_called()
        new_plotter.assert_not_called()
        assert scene.engine is engine
        assert scene.plotter is plotter
        plotter.clear.assert_called_once_with()

        widget = Saliency3DPlotWidget(parent=None)
        qtbot.addWidget(widget)
        widget._saliency_scene = scene
        electrode = MagicMock()
        scene.channelActor = [electrode]
        widget._toggle_electrodes(False)
        electrode.SetVisibility.assert_called_with(False)
        widget._toggle_electrodes(True)
        electrode.SetVisibility.assert_called_with(True)
        head_actor = scene.headActor
        widget._toggle_head(False)
        plotter.remove_actor.assert_called_once_with(head_actor)
        assert scene.headActor is None
        widget._toggle_head(True)
        assert scene.headActor is not None
        assert plotter.add_mesh.call_count == 2

    def test_creates(self, qtbot):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            w = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(w)
            assert isinstance(w, Saliency3DPlotWidget)

    def test_render_data_does_not_replace_application_coverage(self, qtbot):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            widget = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(widget)
            with patch.object(widget, "_start_3d_engine_worker") as start_engine:
                widget.update_plot(_render_publication(), False)

            start_engine.assert_not_called()
            visible_messages = [
                label.text()
                for label in widget.findChildren(QLabel)
                if not label.isHidden() and label.text()
            ]
            assert any("has not been published" in text for text in visible_messages)

    def test_show_error_replaces_status_message(self, qtbot):
        from PyQt6.QtWidgets import QSizePolicy

        from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
            Saliency3DPlotWidget,
        )

        widget = Saliency3DPlotWidget(parent=None)
        qtbot.addWidget(widget)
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

    def test_clear_plot_twice_releases_children_and_closes_plotter_once(self, qtbot):
        from PyQt6.QtCore import QCoreApplication, QEvent
        from PyQt6.QtWidgets import QWidget

        from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
            Saliency3DPlotWidget,
        )

        class CleanupPlotter(QWidget):
            def __init__(self):
                super().__init__()
                self.close_count = 0
                self._closed = False
                self._RenderWindow = object()
                self.iren = object()

            def close(self):
                self.close_count += 1
                self._closed = True
                self._RenderWindow = None
                self.iren = None
                return super().close()

        widget = Saliency3DPlotWidget(parent=None)
        qtbot.addWidget(widget)
        label = QLabel("temporary")
        plotter = CleanupPlotter()
        widget.plot_layout.addWidget(label)
        widget.plot_layout.addWidget(plotter)
        widget.plotter_widget = plotter
        widget._saliency_scene = MagicMock()
        widget.scene_controls.show()
        assert widget.scene_ready

        widget.clear_plot()

        assert widget.plot_layout.count() == 0
        assert widget.plotter_widget is None
        assert widget._saliency_scene is None
        assert widget.scene_controls.isHidden()
        for child in (label, plotter):
            QCoreApplication.sendPostedEvents(child, QEvent.Type.DeferredDelete)
            assert sip.isdeleted(child)

        widget.clear_plot()

        assert plotter.close_count == 1
        assert widget.plot_layout.count() == 0

    def test_3d_scene_actions_are_owned_by_the_sidebar(self, qtbot):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            widget = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(widget)
            widget.resize(900, 600)
            widget.show()

        assert not hasattr(widget, "scene_overlay")
        assert widget.scene_controls.findChildren(QPushButton) == []
        assert widget.time_slider.parentWidget() is widget.scene_controls

    def test_terminal_publication_starts_one_3d_scene_update(self, qtbot):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            widget = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(widget)
            publication = _render_publication()
            widget.set_saliency_coverage(_published_method_coverage())
            with (
                patch.object(
                    widget,
                    "_interactive_3d_runtime_available",
                    return_value=(True, ""),
                ),
                patch.object(widget, "_start_3d_engine_worker") as start_worker,
            ):
                widget.update_plot(publication, absolute=False)
                widget.update_plot(publication, absolute=False)

        start_worker.assert_called_once()

    def test_3d_pending_canonical_key_survives_first_duplicate_name_sync(
        self,
        qtbot,
    ):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            widget = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(widget)
            classes = [
                SaliencyClassCoverageSnapshot(
                    class_index=0,
                    display_name="motor",
                    store_key="left-run",
                    available=True,
                ),
                SaliencyClassCoverageSnapshot(
                    class_index=1,
                    display_name="motor",
                    store_key="right-run",
                    available=True,
                ),
            ]

            widget.select_class_key("right-run")
            widget.set_saliency_coverage(
                SaliencyMethodCoverageSnapshot(
                    method="Gradient", available=True, complete=True, classes=classes
                )
            )
            publication = _render_publication(
                class_names=("motor", "motor"),
                class_keys=("left-run", "right-run"),
            )
            with (
                patch.object(
                    widget, "_interactive_3d_runtime_available", return_value=(True, "")
                ),
                patch.object(widget, "_start_3d_engine_worker") as start_engine,
            ):
                widget.update_plot(publication, False)
            assert start_engine.call_args.args[1] == "right-run"

    def test_update_plot_blocks_offscreen_before_qtinteractor(self, qtbot, monkeypatch):
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ) as pyvistaqt:
            from PyQt6.QtWidgets import QLabel

            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            w = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(w)
            w.set_saliency_coverage(_published_method_coverage())

            w.update_plot(_render_publication(), False)

            pyvistaqt.QtInteractor.assert_not_called()
            visible_labels = [
                label.text()
                for label in w.findChildren(QLabel)
                if not label.isHidden() and label.text()
            ]
            assert any(
                "interactive OpenGL desktop session" in text for text in visible_labels
            )

    def test_3d_class_selector_restarts_render_for_selected_class(self, qtbot):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            w = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(w)
            w.set_saliency_coverage(_published_method_coverage(left=True, right=True))
            publication = _render_publication(class_names=("left", "right"))

            with (
                patch.object(
                    Saliency3DPlotWidget,
                    "_interactive_3d_runtime_available",
                    return_value=(True, ""),
                ),
                patch.object(w, "_start_3d_engine_worker") as start_engine,
            ):
                w.update_plot(publication, False)
                w.select_class_key(1)
                w.update_plot(publication, False)

            assert start_engine.call_count == 2
            assert start_engine.call_args_list[0].args[1] == 0
            assert start_engine.call_args_list[1].args[1] == 1

    @pytest.mark.parametrize("requested_key", [None, 1, "missing"])
    def test_3d_shared_selection_falls_back_to_available_class(
        self,
        qtbot,
        requested_key,
    ):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            w = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(w)
            w.set_saliency_coverage(_published_method_coverage(left=True, right=False))
            publication = _render_publication(class_names=("left", "right"))
            if requested_key is not None:
                w.select_class_key(requested_key)

            with (
                patch.object(
                    Saliency3DPlotWidget,
                    "_interactive_3d_runtime_available",
                    return_value=(True, ""),
                ),
                patch.object(w, "_start_3d_engine_worker") as start_engine,
            ):
                w.update_plot(publication, False)

            assert start_engine.call_count == 1
            assert start_engine.call_args.args[1] == 0

            w.set_saliency_coverage(_published_method_coverage(left=True, right=True))
            w.select_class_key(1)
            with (
                patch.object(
                    Saliency3DPlotWidget,
                    "_interactive_3d_runtime_available",
                    return_value=(True, ""),
                ),
                patch.object(w, "_start_3d_engine_worker") as recompute_engine,
            ):
                w.update_plot(publication, False)

            assert recompute_engine.call_count == 1
            assert recompute_engine.call_args.args[1] == 1

    @pytest.mark.parametrize("probe_ok", [False, True], ids=["blocked", "ready"])
    def test_wayland_probe_gates_scene_and_toggle_reuses_interactor(
        self, qtbot, monkeypatch, probe_ok
    ):
        import sys

        from PyQt6.QtWidgets import QWidget

        from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine
        from XBrainLab.ui.panels.visualization.saliency_views import plot_3d_view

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

        def probe(*_args, **_kwargs):
            return SimpleNamespace(
                returncode=0 if probe_ok else 1,
                stdout="plotter_created=True" if probe_ok else "",
                stderr="" if probe_ok else "BadWindow",
            )

        interactors: list[QWidget] = []
        rendered: list[np.ndarray] = []

        def add_mesh(mesh, **options):
            if "scalars" in options:
                rendered.append(mesh[options["scalars"]].copy())
            return mesh

        def create_interactor(parent):
            # Keep Qt ownership and capture the mesh sent to the OpenGL boundary.
            plotter = QWidget(parent)
            interactors.append(plotter)
            monkeypatch.setattr(plotter, "add_mesh", add_mesh, raising=False)
            for method in (
                "clear",
                "render",
                "add_scalar_bar",
                "update_scalar_bar_range",
                "clear_camera_widgets",
            ):
                monkeypatch.setattr(
                    plotter, method, lambda *_a, **_k: None, raising=False
                )
            return plotter

        monkeypatch.setattr(plot_3d_view, "subprocess", SimpleNamespace(run=probe))
        monkeypatch.setattr(Saliency3DEngine, "_load_models", _load_test_meshes)
        monkeypatch.setattr(plot_3d_view.pyvistaqt, "QtInteractor", create_interactor)
        widget = plot_3d_view.Saliency3DPlotWidget(parent=None)
        qtbot.addWidget(widget)
        widget.set_saliency_coverage(_published_method_coverage())
        widget.show()

        source = _render_publication()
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
            assert not interactors
            assert not widget.scene_ready
            return

        qtbot.waitUntil(assert_visible_scene, timeout=3000)
        [interactor] = interactors
        assert widget.plotter_widget is interactor
        [signed] = rendered
        np.testing.assert_allclose(signed, [-2.0] * 3)

        widget.update_plot(publication, True)
        qtbot.waitUntil(assert_visible_scene, timeout=3000)
        assert interactors == [interactor]
        assert widget.plotter_widget is interactor
        _, absolute = rendered
        np.testing.assert_allclose(absolute, [2.0] * 3)

    def test_do_3d_plot_reports_scene_failure_without_raw_details(self, qtbot):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from PyQt6.QtWidgets import QLabel, QWidget

            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            class FailedSaliency:
                def __init__(self, *_args, **_kwargs):
                    raise RuntimeError("private scene preparation detail")

            class CleanupPlotter(QWidget):
                def __init__(self):
                    super().__init__()
                    self._closed = False
                    self._RenderWindow = object()
                    self.iren = object()

                def close(self):
                    self._closed = True
                    self._RenderWindow = None
                    self.iren = None
                    return super().close()

            w = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(w)
            cast(Any, w).plotter_widget = CleanupPlotter()

            with patch(
                "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.Saliency3D",
                FailedSaliency,
            ):
                w._do_3d_plot(prepared_engine=object(), prepared_channel_count=1)

            visible_labels = [
                label.text()
                for label in w.findChildren(QLabel)
                if not label.isHidden() and label.text()
            ]
            assert any(
                "Saliency could not be rendered" in text for text in visible_labels
            )
            assert all(
                "private scene preparation detail" not in text
                for text in visible_labels
            )

    def test_exact_3d_plot_ignores_deleted_widget(self, qtbot):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from PyQt6.QtWidgets import QWidget

            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            w = Saliency3DPlotWidget(parent=None)
            plotter = QWidget()
            cast(Any, w).plotter_widget = plotter
            cast(Any, w)._engine_request_id = 1
            w.deleteLater()
            qtbot.waitUntil(lambda: sip.isdeleted(w), timeout=1000)

            with patch(
                "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.Saliency3D",
                side_effect=AssertionError("deleted widgets must not render"),
            ):
                w._do_3d_plot_if_alive(
                    1,
                    plotter,
                    prepared_engine=object(),
                    prepared_channel_count=1,
                )

    def test_superseded_3d_request_cannot_render_into_newer_plotter(self, qtbot):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from PyQt6.QtWidgets import QWidget

            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

            widget = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(widget)
            old_plotter = QWidget()
            newer_plotter = QWidget()
            cast(Any, widget)._engine_request_id = 2
            cast(Any, widget).plotter_widget = newer_plotter
            widget.plot_layout.addWidget(newer_plotter)

            with patch(
                "XBrainLab.ui.panels.visualization.saliency_views."
                "plot_3d_view.Saliency3D"
            ) as renderer:
                widget._do_3d_plot_if_alive(
                    1,
                    old_plotter,
                    prepared_engine=object(),
                    prepared_channel_count=1,
                )

            renderer.assert_not_called()
            assert widget.plotter_widget is newer_plotter
            assert widget.plot_layout.indexOf(newer_plotter) >= 0

    def test_do_3d_plot_passes_exact_prepared_engine_to_scene(self, qtbot):
        with patch(
            "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.pyvistaqt"
        ):
            from PyQt6.QtWidgets import QWidget

            from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
                Saliency3DPlotWidget,
            )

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

            w = Saliency3DPlotWidget(parent=None)
            qtbot.addWidget(w)
            cast(Any, w).plotter_widget = QWidget()

            with patch(
                "XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view.Saliency3D",
                SuccessfulSaliency,
            ):
                w._do_3d_plot(
                    prepared_engine=engine,
                    prepared_channel_count=2,
                )

        assert captured_kwargs["prepared_engine"] is engine
        assert captured_kwargs["prepared_channel_count"] == 2
        assert captured_kwargs["plotter"] is w.plotter_widget
        assert w.scene_controls.isHidden() is False

    def test_3d_head_plot_keeps_full_pixel_stable_xyz_widget_across_repeated_builds(
        self,
    ):
        from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_head import (
            Saliency3D,
        )

        class RepresentationStub:
            def __init__(self):
                self.anchor = ""
                self.size = ()
                self.padding = ()
                self.renderer: object | None = None
                self.build_count = 0

            def AnchorToUpperRight(self):
                self.anchor = "upper-right"

            def SetSize(self, *size):
                self.size = size

            def SetPadding(self, *padding):
                self.padding = padding

            def BuildRepresentation(self):
                self.build_count += 1

        class CameraOrientationWidgetStub:
            expected_interactor = None

            def __init__(self):
                self.representation = RepresentationStub()
                self.process_events = True
                self.keypress_activation = True
                self.interactor = None
                self.parent_renderer = None
                self.default_renderer = None
                self.current_renderer = None
                self.animate = None
                self.enabled = False
                self.square_resize_count = 0

            def GetRepresentation(self):
                return self.representation

            def ProcessEventsOff(self):
                self.process_events = False

            def KeyPressActivationOff(self):
                self.keypress_activation = False

            def SetInteractor(self, interactor):
                self.interactor = interactor

            def SetParentRenderer(self, renderer):
                self.parent_renderer = renderer

            def SetDefaultRenderer(self, renderer):
                self.default_renderer = renderer

            def SetCurrentRenderer(self, renderer):
                self.current_renderer = renderer

            def SetAnimate(self, animate):
                self.animate = animate

            def On(self):
                self.enabled = True
                self.interactor = self.expected_interactor
                self.default_renderer = object()
                self.representation.renderer = self.default_renderer

            def GetInteractor(self):
                return self.interactor

            def GetDefaultRenderer(self):
                return self.default_renderer

            def SquareResize(self):
                self.square_resize_count += 1

        class PlotterStub:
            def __init__(self):
                self.slider_ranges = []
                self.camera = MagicMock()
                self.interactor = object()  # Qt wrapper: must never reach VTK.
                self.iren = SimpleNamespace(interactor=object())
                self.renderer = object()
                self.camera_widgets = []
                self.camera_widget_calls = []
                self.clear_camera_widget_calls = 0
                self.render_calls = 0

            def add_camera_orientation_widget(self, **kwargs):
                widget = CameraOrientationWidgetStub()
                widget.SetParentRenderer(self.renderer)
                widget.SetAnimate(kwargs["animate"])
                widget.On()
                self.camera_widget_calls.append(kwargs)
                self.camera_widgets.append(widget)
                return widget

            def clear_camera_widgets(self):
                self.clear_camera_widget_calls += 1

            def render(self):
                self.render_calls += 1

            def add_slider_widget(self, **kwargs):
                self.slider_ranges.append(kwargs["rng"])

            def add_checkbox_button_widget(self, *_args, **_kwargs):
                pass

            def add_text(self, *_args, **_kwargs):
                pass

            def add_mesh(self, *_args, **_kwargs):
                return object()

            def add_scalar_bar(self, *_args, **_kwargs):
                pass

            def update_scalar_bar_range(self, *_args, **_kwargs):
                pass

            def show_bounds(self, *_args, **_kwargs):
                pass

        saliency = Saliency3D.__new__(Saliency3D)
        saliency.engine = MagicMock()
        saliency.engine.saliency = np.zeros((3, 24))
        saliency.engine.saliency_cap = object()
        saliency.engine.brain_scaled = object()
        saliency.engine.scalar_bar_range = [0.0, 1.0]
        saliency.engine.time_range_seconds = (-0.2, 0.72)
        saliency.engine.initial_time_seconds = -0.2
        saliency.plotter = PlotterStub()
        saliency.show_electrodes = True
        saliency.show_head = True
        saliency.chs = []
        cast(Any, saliency).cmap = "coolwarm"
        CameraOrientationWidgetStub.expected_interactor = (
            saliency.plotter.iren.interactor
        )

        saliency.get_3d_head_plot()
        saliency.get_3d_head_plot()

        assert saliency.plotter.slider_ranges == []
        assert saliency.plotter.camera_widget_calls == [
            {"animate": False},
            {"animate": False},
        ]
        assert [
            (
                widget.representation.anchor,
                widget.representation.size,
                widget.representation.padding,
                widget.process_events,
                widget.keypress_activation,
                widget.GetInteractor(),
                widget.parent_renderer,
                widget.GetDefaultRenderer() is not saliency.plotter.renderer,
                widget.representation.renderer is widget.GetDefaultRenderer(),
                widget.representation.build_count,
                widget.animate,
                widget.enabled,
                widget.square_resize_count,
            )
            for widget in saliency.plotter.camera_widgets
        ] == [
            (
                "upper-right",
                (112, 112),
                (16, 16),
                False,
                False,
                saliency.plotter.iren.interactor,
                saliency.plotter.renderer,
                True,
                True,
                1,
                False,
                True,
                1,
            ),
            (
                "upper-right",
                (112, 112),
                (16, 16),
                False,
                False,
                saliency.plotter.iren.interactor,
                saliency.plotter.renderer,
                True,
                True,
                1,
                False,
                True,
                1,
            ),
        ]
        assert saliency.plotter.clear_camera_widget_calls == 2
        assert saliency.plotter.render_calls == 4

    def test_3d_widget_coalesces_orientation_refresh_after_resize(self, qtbot):
        from PyQt6.QtWidgets import QWidget

        from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
            Saliency3DPlotWidget,
        )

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
        from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_head import (
            Saliency3D,
        )

        class CameraStub:
            def __init__(self, calls):
                self.calls = calls

            def zoom(self, amount):
                self.calls.append(("camera.zoom", amount))

        class PlotterStub:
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
                return MagicMock()

            def clear_camera_widgets(self):
                pass

            def add_slider_widget(self, **_kwargs):
                pass

            def add_checkbox_button_widget(self, *_args, **_kwargs):
                pass

            def add_text(self, *_args, **_kwargs):
                pass

            def add_mesh(self, *_args, **_kwargs):
                self.calls.append(("add_mesh", None))
                return object()

            def add_scalar_bar(self, *_args, **_kwargs):
                pass

            def update_scalar_bar_range(self, *_args, **_kwargs):
                pass

            def reset_camera(self):
                self.calls.append(("reset_camera", None))

            def show_bounds(self, *_args, **_kwargs):
                raise AssertionError("3D saliency should not display debug bounds")

        saliency = Saliency3D.__new__(Saliency3D)
        saliency.engine = MagicMock()
        saliency.engine.saliency = np.zeros((3, 24))
        saliency.engine.saliency_cap = object()
        saliency.engine.brain_scaled = object()
        saliency.engine.scalar_bar_range = [0.0, 1.0]
        saliency.plotter = PlotterStub()
        saliency.show_electrodes = True
        saliency.show_head = True
        saliency.chs = []
        cast(Any, saliency).cmap = "coolwarm"

        result = saliency.get_3d_head_plot()

        assert result is saliency.plotter
        calls = saliency.plotter.calls
        first_reset = calls.index(("reset_camera", None))
        assert first_reset > max(
            index for index, call in enumerate(calls) if call[0] == "add_mesh"
        )
        assert calls[first_reset + 1 : first_reset + 3] == [
            ("camera_position", "xy"),
            ("camera.zoom", 0.9),
        ]
