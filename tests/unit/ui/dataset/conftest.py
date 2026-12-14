"""Small Qt host for tests that exercise the Dataset page with a real Study."""

import pytest


@pytest.fixture
def dataset_window(qtbot):
    from PyQt6.QtWidgets import QMainWindow

    from XBrainLab.backend.application.runtime import (
        get_initialized_application_service,
    )
    from XBrainLab.backend.study import Study

    class DatasetWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            self.study = Study()

    window = DatasetWindow()
    qtbot.addWidget(window)
    yield window
    service = get_initialized_application_service(window.study)
    if service is not None:
        service.close()


@pytest.fixture
def dataset_panel(qtbot, dataset_window):
    from XBrainLab.ui.panels.dataset.panel import DatasetPanel

    panel = DatasetPanel(parent=dataset_window)
    qtbot.addWidget(panel)
    return panel
