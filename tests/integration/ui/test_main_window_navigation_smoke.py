"""Main-window navigation and panel-structure smoke tests via pytest-qt.

These tests launch a headless ``MainWindow`` (backed by a real ``Study``)
and drive controls through ``qtbot``. They do not execute the product data or
training workflow. They validate:

* Panel navigation via button clicks
* Training panel widget presence
* AI assistant dock toggle
* Status-bar updates on panel switch
"""

from __future__ import annotations

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QPushButton

from XBrainLab.ui.components.assistant_runtime_lifecycle import (
    RuntimeActivationResult,
    RuntimeActivationStatus,
)
from XBrainLab.ui.panels.dataset.panel import DatasetPanel
from XBrainLab.ui.panels.evaluation.panel import EvaluationPanel
from XBrainLab.ui.panels.preprocess.panel import PreprocessPanel
from XBrainLab.ui.panels.training.panel import TrainingPanel
from XBrainLab.ui.panels.visualization.panel import VisualizationPanel

EXPECTED_NAV_TEXTS = [
    "Dataset",
    "Preprocess",
    "Training",
    "Evaluation",
    "Visualization",
]
EXPECTED_PANEL_TYPES = [
    DatasetPanel,
    PreprocessPanel,
    TrainingPanel,
    EvaluationPanel,
    VisualizationPanel,
]
EXPECTED_VISUALIZATION_TABS = [
    "Saliency Map",
    "Spectrogram",
    "Topographic Map",
    "3D Plot",
]


def _click(qtbot, btn: QPushButton):
    """Convenience wrapper for mouseClick on a button."""
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)


def _assert_selected(window, index):
    assert window.stack.currentIndex() == index
    assert [i for i, button in enumerate(window.nav_btns) if button.isChecked()] == [
        index
    ]
    assert type(window.stack.currentWidget()) is EXPECTED_PANEL_TYPES[index]


def _tab_texts(tab_widget):
    return [tab_widget.tabText(index) for index in range(tab_widget.count())]


def _wait_for_panel(qtbot, test_app, index: int) -> None:
    qtbot.waitUntil(
        lambda: index in test_app._loaded_panel_indices,
        timeout=5_000,
    )


def _assert_unique_tab_owner(page, expected_labels, *tab_widgets) -> None:
    owners = [tabs for tabs in tab_widgets if tabs.indexOf(page) >= 0]
    assert len(owners) == 1
    owner = owners[0]
    assert owner.tabText(owner.indexOf(page)) in expected_labels


@pytest.mark.parametrize("path", [(0,), (1,), (2,), (3,), (4,), (3, 0)])
def test_click_nav_buttons(test_app, qtbot, path):
    """Check cold navigation, reselecting Dataset and returning after Evaluation."""
    assert [button.text() for button in test_app.nav_btns] == EXPECTED_NAV_TEXTS
    _assert_selected(test_app, 0)
    for index in path:
        _click(qtbot, test_app.nav_btns[index])
        _wait_for_panel(qtbot, test_app, index)
        _assert_selected(test_app, index)


def test_script_button_opens_the_empty_study_preview(test_app, qtbot):
    from XBrainLab.ui.dialogs.python_script_dialog import PythonScriptDialog

    button = test_app.script_btn
    assert button.text() == "Python Script"
    assert button.height() == test_app.ai_btn.height()
    assert test_app.top_bar_layout.indexOf(
        button
    ) + 1 == test_app.top_bar_layout.indexOf(test_app.ai_btn)
    button.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.keyClick(button, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: test_app.findChild(PythonScriptDialog) is not None)
    dialog = test_app.findChild(PythonScriptDialog)
    assert dialog is not None and dialog.isVisible()
    assert "def build_session():" in dialog.preview.toPlainText()
    assert dialog.run_button.isEnabled()
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.isVisible()


class TestAIAssistantDock:
    """Tests for the AI Assistant toggle button and dock widget."""

    def test_toggle_ai_dock(self, test_app, qtbot, monkeypatch):
        """Toggling the AI button should change its checked state."""

        test_app.init_agent()
        runtime = test_app.agent_manager.assistant_runtime
        monkeypatch.setattr(runtime, "load_config", lambda: object())
        monkeypatch.setattr(
            runtime,
            "activate",
            lambda _config: RuntimeActivationResult(
                RuntimeActivationStatus.STARTED,
            ),
        )
        _click(qtbot, test_app.ai_btn)
        qtbot.waitUntil(test_app.agent_manager.chat_dock.isVisible, timeout=5_000)
        assert test_app.ai_btn.isChecked()
        assert test_app.agent_manager.chat_dock.isVisible()
        _click(qtbot, test_app.ai_btn)
        qtbot.waitUntil(
            lambda: not test_app.agent_manager.chat_dock.isVisible(), timeout=5_000
        )
        assert not test_app.ai_btn.isChecked()
        assert not test_app.agent_manager.chat_dock.isVisible()


class TestPanelWidgets:
    """Verify that key widgets exist inside each panel."""

    def test_panel_types_match_stack_order(self, test_app, qtbot):
        for index in range(test_app.stack.count()):
            test_app.switch_page(index)
            _wait_for_panel(qtbot, test_app, index)

        panels = [
            test_app.stack.widget(index) for index in range(test_app.stack.count())
        ]

        assert [type(panel) for panel in panels] == EXPECTED_PANEL_TYPES
        assert panels == [
            test_app.dataset_panel,
            test_app.preprocess_panel,
            test_app.training_panel,
            test_app.evaluation_panel,
            test_app.visualization_panel,
        ]

    def test_evaluation_panel_tabs(self, test_app, qtbot):
        _click(qtbot, test_app.nav_btns[3])
        _wait_for_panel(qtbot, test_app, 3)
        ep = test_app.evaluation_panel
        _assert_unique_tab_owner(
            ep.metrics_tab,
            {"Metrics Summary", "Metrics"},
            ep.bottom_tabs,
            ep.chart_tabs,
        )
        _assert_unique_tab_owner(
            ep.summary_tab,
            {"Model Summary", "Model"},
            ep.bottom_tabs,
            ep.chart_tabs,
        )

    def test_visualization_panel_tabs(self, test_app, qtbot):
        _click(qtbot, test_app.nav_btns[4])
        _wait_for_panel(qtbot, test_app, 4)
        vp = test_app.visualization_panel
        assert _tab_texts(vp.tabs) == EXPECTED_VISUALIZATION_TABS
