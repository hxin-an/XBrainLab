"""Isolate native rendering for tests that inspect commands at the panel/view boundary."""

from contextlib import ExitStack, contextmanager
from typing import Any, cast
from unittest.mock import MagicMock, patch

import numpy as np
from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QWidget

from XBrainLab.backend.application import (
    ApplicationService,
    SaliencyRenderData,
    SaliencyRenderPublication,
)
from XBrainLab.backend.application.saliency_render_work import (
    SaliencyRenderWorkController,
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
