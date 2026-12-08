"""Isolate native rendering for tests that inspect commands at the panel/view boundary."""

from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QWidget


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
