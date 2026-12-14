"""Deterministic workflow-panel navigation for UI evidence scripts."""

from __future__ import annotations

import time
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from PyQt6.QtCore import QCoreApplication, QEventLoop, QPoint, QSize, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QWidget

from scripts.validation.run_native_platform_product_smoke import (
    shutdown_snapshot_is_clean,
)


def open_workflow_panel(
    window: Any,
    index: int,
    *,
    timeout_ms: int = 10_000,
) -> Any:
    """Open one lazy workflow panel and wait for GUI-thread materialization."""
    if QCoreApplication.instance() is None:
        raise RuntimeError("A Qt application is required to open workflow panels.")
    ready_panels: list[Any] = []
    loop = QEventLoop()

    def _on_ready(panel: Any) -> None:
        if ready_panels:
            return
        ready_panels.append(panel)
        if loop.isRunning():
            loop.quit()

    materialized = window.switch_page(index, on_ready=_on_ready)
    if materialized is not False and ready_panels:
        return ready_panels[0]

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(max(1, int(timeout_ms)))
    loop.exec()
    timer.stop()

    if not ready_panels:
        raise TimeoutError(
            f"Workflow panel {index} did not finish opening within {timeout_ms} ms."
        )
    return ready_panels[0]


BASELINE_WINDOW_SIZE = QSize(1280, 800)


def set_window_geometry(window: QWidget, size: QSize = BASELINE_WINDOW_SIZE) -> None:
    """Set deterministic capture geometry."""
    window.setWindowState(Qt.WindowState.WindowNoState)
    screen = window.screen() or QApplication.primaryScreen()
    if screen is not None:
        window.move(screen.availableGeometry().topLeft())
    else:
        window.move(QPoint(0, 0))
    window.resize(size)


def settle_window_geometry_for_capture(
    app: QApplication,
    window: QWidget,
    size: QSize = BASELINE_WINDOW_SIZE,
    *,
    recovery_wait_ms: int = 320,
) -> None:
    """Let startup geometry timers run, then restore capture dimensions."""
    deadline = time.monotonic() + max(recovery_wait_ms, 0) / 1000
    app.processEvents()
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    set_window_geometry(window, size)
    app.processEvents()
    window.repaint()
    app.processEvents()


def shutdown_evidence_is_clean(shutdown: object) -> bool:
    if not isinstance(shutdown, Mapping):
        return False
    return (
        shutdown.get("ok") is True
        and shutdown.get("timed_out") is False
        and shutdown.get("window_visible") is False
        and shutdown_snapshot_is_clean(shutdown.get("snapshot"))
    )


def observe_window_close(
    app: QApplication, window: Any, *, timeout_ms: int = 20_000
) -> dict[str, Any]:
    """Observe clean MainWindow shutdown before native wrappers are finalized."""
    snapshots: list[dict[str, Any]] = []
    shutdown_loop = QEventLoop()
    shutdown_timer = QTimer()
    shutdown_timer.setSingleShot(True)

    def _finish_shutdown(snapshot: object) -> None:
        if isinstance(snapshot, dict):
            snapshots.append(dict(snapshot))
        if shutdown_loop.isRunning():
            shutdown_loop.quit()

    quit_on_last = app.quitOnLastWindowClosed()
    app.setQuitOnLastWindowClosed(False)
    try:
        window.shutdown_completed.connect(_finish_shutdown)
        shutdown_timer.timeout.connect(shutdown_loop.quit)
        shutdown_timer.start(timeout_ms)
        QTimer.singleShot(0, window.close)
        shutdown_loop.exec()
        timed_out = not snapshots and not shutdown_timer.isActive()
        snapshot = snapshots[-1] if snapshots else None
        app.processEvents()
    finally:
        shutdown_timer.stop()
        with suppress(RuntimeError, TypeError):
            window.shutdown_completed.disconnect(_finish_shutdown)
        app.setQuitOnLastWindowClosed(quit_on_last)

    try:
        window_visible = bool(window.isVisible())
    except RuntimeError:
        window_visible = False
    clean = (
        not timed_out and shutdown_snapshot_is_clean(snapshot) and not window_visible
    )
    return {
        "ok": clean,
        "timed_out": timed_out,
        "window_visible": window_visible,
        "snapshot": snapshot or {},
    }


def close_capture_window(app: QApplication, window: QWidget) -> dict[str, Any]:
    """Complete a standalone capture after the real window has fenced its workers."""
    from PyQt6 import sip

    from XBrainLab.ui.qt_runtime import drain_qt_runtime_after_event_loop

    shutdown = observe_window_close(app, window)
    if shutdown["ok"] and not sip.isdeleted(window):
        window.deleteLater()
    drain_qt_runtime_after_event_loop(app)
    app.quit()
    return shutdown
