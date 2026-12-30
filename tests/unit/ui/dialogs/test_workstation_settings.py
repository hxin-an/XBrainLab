"""Exercise the Assistant Settings connection, selection and save boundary."""

from secrets import token_hex
from threading import Event, current_thread, main_thread
from unittest.mock import Mock

import pytest
from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QLineEdit, QPushButton

from tests.assistant_runtime import ready_local_runtime
from tests.unit.ui.components.assistant_lifecycle import (
    RecordingDispatcher,
    RuntimeController,
)
from tests.unit.ui.dialogs.test_model_settings import (
    _FakeDownloadLifecycle,
    _FakeRuntimeLifecycle,
    _loading_snapshot,
    _manager,
    _settings,
)
from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
    AssistantRuntimeSnapshot,
)
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.downloader import ModelDownloadOutcome, ModelDownloadStatus
from XBrainLab.ui.components.assistant_runtime_lifecycle import (
    AssistantRuntimeLifecycle,
    AssistantRuntimeLifecycleState,
)

URL = "http://localhost:8000/v1"


def _choose(dialog, name):
    buttons = dialog.mode_control.findChildren(QPushButton)
    next(button for button in buttons if button.text() == name).click()


@pytest.fixture
def dialog(qtbot):
    config = LLMConfig(device="cpu", local_model_enabled=False)
    lifecycle = _FakeDownloadLifecycle()
    created = _settings(qtbot, config, lifecycle=lifecycle)
    created.show()
    qtbot.waitUntil(lambda: bool(lifecycle.inspection_requests))
    lifecycle.complete_inspection()
    assert created.btn_activate.isEnabled()
    _choose(created, "Workstation")
    return created


def _discovery(monkeypatch, **kwargs):
    discover = Mock(**kwargs)
    monkeypatch.setattr("XBrainLab.llm.core.backends.workstation.list_models", discover)
    return discover


def test_local_install_failure_allows_switch_to_workstation(dialog, modal_alerts):
    _choose(dialog, "Local")
    lifecycle = dialog.download_lifecycle
    lifecycle.complete_inspection(installed=False, runtime_ready=False)
    dialog.local_action_btn.click()
    assert not dialog.mode_control.isEnabled()
    target = lifecycle.active_target
    lifecycle.active_target = None
    lifecycle.idle = True
    lifecycle.failed.emit(
        ModelDownloadOutcome(
            target=target, status=ModelDownloadStatus.FAILED, message="Failed"
        )
    )
    assert modal_alerts
    _choose(dialog, "Workstation")
    assert dialog.connect_btn.isVisible()
    assert dialog.connect_btn.isEnabled()


def test_invalid_server_url_never_dispatches_or_enables(dialog, monkeypatch):
    discover = _discovery(monkeypatch)
    dialog.workstation_url_input.setText(
        "http://user:example@localhost:8000/v1"  # pragma: allowlist secret
    )
    dialog.connect_btn.click()
    discover.assert_not_called()
    assert "example" not in dialog.workstation_status_label.text()
    assert not dialog.btn_activate.isEnabled()
    assert dialog.connect_btn.isEnabled()


def test_connect_then_enable_without_local_install(dialog, qtbot, monkeypatch):
    discover = _discovery(monkeypatch, return_value=["example/one"])
    save = Mock(return_value=True)
    monkeypatch.setattr(LLMConfig, "save_to_file", save)
    assert dialog.workstation_url_input.text() == URL
    assert dialog.workstation_key_input.echoMode() == QLineEdit.EchoMode.Password
    assert not dialog.btn_activate.isEnabled()
    assert not dialog.local_action_btn.isVisible()
    assert not dialog.local_model_combo.isVisible()
    dialog.advanced_toggle.click()
    assert not dialog.check_runtime_btn.isVisible()
    assert not dialog.local_resource_label.isVisible()
    assert dialog.disable_assistant_btn.isVisible()
    dialog.temperature_spin.setValue(0.4)
    token = token_hex(12)
    dialog.workstation_key_input.setText(token)
    discover.assert_not_called()
    dialog.connect_btn.click()
    qtbot.waitUntil(dialog.btn_activate.isEnabled)
    discover.assert_called_once_with(URL, token)
    assert dialog.workstation_status_label.text() == "Connected"
    assert dialog.workstation_status_dot.isVisible()
    assert dialog.workstation_status_label.isVisible()
    assert dialog.workstation_model_combo.currentText() == "example/one"
    assert dialog.btn_activate.text() == "Enable Assistant"
    save.assert_not_called()
    dialog.btn_activate.click()
    save.assert_called_once()
    result = dialog.get_result()
    assert result.inference_mode == "workstation"
    assert result.model_name == "example/one"
    assert result.workstation_url == URL
    assert result.workstation_api_key == token
    assert result.local_model_enabled
    assert result.temperature == 0.4
    assert dialog.workstation_key_input.text() == ""
    assert dialog.download_lifecycle.start_requests == []


def test_retry_multiple_models_and_local_return(dialog, qtbot, monkeypatch):
    long_id = "example/" + "a" * 120
    discover = _discovery(
        monkeypatch, side_effect=[RuntimeError("private detail"), [long_id, "two"]]
    )
    dialog.connect_btn.click()
    qtbot.waitUntil(dialog.connect_btn.isEnabled)
    assert "private detail" not in dialog.workstation_status_label.text()
    assert "Could not" in dialog.workstation_status_label.text()
    assert not dialog.btn_activate.isEnabled()
    dialog.connect_btn.click()
    qtbot.waitUntil(dialog.workstation_model_combo.isEnabled)
    assert dialog.workstation_model_combo.currentIndex() == -1
    assert not dialog.btn_activate.isEnabled()
    dialog.workstation_model_combo.setCurrentIndex(0)
    assert dialog.btn_activate.isEnabled()
    dialog.resize(520, 560)
    qtbot.wait(20)
    assert dialog.settings_body_scroll.horizontalScrollBar().maximum() == 0
    viewport = dialog.settings_body_scroll.viewport()
    for widget in (dialog.connect_btn, dialog.workstation_model_combo):
        assert viewport.rect().contains(widget.mapTo(viewport, widget.rect().center()))
    dialog.workstation_key_input.setText("rotated")
    assert not dialog.btn_activate.isEnabled()
    assert dialog.workstation_model_combo.count() == 0
    _choose(dialog, "Local")
    assert not dialog.workstation_url_input.isVisible()
    assert dialog.local_action_btn.isVisible()
    assert not dialog.btn_activate.isEnabled()
    dialog.download_lifecycle.complete_inspection()
    assert dialog.btn_activate.isEnabled()
    assert discover.call_count == 2


def test_saved_settings_wait_for_explicit_connect(qtbot, monkeypatch):
    discover = _discovery(monkeypatch, return_value=["one", "two"])
    manager = _manager("restart")
    lifecycle = _FakeDownloadLifecycle()
    dialog = _settings(qtbot, manager=manager, lifecycle=lifecycle)
    dialog.show()
    qtbot.waitUntil(lambda: bool(lifecycle.inspection_requests))
    config = LLMConfig(device="cpu").for_workstation(URL, "two", "session")
    lifecycle.complete_inspection(resolved_config=config)
    assert dialog.mode_control.selected_key() == "workstation"
    assert dialog.workstation_key_input.text() == "session"
    assert dialog.workstation_model_combo.placeholderText() == "two"
    assert not dialog.btn_activate.isEnabled()
    assert dialog.restart_assistant_btn.isEnabled()
    assert dialog.disable_assistant_btn.isEnabled()
    discover.assert_not_called()
    dialog.connect_btn.click()
    qtbot.waitUntil(dialog.btn_activate.isEnabled)
    assert dialog.workstation_model_combo.currentText() == "two"
    dialog.workstation_url_input.setText("http://localhost:9000/v1")
    assert dialog.workstation_key_input.text() == ""
    assert not dialog.btn_activate.isEnabled()
    dialog.connect_btn.click()
    qtbot.waitUntil(dialog.workstation_model_combo.isEnabled)
    discover.assert_called_with("http://localhost:9000/v1", "")
    assert not dialog.btn_activate.isEnabled()


@pytest.mark.parametrize(
    ("remote", "title", "action"),
    [
        (False, "Restart Assistant?", "Restart"),
        (True, "Reconnect to workstation?", "Reconnect"),
    ],
)
def test_assistant_recovery_confirmation(
    qtbot, qapp, allow_real_modals, remote, title, action
):
    manager = _manager("restart")
    config = LLMConfig(device="cpu", local_model_enabled=True)
    if remote:
        config = config.for_workstation(URL, "one")
    dialog = _settings(qtbot, config, manager=manager)
    dialog.show()
    prompts = []

    def cancel_with_enter():
        prompt = qapp.activeModalWidget()
        assert prompt is not None
        prompts.append(prompt)
        qtbot.keyClick(prompt, Qt.Key.Key_Return)

    QTimer.singleShot(0, cancel_with_enter)
    dialog.restart_assistant_btn.click()
    assert manager.restart_requests == 0
    (prompt,) = prompts
    assert prompt.windowTitle() == title
    assert prompt.title_label.text() == title
    assert "conversation will be cleared" in prompt.message_label.text()
    assert "Running analyses will continue" in prompt.message_label.text()
    assert prompt.severity_icon_label is None
    assert prompt.confirm_button.text() == action
    assert prompt.cancel_button.x() < prompt.confirm_button.x()
    assert prompt.cancel_button.isDefault()


def test_reconnect_uses_saved_workstation_and_confirms_chat_loss(qtbot, monkeypatch):
    manager = _manager("restart")
    config = LLMConfig(device="cpu", local_model_enabled=True).for_workstation(
        URL, "one"
    )
    dialog = _settings(qtbot, config, manager=manager)
    dialog.show()
    action = dialog.restart_assistant_btn
    assert action.text() == "Reconnect"
    _choose(dialog, "Local")
    assert action.text() == "Restart Assistant"
    assert not action.isEnabled()
    _choose(dialog, "Workstation")
    assert action.isEnabled()

    confirm = Mock(side_effect=[False, True, True])
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation", confirm
    )
    action.click()
    assert manager.restart_requests == 0
    prompt = confirm.call_args.kwargs
    assert prompt["confirm_text"] == "Reconnect"
    assert "saved workstation" in action.toolTip()
    action.click()
    assert manager.restart_requests == 1
    assert action.text() == "Reconnecting…"
    assert "Reconnecting" in dialog.restart_status_label.text()
    assert not action.isEnabled()
    manager.finish_restart(True, "Assistant restarted.")
    assert dialog.restart_status_label.text() == "Reconnected."
    assert action.text() == "Reconnect"
    assert action.isEnabled()
    _choose(dialog, "Local")
    assert not dialog.restart_status_label.isVisible()
    _choose(dialog, "Workstation")
    action.click()
    manager.finish_restart(False, "Workstation unavailable.")
    assert dialog.restart_status_label.text() == "Workstation unavailable."
    assert action.isEnabled()


def test_disable_forgets_session_and_requires_new_discovery(qtbot, monkeypatch):
    manager = _manager("deactivate")
    config = LLMConfig(device="cpu").for_workstation(URL, "one", "session")
    dialog = _settings(qtbot, config, manager=manager)
    discover = _discovery(monkeypatch, return_value=["one"])
    monkeypatch.setattr(dialog, "_confirm_destructive_action", lambda **_: True)
    dialog.connect_btn.click()
    qtbot.waitUntil(dialog.btn_activate.isEnabled)
    dialog.disable_assistant_btn.click()
    manager.assistant_deactivation_finished.emit(True, "Disabled")
    assert not config.workstation_api_key
    assert not dialog.workstation_key_input.text()
    assert not dialog.workstation_model_combo.count()
    assert not dialog.btn_activate.isEnabled()
    dialog.connect_btn.click()
    qtbot.waitUntil(dialog.btn_activate.isEnabled)
    discover.assert_called_with(URL, "")


class _TurnRuntime(_FakeRuntimeLifecycle):
    turn_finished = pyqtSignal(object)
    turn_in_flight = False


@pytest.mark.parametrize("mode", ["Local", "Workstation"])
@pytest.mark.parametrize("busy", ["turn", "loading", "restart", "cleanup"])
def test_busy_runtime_prevents_writing_settings_until_idle(
    mode, busy, qtbot, monkeypatch
):
    config = LLMConfig(device="cpu")
    ready = ready_local_runtime(config.model_name)
    runtime = _TurnRuntime(ready)
    manager = _manager("restart", runtime)
    lifecycle = _FakeDownloadLifecycle()
    dialog = _settings(qtbot, config, manager=manager, lifecycle=lifecycle)
    dialog.show()
    qtbot.waitUntil(lambda: bool(lifecycle.inspection_requests))
    lifecycle.complete_inspection()
    save = Mock(return_value=True)
    monkeypatch.setattr(LLMConfig, "save_to_file", save)
    if mode == "Workstation":
        _discovery(monkeypatch, return_value=["two"])
        _choose(dialog, mode)
        dialog.connect_btn.click()
        qtbot.waitUntil(dialog.btn_activate.isEnabled)
    dialog.action_confirmation_control.set_selected("never")
    assert dialog.btn_activate.isEnabled()
    if busy == "turn":
        # A turn can be admitted after the dialog last rendered.
        runtime.turn_in_flight = True
    elif busy == "loading":
        runtime.publish(_loading_snapshot(config))
        assert not dialog.btn_activate.isEnabled()
    elif busy == "cleanup":
        runtime.state = AssistantRuntimeLifecycleState.CLEANUP_PENDING
    else:
        manager.assistant_restart_in_progress = True
    dialog.on_activate_clicked()
    save.assert_not_called()
    assert not dialog.btn_activate.isEnabled()
    assert dialog.isVisible()
    assert config.action_confirmation == "standard"
    if busy == "turn":
        runtime.turn_in_flight = False
        runtime.turn_finished.emit(None)
    elif busy == "loading":
        runtime.publish(ready)
    elif busy == "cleanup":
        runtime.state = AssistantRuntimeLifecycleState.OPEN
        runtime.publish(ready)
    else:
        manager.finish_restart(True, "Ready")
    assert dialog.btn_activate.isEnabled()
    dialog.btn_activate.click()
    save.assert_called_once()


def test_activation_timeout_still_owns_the_endpoint_until_terminal(qtbot, monkeypatch):
    config = LLMConfig(device="cpu").for_workstation(URL, "one")
    runtime = AssistantRuntimeLifecycle(
        study=object(),
        controller_factory=lambda _: RuntimeController(),
        dispatcher=RecordingDispatcher(),
        activation_timeout_ms=10,
    )
    try:
        activation = runtime.activate(config)
        assert activation.activation_id is not None
        qtbot.waitUntil(lambda: runtime.current.phase is AssistantRuntimePhase.FAILED)
        assert runtime.expected_activation_id == activation.activation_id
        dialog = _settings(qtbot, config, manager=_manager("restart", runtime))
        save = Mock(return_value=True)
        monkeypatch.setattr(LLMConfig, "save_to_file", save)
        _discovery(monkeypatch, return_value=["two"])
        dialog.workstation_url_input.setText("http://localhost:9000/v1")
        dialog.connect_btn.click()
        qtbot.waitUntil(dialog.workstation_model_combo.isEnabled)
        dialog.on_activate_clicked()
        save.assert_not_called()
        assert not dialog.btn_activate.isEnabled()
        runtime.accept_runtime_snapshot(
            AssistantRuntimeSnapshot(
                phase=AssistantRuntimePhase.READY,
                initialized=True,
                activation_id=activation.activation_id,
                backend_mode="workstation",
                model_id="one",
            )
        )
        assert dialog.btn_activate.isEnabled()
    finally:
        runtime.close()


def test_connection_deadline_allows_retry_before_old_result(dialog, qtbot, monkeypatch):
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.model_settings_dialog._DISCOVERY_TIMEOUT_MS",
        100,
    )
    release = Event()
    threads = []

    def lookup(*_args):
        if threads:
            return ["current"]
        threads.append(current_thread())
        release.wait(3)
        return ["expired"]

    _discovery(monkeypatch, side_effect=lookup)
    dialog.connect_btn.click()
    try:
        qtbot.waitUntil(dialog.connect_btn.isEnabled, timeout=1000)
        assert not dialog.btn_activate.isEnabled()
        dialog.connect_btn.click()
        qtbot.waitUntil(dialog.btn_activate.isEnabled, timeout=1000)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not threads[0].is_alive())
    qtbot.wait(0)
    assert dialog.workstation_model_combo.currentText() == "current"
    assert dialog.btn_activate.isEnabled()


@pytest.mark.parametrize("action", ["close", "url", "mode", "disable"])
def test_pending_connection_cannot_publish_stale_results(
    action, dialog, qtbot, monkeypatch
):
    started, release = Event(), Event()
    threads = []

    def delayed(*_args):
        threads.append(current_thread())
        started.set()
        release.wait(3)
        return ["obsolete"]

    _discovery(monkeypatch, side_effect=delayed)
    dialog.connect_btn.click()
    try:
        qtbot.waitUntil(started.is_set)
        assert threads[0] is not main_thread()
        assert not dialog.connect_btn.isEnabled()
        assert not dialog.btn_activate.isEnabled()
        if action == "close":
            dialog.reject()
        elif action == "url":
            dialog.workstation_url_input.setText(URL + "/")
        elif action == "disable":
            dialog.on_assistant_deactivation_finished(True, "Disabled")
        else:
            _choose(dialog, "Local")
            _choose(dialog, "Workstation")
    finally:
        release.set()
    qtbot.waitUntil(lambda: not threads[0].is_alive())
    qtbot.wait(0)
    assert dialog.workstation_model_combo.count() == 0
    assert not dialog.btn_activate.isEnabled()


def test_workstation_advanced_key_and_connection_row(dialog, qtbot):
    dialog.resize(520, 650)
    qtbot.wait(30)
    url = dialog.workstation_url_input
    key = dialog.workstation_key_input
    combo = dialog.workstation_model_combo
    assert not key.isVisible()
    assert url.geometry().right() < dialog.connect_btn.x()
    assert (
        abs(url.geometry().center().y() - dialog.connect_btn.geometry().center().y())
        <= 1
    )
    assert (
        url.x() == combo.x()
        and combo.geometry().right() == dialog.connect_btn.geometry().right()
    )
    assert not dialog.workstation_status_label.isVisible()
    assert not dialog.workstation_status_dot.isVisible()
    assert dialog.mode_control.y() > dialog.heading_label.geometry().bottom()
    assert dialog.mode_control.width() == dialog.workstation_controls.width()
    dialog.advanced_toggle.click()
    qtbot.wait(50)
    assert key.isVisible() and dialog.advanced_content.isAncestorOf(key)
    viewport = dialog.settings_body_scroll.viewport()
    for corner in (key.rect().topLeft(), key.rect().bottomRight()):
        assert viewport.rect().contains(key.mapTo(viewport, corner))
    token = token_hex(8)
    key.setText(token)
    dialog.advanced_toggle.click()
    assert not key.isVisible() and key.text() == token
    dialog.advanced_toggle.click()
    _choose(dialog, "Local")
    assert not key.isVisible()
    _choose(dialog, "Workstation")
    assert key.isVisible() and key.text() == token


def test_workstation_refresh_preserves_raw_model_id(dialog, qtbot, monkeypatch):
    model_id = "ibm-granite/granite-4.0-micro"
    models = [model_id, "lab/other"]
    _discovery(monkeypatch, side_effect=[models, list(reversed(models))])
    combo = dialog.workstation_model_combo
    dialog.connect_btn.click()
    qtbot.waitUntil(combo.isEnabled)
    assert dialog.connect_btn.text() == "Refresh"
    combo.setCurrentIndex(0)
    assert combo.currentText() == dialog.local_model_combo.itemText(
        dialog.local_model_combo.findData(model_id)
    )
    assert combo.toolTip() == model_id
    dialog.connect_btn.click()
    qtbot.waitUntil(combo.isEnabled)
    assert combo.currentIndex() == 1 and combo.currentData() == model_id
    assert combo.itemText(0) == "lab/other"
    monkeypatch.setattr(LLMConfig, "save_to_file", lambda _self: True)
    dialog.btn_activate.click()
    assert dialog.get_result().model_name == model_id
