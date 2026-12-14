"""Isolate native rendering for tests that inspect commands at the panel/view boundary."""

from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

import numpy as np
from PyQt6.QtWidgets import QWidget

from XBrainLab.backend.application import (
    ApplicationService,
    ApplicationViewPublication,
    CommandResult,
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublication,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
)
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
)
from XBrainLab.backend.application.view_publication import ApplicationViewStore
from XBrainLab.backend.training.state import TrainingReadBoundary
from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine
from XBrainLab.ui.panels.visualization.panel import VisualizationPanel
from XBrainLab.ui.panels.visualization.saliency_views.base_saliency_view import (
    BaseSaliencyView,
)
from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
    Saliency3DPlotWidget,
)


def method_coverage(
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


def publish_panel_state(
    panel,
    result: CommandResult,
    *,
    publication: ApplicationViewPublication | None = None,
) -> ApplicationViewPublication:
    """Install one exact application publication and populate its selectors."""
    assert isinstance(result.state, ApplicationStateSnapshot)
    publication = (
        publication
        or ApplicationViewStore(
            result.state,
            TrainingReadBoundary.no_trainer(),
        ).read()
    )
    assert panel._accept_application_publication(publication) is True
    panel.last_application_query = result
    panel._application_summary_dirty = False
    with patch.object(panel, "on_update"):
        panel.refresh_combos()
    return publication


def wait_for_plot(qtbot, panel, current_widget):
    qtbot.waitUntil(
        lambda: current_widget.update_plot.call_count == 1
        and panel.native_render_work_idle(),
        timeout=3000,
    )


def render_data(method="Gradient"):
    return SaliencyRenderData(
        method=method,
        saliency_by_class={0: np.ones((1, 2, 3))},
        class_map=((0, "left"),),
        event_ids={"left": 0},
        channel_names=("C3", "C4"),
        channel_positions=((-0.04, 0.0, 0.08), (0.04, 0.0, 0.08)),
        sfreq=128.0,
        tmin=0.0,
    )


def render_publication(request):
    return SaliencyRenderPublication(
        request=request,
        generation=request.publication_generation,
        training_generation=4,
        data=render_data(request.method),
    )


def panel_render_service(render=render_publication):
    """Use application ownership and inject detached data in place of a trained model."""
    service = ApplicationService()
    service.get_view_publication = MagicMock(return_value=None)
    service.get_saliency_render = MagicMock(side_effect=render)
    service.saliency_render_work._publish = service.get_saliency_render
    return service


def render_panel(qtbot, *, parent=None, render=render_publication):
    service = panel_render_service(render)
    panel = VisualizationPanel(
        parent=parent,
        query_port=service,
        publication_port=service,
        action_port=service,
    )
    if qtbot is not None:
        qtbot.addWidget(panel)
    return panel


def render_service(panel: VisualizationPanel) -> ApplicationService:
    service = panel._query_port
    assert isinstance(service, ApplicationService)
    assert panel._action_port is service
    return service


def spy(method: object) -> MagicMock:
    assert isinstance(method, MagicMock)
    return method


def current_view(panel):
    widget = panel.tabs.currentWidget()
    assert isinstance(widget, (BaseSaliencyView, Saliency3DPlotWidget))
    return widget


@contextmanager
def expect_view_calls(panel, method):
    """Only observe lifecycle calls for the action under test, on all four views."""
    with ExitStack() as stack:
        calls = [
            stack.enter_context(patch.object(view, method, wraps=getattr(view, method)))
            for view in (panel.tab_map, panel.tab_spectro, panel.tab_topo, panel.tab_3d)
        ]
        yield
        for call in calls:
            call.assert_called_once_with()


def _observed_view(widget):
    """Keep the real Qt view and signals. Only native plot submission is controlled."""

    class ObservedView(widget):
        # A test can stage an in-flight native submission without Matplotlib or VTK.
        active_render_generation = None
        active_render_publication_generation = None

        def __init__(self, parent=None):
            super().__init__(parent)
            self.update_plot = MagicMock(spec=self.update_plot)
            for name in ("show_message", "show_error"):
                method = getattr(self, name)
                setattr(self, name, MagicMock(spec=method, wraps=method))

    return ObservedView


@contextmanager
def isolated_render_views():
    from XBrainLab.ui.panels.visualization import panel

    with patch.multiple(
        panel,
        SaliencyMapWidget=_observed_view(panel.SaliencyMapWidget),
        SaliencySpectrogramWidget=_observed_view(panel.SaliencySpectrogramWidget),
        SaliencyTopographicMapWidget=_observed_view(panel.SaliencyTopographicMapWidget),
        Saliency3DPlotWidget=_observed_view(panel.Saliency3DPlotWidget),
    ):
        yield


def single_channel_publication(
    *,
    method: str = "Gradient",
    class_names: tuple[str, ...] = ("left",),
    class_keys: tuple[object, ...] | None = None,
    generation: int = 2,
    training_generation: int = 4,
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
        training_generation=training_generation,
        data=data,
    )


class NativeInteractor(QWidget):
    """Track native close separately from Qt wrapper disposal."""

    def __init__(self, widget, *, failure=None):
        super().__init__(widget.plot_container)
        widget.plot_layout.addWidget(self)
        widget.plotter_widget = self
        self.camera_resets = 0
        self.close_calls = self.delete_later_calls = 0
        self.failure = failure
        self._closed = False
        self._RenderWindow = object()
        self.iren = object()
        self.renderer = object()

    def reset_camera(self):
        self.camera_resets += 1

    def release_handles(self):
        self._closed = True
        self._RenderWindow = self.iren = self.renderer = None

    def close(self):
        self.close_calls += 1
        if self.failure == "close":
            raise RuntimeError("native close failed")
        if self.failure != "unverified":
            self.release_handles()
        return True

    def deleteLater(self):
        self.delete_later_calls += 1
        if self.failure == "release":
            raise RuntimeError("wrapper release failed")
        super().deleteLater()


def load_test_meshes(engine: Saliency3DEngine) -> None:
    import pyvista as pv

    head = pv.Sphere(radius=0.1)
    brain = pv.Sphere(radius=0.08)
    assert isinstance(head, pv.PolyData)
    assert isinstance(brain, pv.PolyData)
    engine.head_mesh = engine.head_scaled = head
    engine.brain_mesh = engine.brain_scaled = brain


class HeadPlotter:
    def add_mesh(self, *_args, **_kwargs):
        return object()

    def add_scalar_bar(self, *_args, **_kwargs):
        pass

    def update_scalar_bar_range(self, *_args, **_kwargs):
        pass

    def add_slider_widget(self, **_kwargs):
        raise AssertionError("The 3D slider belongs to Qt")

    def show_bounds(self, *_args, **_kwargs):
        raise AssertionError("3D saliency should not display debug bounds")


class RecordingInteractor(QWidget, HeadPlotter):
    """Exercise real scene preparation and Qt ownership up to the OpenGL boundary."""

    def __init__(self, parent):
        super().__init__(parent)
        self.frames: list[np.ndarray] = []
        self.interactor = self

    def Initialize(self):
        pass

    def add_mesh(self, mesh, **options):
        if "scalars" in options:
            self.frames.append(mesh[options["scalars"]].copy())
        from vtkmodules.vtkRenderingCore import vtkActor

        return vtkActor()

    def clear(self):
        pass

    def render(self, *_args, **_kwargs):
        pass

    def clear_camera_widgets(self):
        pass

    def close(self) -> bool:
        self._closed = True
        self._RenderWindow = self.iren = None
        return super().close()
