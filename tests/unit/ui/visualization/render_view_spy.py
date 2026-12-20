"""Isolate native rendering for tests that inspect commands at the panel/view boundary."""

from contextlib import ExitStack, contextmanager
from dataclasses import replace
from typing import Any, NamedTuple
from unittest.mock import patch

import numpy as np
from PyQt6.QtWidgets import QLabel, QWidget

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
from XBrainLab.backend.application.results import ChangedState
from XBrainLab.backend.application.state import (
    ActiveTrainingSnapshot,
    ApplicationStateSnapshot,
    RawStateSnapshot,
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
    SaliencyRunCoverageSnapshot,
    TrainingStateSnapshot,
    VisualizationStateSnapshot,
)
from XBrainLab.backend.application.view_publication import ApplicationViewStore
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyStatus,
    TrainingReadBoundary,
)
from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine
from XBrainLab.ui.core.worker import PythonThreadWorker
from XBrainLab.ui.panels.visualization.panel import VisualizationPanel
from XBrainLab.ui.panels.visualization.saliency_views.base_saliency_view import (
    BaseSaliencyView,
)
from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
    Saliency3DPlotWidget,
)


def covered_classes(*classes) -> SaliencyMethodCoverageSnapshot:
    return SaliencyMethodCoverageSnapshot(
        method="Gradient",
        available=True,
        complete=True,
        classes=[
            SaliencyClassCoverageSnapshot(
                index, label, event_code=code, store_key=key, available=True
            )
            for index, (label, code, key) in enumerate(classes)
        ],
    )


def two_fold_saliency_choice(*, event_code=769):
    return {
        "identity": {
            "members": [
                {"plan_index": 0, "run_index": 0},
                {"plan_index": 1, "run_index": 0},
            ]
        },
        "display_name": "All Folds",
        "run_label": "Run 1 (Summary)",
        "methods": ["Gradient"],
        "source_split": "test",
        "fold_count": 2,
        "classes": [
            {
                "class_index": 0,
                "display_name": "left",
                "event_code": event_code,
                "store_key": 0,
            }
        ],
    }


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


def visualization_result(
    *coverages: SaliencyRunCoverageSnapshot,
    diagnostics: dict[str, Any] | None = None,
    raw_files: tuple[str, ...] = (),
    saliency_available: bool = True,
    training_is_running: bool = False,
    status: PostTrainingSaliencyStatus | None = None,
    params: dict[str, Any] | None = None,
) -> CommandResult:
    state = replace(
        ApplicationStateSnapshot.empty(),
        training=TrainingStateSnapshot(is_running=training_is_running),
        active_training=ActiveTrainingSnapshot(is_running=training_is_running),
        raw=RawStateSnapshot(
            loaded=bool(raw_files),
            count=len(raw_files),
            files=list(raw_files),
        ),
        visualization=VisualizationStateSnapshot(
            saliency_available=saliency_available,
            saliency_coverage=list(coverages),
            post_training_saliency=status or PostTrainingSaliencyStatus.idle(),
            saliency_params=params or {},
            saliency_configured=bool(params),
        ),
    )
    return CommandResult.success_result(
        "visualize",
        "Visualization ready",
        state,
        ChangedState(),
        diagnostics=diagnostics or {},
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
    panel._sync_result_choices()
    return publication


def assert_empty_run_selection(panel):
    assert panel.plan_combo.count() == 0
    assert panel.plan_combo.placeholderText() == "Select a fold"
    assert panel.plan_combo.currentIndex() == -1
    assert not panel.plan_combo.isEnabled()
    assert panel.run_combo.count() == 0
    assert not panel.subject_combo.isEnabled()


def wait_for_plot(qtbot, panel, current_widget):
    qtbot.waitUntil(
        lambda: len(current_widget.frames) == 1 and panel.native_render_work_idle(),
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


def scalp_data():
    return replace(
        render_data(),
        channel_names=("C3", "C4", "Fz"),
        channel_positions=((-0.04, 0, 0.08), (0.04, 0, 0.08), (0, 0.04, 0.08)),
        saliency_by_class={0: np.ones((1, 3, 3))},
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
    service.saliency_render.publish = render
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


def record_render_requests(panel, render=None) -> list[SaliencyRenderRequest]:
    """Observe the raw requests reaching the real service's publication boundary."""
    publisher = render_service(panel).saliency_render
    provide = render or publisher.publish
    requests = []

    def publish(request):
        requests.append(request)
        return provide(request)

    publisher.publish = publish
    return requests


def current_view(panel):
    widget = panel.tabs.currentWidget()
    assert isinstance(widget, (BaseSaliencyView, Saliency3DPlotWidget))
    return widget


@contextmanager
def expect_unavailable_views(panel):
    """Clearing a publication must invalidate work and visibly replace stale content."""
    method = "invalidate_render_publication"
    views = (panel.tab_map, panel.tab_spectro, panel.tab_topo, panel.tab_3d)
    with ExitStack() as stack:
        calls = [
            stack.enter_context(patch.object(view, method, wraps=getattr(view, method)))
            for view in views
        ]
        yield
        for view, call in zip(views, calls, strict=True):
            call.assert_called_once_with()
            assert view.active_render_publication_generation is None
            assert displayed_message(view) == (
                "Saliency coverage is unavailable because application state could not be verified."
            )


def observe_render_view(view):
    """Keep the actual Qt view and its signals. Stop only native plot submission."""
    view.frames = []

    def submit(publication, absolute, **options):
        assert isinstance(publication, SaliencyRenderPublication)
        view.frames.append(PlotFrame(publication, absolute, options))

    view.update_plot = submit


class PlotFrame(NamedTuple):
    publication: SaliencyRenderPublication
    absolute: bool
    options: dict[str, object]


@contextmanager
def queued_render(panel):
    """Hold the actual worker and check that the panel owns its submission."""
    queued = []
    with patch.object(
        PythonThreadWorker, "start", lambda worker: queued.append(worker)
    ):
        yield
    [worker] = queued
    assert worker is panel._saliency_render_job.worker


def displayed_message(view):
    """Read the visible status from the actual 2D or 3D view."""
    if isinstance(view, BaseSaliencyView):
        label = view.error_label
    else:
        assert isinstance(view, Saliency3DPlotWidget)
        assert view.plot_layout.count() == 1
        item = view.plot_layout.itemAt(0)
        assert item is not None
        label = item.widget()
        assert isinstance(label, QLabel)
    assert label.isVisibleTo(view)
    return label.text()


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
