"""Isolate native rendering for tests that inspect commands at the panel/view boundary."""

from contextlib import ExitStack, contextmanager
from typing import Any, cast
from unittest.mock import MagicMock, patch

import numpy as np
from PyQt6.QtCore import pyqtSignal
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
from XBrainLab.backend.application.saliency_render_work import (
    SaliencyRenderWorkController,
)
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
)
from XBrainLab.backend.application.view_publication import ApplicationViewStore
from XBrainLab.backend.training.state import TrainingReadBoundary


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


def panel_render_service():
    """Use application ownership and inject detached data in place of a trained model."""
    service = cast(Any, ApplicationService())
    service.get_view_publication = MagicMock(return_value=None)
    service.get_saliency_render = MagicMock(side_effect=render_publication)
    service.saliency_render_work = SaliencyRenderWorkController(
        registry=service.owned_work, publish=service.get_saliency_render
    )
    return service


class _RenderViewSpy(QWidget):
    class_selected = pyqtSignal(object)
    render_terminal = pyqtSignal(int, int, str)
    scene_controls_changed = pyqtSignal()
    active_render_generation = None
    active_render_publication_generation = None

    def __init__(self, parent=None):
        super().__init__(parent)
        self.show_error = MagicMock()
        self.show_message = MagicMock()
        self.set_saliency_coverage = MagicMock()
        self.set_render_commit_guard = MagicMock()
        self.update_plot = MagicMock()
        self.select_class_key = MagicMock()
        self.reset_view = MagicMock()
        self.invalidate_render_publication = MagicMock()
        self.begin_render_shutdown = MagicMock()
        self.cancel_render_shutdown = MagicMock()
        self.native_render_work_idle = MagicMock(return_value=True)
        self.finalize_native_render_resources = MagicMock(return_value=True)
        self.native_render_resources_finalized = MagicMock(return_value=True)


@contextmanager
def isolated_render_views(*, real_3d=False):
    from XBrainLab.ui.panels.visualization import panel

    names = [
        "SaliencyMapWidget",
        "SaliencySpectrogramWidget",
        "SaliencyTopographicMapWidget",
    ]
    if not real_3d:
        names.append("Saliency3DPlotWidget")
    with ExitStack() as stack:
        for name in names:
            stack.enter_context(patch.object(panel, name, _RenderViewSpy))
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
        self.close_calls = self.delete_later_calls = 0
        self.failure = failure
        self._closed = False
        self._RenderWindow = object()
        self.iren = object()
        self.renderer = object()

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
