"""Shared real window and study before the first panel is requested."""

from unittest.mock import patch

import pytest


@pytest.fixture
def lazy_window(qapp):
    from PyQt6 import sip

    from XBrainLab.backend.study import Study
    from XBrainLab.ui.main_window import MainWindow

    with (
        patch.object(MainWindow, "_schedule_startup_prewarm"),
        patch.object(MainWindow, "_schedule_initial_panel_load"),
        patch.object(MainWindow, "apply_vscode_theme"),
    ):
        window = MainWindow(Study())
    yield window
    if not sip.isdeleted(window):
        window.close()
        window.deleteLater()
