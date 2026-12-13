"""Product regressions for the Assistant dock toolbar."""

from __future__ import annotations

from itertools import combinations
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest
from PyQt6.QtCore import QSize, Qt
from PyQt6.QtWidgets import QDockWidget, QLabel, QMainWindow, QPushButton

from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingReadBoundary,
    TrainingRunIdentity,
    TrainingStateToken,
    TrainingTerminalOutcome,
)
from XBrainLab.ui.chat.assistant_dock import AssistantDockTitleBar, AssistantDockView
from XBrainLab.ui.components.agent_manager import AgentManager


@pytest.fixture
def study(request, monkeypatch):
    study = Study()
    if getattr(request, "param", "available") == "stale":
        # A previous trainer reported completion after the active trainer changed.
        manager = study.training_manager
        boundary = TrainingReadBoundary(
            "current", TrainingStateToken(generation=2, stable=True)
        )
        terminal = TrainingTerminalOutcome(
            state=TrainingOutcomeState.COMPLETED,
            run=TrainingRunIdentity(trainer_id="previous", run_id=1),
        )
        monkeypatch.setattr(manager, "capture_training_read_boundary", lambda: boundary)
        monkeypatch.setattr(manager, "get_training_terminal_outcome", lambda: terminal)
        monkeypatch.setattr(manager, "get_post_training_saliency_status", lambda: None)
    return study


@pytest.fixture
def assistant_manager(qtbot, monkeypatch, study):
    main_window = cast(Any, QMainWindow())
    main_window.ai_btn = QPushButton(main_window)
    qtbot.addWidget(main_window)
    manager = AgentManager(main_window, study)
    monkeypatch.setattr(manager, "retry_local_assistant", Mock())
    manager.init_ui()
    try:
        yield manager
    finally:
        manager.close()
        manager.application_service.close()


@pytest.fixture
def dock(assistant_manager):
    dock = assistant_manager.chat_dock
    assert isinstance(dock, AssistantDockView)
    return dock


def test_assistant_dock_title_and_status(assistant_manager, dock):
    assert assistant_manager.chat_panel is dock.chat_panel
    features = dock.features()
    assert features & QDockWidget.DockWidgetFeature.DockWidgetClosable
    assert not features & QDockWidget.DockWidgetFeature.DockWidgetMovable
    assert not features & QDockWidget.DockWidgetFeature.DockWidgetFloatable
    assert dock.allowedAreas() == Qt.DockWidgetArea.RightDockWidgetArea
    assert dock.chat_panel.minimumWidth() >= 320
    title = dock.findChild(QLabel, "AssistantDockTitle")
    assert title is not None
    assert title.minimumWidth() >= title.fontMetrics().horizontalAdvance(
        "XBrainLab Assistant"
    )
    assert title.text() == "XBrainLab Assistant"
    title_bar = dock.titleBarWidget()
    assert isinstance(title_bar, AssistantDockTitleBar)
    # The title is the only text widget; status stays on its tooltip/property.
    assert title_bar.findChildren(QLabel) == [title]
    title_bar.set_assistant_status("Local · Ready")
    assert title.toolTip() == "Local · Ready"
    assert title.accessibleDescription() == "Assistant status: Local · Ready"
    assert title_bar.property("assistantState") == "ready"
    dock.chat_panel.retry_local_assistant_requested.emit()
    assistant_manager.retry_local_assistant.assert_called_once_with()
    for obsolete in ("retry_title_btn", "settings_menu", "float_btn"):
        assert not hasattr(assistant_manager, obsolete)


def test_fixed_right_dock_ignores_titlebar_double_click_and_reopens(dock, qtbot):
    dock.window().show()
    dock.show()
    qtbot.mouseDClick(dock.titleBarWidget(), Qt.MouseButton.LeftButton)
    qtbot.wait(10)
    assert not dock.isFloating()
    dock.hide()
    dock.show()
    assert not dock.isFloating()
    assert dock.allowedAreas() == Qt.DockWidgetArea.RightDockWidgetArea


def test_assistant_toolbar_direct_buttons_have_one_accessible_contract(
    dock,
) -> None:
    expected = (
        (
            dock.new_conversation_button,
            "New chat",
            "Clear the assistant conversation without changing the EEG workflow.",
        ),
        (
            dock.settings_button,
            "Assistant settings",
            "Open Assistant settings.",
        ),
        (
            dock.close_button,
            "Hide assistant",
            "Hide the Assistant panel without ending the conversation.",
        ),
    )

    for index, (button, accessible_name, accessible_description) in enumerate(expected):
        assert button is not None
        if index == 0:
            assert button.text() == "+"
            assert button.icon().isNull()
        else:
            assert button.text() == ""
            assert not button.icon().isNull()
        assert button.menu() is None
        assert button.size() == QSize(30, 30)
        assert button.iconSize() == QSize(16, 16)
        assert button.toolTip() == accessible_name
        assert button.accessibleName() == accessible_name
        assert button.accessibleDescription() == accessible_description
        assert button.focusPolicy() == Qt.FocusPolicy.StrongFocus

    settings_button = dock.settings_button
    assert settings_button is not None
    assert settings_button.isCheckable() is False
    assert settings_button.isChecked() is False
    assert settings_button.isDown() is False


def test_assistant_toolbar_narrow_layout_keeps_essential_actions_reachable(
    dock,
    qtbot,
) -> None:
    title_bar = dock.title_bar
    assert title_bar is not None
    title_bar.resize(320, 36)
    title_bar.show()
    title_bar.layout().setGeometry(title_bar.rect())
    title_bar.layout().activate()
    qtbot.wait(10)

    assert title_bar.findChildren(QLabel) == [title_bar.title_label]

    essential = (
        dock.new_conversation_button,
        dock.settings_button,
        dock.close_button,
    )
    assert all(button is not None for button in essential)
    assert all(not button.isHidden() for button in essential)
    assert all(title_bar.rect().contains(button.geometry()) for button in essential)
    assert all(
        not first.geometry().intersects(second.geometry())
        for first, second in combinations(essential, 2)
    )


@pytest.mark.parametrize(
    ("study", "usable"), [("available", True), ("stale", False)], indirect=["study"]
)
def test_assistant_toolbar_buttons_trigger_their_own_actions(
    assistant_manager, dock, qtbot, usable
):
    service = assistant_manager.application_service
    before = service.get_view_publication()
    assert before.usable is usable
    assert before.state.state_reliable is usable
    assert before.state.training_liveness_reliable is usable
    if not usable:
        assert before.state.pipeline_stage == "unavailable"
        assert (
            before.state.training.terminal_outcome.state is TrainingOutcomeState.UNKNOWN
        )
        assert not before.training_history
        assert "training terminal outcome identity" in before.refresh_error
        assert "invalid status contract" in before.refresh_error
    dock.show()
    qtbot.wait(10)

    assistant_manager.chat_controller.add_user_message("hello")
    dock.new_conversation_button.click()
    assert assistant_manager.chat_controller.messages == []

    with patch.object(assistant_manager, "open_settings_dialog") as open_settings:
        dock.settings_button.click()
    open_settings.assert_called_once_with()

    assert dock.isFloating() is False

    dock.close_button.click()
    assert dock.isHidden()
    after = service.get_view_publication()
    assert after.usable is usable
    assert after.refresh_error == before.refresh_error
    assert after.state == before.state
    assert after.training_history == before.training_history
