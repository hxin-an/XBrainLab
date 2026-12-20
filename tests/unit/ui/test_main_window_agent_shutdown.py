"""Qt lifecycle regressions for main-window assistant shutdown."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, QThread, pyqtSignal
from PyQt6.QtGui import QCloseEvent

from XBrainLab.ui.main_window import (
    ASSISTANT_SHUTDOWN_MAX_ATTEMPTS,
    global_exception_handler,
)


class _ThreadOnlyManager(QObject):
    def assistant_owned_subprocess_count(self) -> int:
        return 0


class _ThreadOwningAgentManager(_ThreadOnlyManager):
    """Small AgentManager stand-in with real Qt thread ownership."""

    def __init__(self, parent: QObject, *, failures_before_success: int | None):
        super().__init__(parent)
        self.close_calls = 0
        self._failures_before_success = failures_before_success
        self.command_thread = QThread(self)
        self.command_thread.start()

    def close(self) -> bool:
        self.close_calls += 1
        if not self.command_thread.isRunning():
            return True
        if self._failures_before_success is None:
            return False
        if self.close_calls <= self._failures_before_success:
            return False
        self.command_thread.quit()
        return self.command_thread.wait(1_000)

    def stop_for_test_cleanup(self) -> None:
        if self.command_thread.isRunning():
            self.command_thread.quit()
            self.command_thread.wait(1_000)


class _SignalDrivenAssistantRuntime(QObject):
    cleanup_finished = pyqtSignal(bool, str)

    def close(self) -> bool:
        return True


class _SignalDrivenAgentManager(_ThreadOnlyManager):
    """Assistant stand-in whose terminal cleanup arrives asynchronously."""

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self.assistant_runtime = _SignalDrivenAssistantRuntime(self)
        self.close_calls = 0
        self.closed = False

    def close(self) -> bool:
        self.close_calls += 1
        return self.closed

    def complete(self) -> None:
        self.closed = True
        self.assistant_runtime.cleanup_finished.emit(True, "")


class _DownloadLifecycle(QObject):
    terminal = pyqtSignal(bool, str)

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self.idle = False
        self.shutdown_requests = 0

    def request_shutdown(self) -> bool:
        self.shutdown_requests += 1
        return self.idle

    def complete(self) -> None:
        self.idle = True
        self.terminal.emit(False, "Cancelled by user")


def _download_manager(window):
    from XBrainLab.ui.components.agent_manager import AgentManager

    return AgentManager(
        window, window.study, model_download_lifecycle=_DownloadLifecycle(window)
    )


@pytest.fixture
def window(qtbot, lazy_window):
    lazy_window._force_shutdown_requested = True
    lazy_window.show()
    qtbot.waitUntil(lazy_window.isVisible, timeout=1_000)
    return lazy_window


def test_terminal_signals_follow_the_current_assistant_only(window):
    first = _download_manager(window)
    current = _download_manager(window)
    for manager in (first, current, current):
        window.agent_manager = manager
        window._connect_assistant_cleanup_signal()

    with patch.object(window, "_schedule_close_retry") as retry:
        first.assistant_runtime.cleanup_finished.emit(True, "")
        first.model_download_lifecycle.complete()
        retry.assert_not_called()
        current.assistant_runtime.cleanup_finished.emit(True, "")
        retry.assert_called_once_with(delay_ms=0)
        retry.reset_mock()
        current.model_download_lifecycle.complete()
        retry.assert_called_once_with(delay_ms=0)


def test_forced_close_retries_failed_assistant_teardown_before_accepting(qtbot, window):
    manager = _ThreadOwningAgentManager(window, failures_before_success=3)
    window.agent_manager = manager
    try:
        with patch("XBrainLab.ui.main_window.logger.info") as info:
            assert not window.close()
            assert window.isVisible()
            assert manager.command_thread.isRunning()
            assert not sip.isdeleted(manager)
            qtbot.waitUntil(lambda: manager.close_calls == 4, timeout=2_000)
            qtbot.waitUntil(lambda: not window.isVisible(), timeout=1_000)
        assert not manager.command_thread.isRunning()
        assert (
            sum(
                call.args == ("Closing application...",) for call in info.call_args_list
            )
            == 1
        )
    finally:
        manager.stop_for_test_cleanup()
        window.close()


def test_close_keeps_interaction_disabled_until_late_assistant_teardown_succeeds(
    qtbot,
    window,
    monkeypatch,
):
    monkeypatch.setattr(
        "XBrainLab.ui.main_window.ASSISTANT_SHUTDOWN_MAX_ATTEMPTS",
        2,
    )
    window._force_shutdown_requested = False
    manager = _ThreadOwningAgentManager(window, failures_before_success=3)
    window.agent_manager = manager

    try:
        assert window.close() is False
        qtbot.waitUntil(lambda: manager.close_calls >= 2, timeout=2_000)

        assert window._closing_in_progress is True
        assert window._shutdown_fence_active is False
        central_widget = window.centralWidget()
        assert central_widget is not None
        assert central_widget.isEnabled() is False

        qtbot.waitUntil(lambda: manager.close_calls == 4, timeout=2_000)
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1_000)
        assert manager.command_thread.isRunning() is False
    finally:
        manager.stop_for_test_cleanup()
        window.close()


def test_geometry_persistence_ignores_deleted_qt_window(window):
    try:
        with (
            patch.object(
                window,
                "isMaximized",
                side_effect=RuntimeError(
                    "wrapped C/C++ object of type MainWindow has been deleted"
                ),
            ),
            patch(
                "XBrainLab.ui.window_geometry_lifecycle.sip.isdeleted",
                side_effect=[False, False, True],
            ),
        ):
            assert window.window_geometry.persist_before_close() is False
    finally:
        window.close()


def test_forced_close_releases_assistant_before_global_idle_gate(window):
    call_order: list[str] = []
    event = QCloseEvent()

    with (
        patch.object(
            window,
            "_close_assistant_for_shutdown",
            side_effect=lambda: call_order.append("assistant") or True,
        ),
        patch.object(
            window,
            "_capture_pre_close_background_snapshot",
            side_effect=lambda: call_order.append("owned-workers") or False,
        ),
        patch.object(window, "_schedule_close_retry"),
    ):
        window.closeEvent(event)

    assert call_order == ["assistant", "owned-workers"]
    assert event.isAccepted() is False


def test_signal_driven_assistant_shutdown_logs_pending_once_while_watchdog_probes(
    qtbot,
    window,
):
    manager = _SignalDrivenAgentManager(window)
    window.agent_manager = manager

    try:
        with (
            patch("XBrainLab.ui.main_window.logger.info") as info,
            patch("XBrainLab.ui.main_window.logger.warning") as warning,
        ):
            assert window.close() is False
            assert window.isVisible()
            assert manager.close_calls == 1
            qtbot.waitUntil(lambda: manager.close_calls >= 4, timeout=2_000)

            pending_messages = [
                call
                for call in info.call_args_list
                if call.args
                and call.args[0]
                == "Assistant teardown is pending; waiting for terminal cleanup."
            ]
            assert len(pending_messages) == 1
            assert not any(
                call.args and str(call.args[0]).startswith("Assistant teardown")
                for call in warning.call_args_list
            )

            manager.complete()
            qtbot.waitUntil(lambda: not window.isVisible(), timeout=1_000)
    finally:
        manager.complete()
        window.close()


def test_app_close_waits_for_active_model_download_terminal(qtbot, window):
    manager = _download_manager(window)
    window.agent_manager = manager
    coordinator = manager._application_publication_coordinator
    with patch.object(coordinator, "close", wraps=coordinator.close) as cleanup:
        assert not window.close()
        assert window.isVisible()
        cleanup.assert_called_once_with()
        assert manager.model_download_lifecycle.shutdown_requests == 1

        manager.model_download_lifecycle.complete()
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1_000)
        assert manager.model_download_lifecycle.shutdown_requests >= 2


def test_shutdown_attempt_counter_saturates_in_noninteractive_recovery(window):
    window._assistant_shutdown_attempts = ASSISTANT_SHUTDOWN_MAX_ATTEMPTS

    with (
        patch.object(window, "_schedule_close_retry") as schedule_retry,
        patch("XBrainLab.ui.main_window.logger.warning") as warning,
    ):
        for _ in range(3):
            event = QCloseEvent()
            window._handle_assistant_shutdown_failure(event)
            assert not event.isAccepted()

    assert window._assistant_shutdown_attempts == ASSISTANT_SHUTDOWN_MAX_ATTEMPTS
    assert window._shutdown_only_mode is True
    assert schedule_retry.call_count == 3
    warning.assert_called_once_with(
        "Assistant teardown exceeded the %sms shutdown watchdog; "
        "continuing safe cleanup.",
        12_000,
    )


def test_global_exception_handler_uses_safe_central_presenter(qtbot):
    del qtbot
    sensitive = (
        r"PermissionError C:\Users\alice\.cache "
        r"\\server\private token=hf_super_secret"
    )
    error = RuntimeError(sensitive)

    with (
        patch(
            "XBrainLab.ui.main_window.present_unexpected_error",
            create=True,
        ) as present,
    ):
        global_exception_handler(RuntimeError, error, None)

    present.assert_called_once()
    context = present.call_args.args[1]
    assert sensitive not in context.value.message
    assert present.call_args.kwargs["error_info"] == (RuntimeError, error, None)
