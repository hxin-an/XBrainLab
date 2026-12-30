"""A Study host for individual panels and checked Qt table access."""

from contextlib import closing, contextmanager

from PyQt6.QtWidgets import QMainWindow, QTableWidget, QTableWidgetItem

from XBrainLab.backend.application.runtime import (
    get_application_service,
    get_initialized_application_service,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui.application_capabilities import ApplicationUiRuntime


class StudyWindow(QMainWindow):
    def __init__(self, study: Study):
        super().__init__()
        self.study = study
        self.application_runtime = ApplicationUiRuntime(study)

    def close_service(self):
        service = get_initialized_application_service(self.study)
        if service is not None:
            service.close()


def table_item(table: QTableWidget, row: int, column: int) -> QTableWidgetItem:
    item = table.item(row, column)
    assert item is not None, f"Missing table cell ({row}, {column})"
    return item


@contextmanager
def training_sidebar(qtbot, study):
    """Run with production ports and release the panel before closing the service."""
    from XBrainLab.ui.panels.training.panel import TrainingPanel

    window = StudyWindow(study)
    qtbot.addWidget(window)
    with (
        closing(get_application_service(study)),
        closing(TrainingPanel(window)) as panel,
    ):
        window.setCentralWidget(panel)
        yield panel.sidebar


@contextmanager
def forbid_calls(owner, *methods):
    """Fail after Qt returns control, even for swallowed exceptions in slots."""
    from pytest import MonkeyPatch

    unexpected = []
    with MonkeyPatch.context() as scoped:
        for method in methods:
            scoped.setattr(
                owner,
                method,
                lambda *a, _name=method, **kw: unexpected.append((_name, a, kw)),
            )
        yield
    assert not unexpected
