"""Navigation refresh does not own command or publication state."""

from types import SimpleNamespace

from PyQt6 import sip
from PyQt6.QtWidgets import QWidget

from XBrainLab.ui.refresh_coordinator import refresh_after_navigation, refresh_panel


def test_navigation_is_not_reentrant():
    nested = []
    panel = SimpleNamespace(
        update_panel=lambda: nested.append(refresh_after_navigation(window, 2))
    )
    window = SimpleNamespace(_materialized_panel=lambda index: panel)
    assert refresh_after_navigation(window, 2)
    assert nested == [False]


def test_failed_render_releases_navigation_guard():
    def fail():
        raise RuntimeError("renderer failed")

    calls = []
    panel = SimpleNamespace(update_panel=fail)
    window = SimpleNamespace(_materialized_panel=lambda index: panel)
    assert not refresh_after_navigation(window, 2)
    panel.update_panel = lambda: calls.append("retried")
    assert refresh_after_navigation(window, 2)
    assert calls == ["retried"]


def test_missing_panel_does_not_render():
    assert not refresh_panel(None)


def test_deleted_native_widget_render_is_contained(qtbot):
    class Panel(QWidget):
        def update_panel(self):
            self.setEnabled(True)

    panel = Panel()
    panel.deleteLater()
    qtbot.waitUntil(lambda: sip.isdeleted(panel), timeout=1_000)
    assert not refresh_panel(panel)
