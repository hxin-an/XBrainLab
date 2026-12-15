"""Focused tests for the main-window geometry lifecycle owner."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from unittest.mock import patch

import pytest
from PyQt6 import sip
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QMainWindow

from XBrainLab.ui.qt_settings import application_settings
from XBrainLab.ui.window_geometry_lifecycle import (
    WindowGeometryLifecycle,
    WindowGeometryPolicy,
)


def _make_owner(qtbot):
    window = QMainWindow()
    qtbot.addWidget(window)
    owner = WindowGeometryLifecycle(window)
    window.setMinimumSize(owner.policy.minimum_size)
    return window, owner


def test_policy_is_immutable():
    policy = WindowGeometryPolicy()

    with pytest.raises(FrozenInstanceError):
        policy.edge_margin = 12  # type: ignore[misc]


def test_handle_window_shown_runs_each_recovery_once(qtbot):
    window, owner = _make_owner(qtbot)
    recovery_labels: list[str] = []
    owner.recover_if_needed = recovery_labels.append  # type: ignore[method-assign]

    window.show()
    owner.handle_window_shown()
    owner.handle_window_shown()

    qtbot.waitUntil(lambda: len(recovery_labels) == 2, timeout=1_000)
    assert recovery_labels == ["post_show_0ms", "post_show_250ms"]


def test_pre_show_normal_override_is_not_replaced_by_startup_fallback(qtbot):
    window, owner = _make_owner(qtbot)
    assert owner.restore_initial_geometry() is False
    assert window.isMaximized()
    window.setWindowState(Qt.WindowState.WindowNoState)
    recovery_labels: list[str] = []
    owner.recover_if_needed = recovery_labels.append  # type: ignore[method-assign]

    owner.handle_window_shown()
    qtbot.wait(300)

    assert recovery_labels == []


def test_show_recovery_timer_does_not_touch_deleted_window(qtbot):
    window, owner = _make_owner(qtbot)
    recovery_labels: list[str] = []
    owner.recover_if_needed = recovery_labels.append  # type: ignore[method-assign]

    owner.handle_window_shown()
    sip.delete(window)
    qtbot.wait(300)

    assert recovery_labels == []


def test_persist_before_close_ignores_deleted_qt_window(qtbot):
    window, owner = _make_owner(qtbot)

    with (
        patch.object(
            window,
            "isMaximized",
            side_effect=RuntimeError(
                "wrapped C/C++ object of type QMainWindow has been deleted"
            ),
        ),
        patch(
            "XBrainLab.ui.window_geometry_lifecycle.sip.isdeleted",
            side_effect=[False, False, True],
        ),
    ):
        assert owner.persist_before_close() is False


def test_maximized_window_is_not_persisted(qtbot):
    settings = application_settings()
    window, owner = _make_owner(qtbot)
    window.setWindowState(Qt.WindowState.WindowMaximized)

    assert owner.persist_before_close() is True
    assert not settings.contains("main_window/geometry")
