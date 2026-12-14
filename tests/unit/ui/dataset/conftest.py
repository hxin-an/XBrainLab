"""Small Qt host for tests that exercise the Dataset page with a real Study."""

import pytest


@pytest.fixture
def dataset_window(qtbot):
    from tests.unit.ui.panel_support import StudyWindow
    from XBrainLab.backend.study import Study

    window = StudyWindow(Study())
    qtbot.addWidget(window)
    yield window
    window.close_service()


@pytest.fixture
def dataset_panel(qtbot, dataset_window):
    from XBrainLab.ui.panels.dataset.panel import DatasetPanel

    panel = DatasetPanel(parent=dataset_window)
    qtbot.addWidget(panel)
    return panel
