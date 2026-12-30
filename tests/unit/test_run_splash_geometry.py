"""Tests for startup splash placement and main-window presentation."""

import inspect
from pathlib import Path

import pytest
from PyQt6.QtCore import QByteArray, QSettings, Qt
from PyQt6.QtGui import QColor, QCursor
from PyQt6.QtWidgets import QApplication, QMainWindow

import run as run_entrypoint
from run import (
    _configure_application_identity,
    _configure_product_window_lifetime,
    _configure_qt_application_attributes,
    _configure_startup_smoke_qsettings,
    _create_centered_splash,
    _create_splash_pixmap,
    _present_main_window,
    _show_centered_splash,
    _startup_smoke_close_delay_ms,
    main,
)


def test_application_identity_never_exposes_run_py_as_window_owner(qapp):
    _configure_application_identity(qapp)

    assert qapp.applicationName() == "XBrainLab"
    assert qapp.applicationDisplayName() == "XBrainLab"
    assert qapp.organizationName() == "XBrainLab"


@pytest.mark.parametrize(
    "args, expected", [([], None), (["--model", "local"], "local")]
)
def test_entrypoint_publishes_explicit_assistant_mode_at_startup(
    qapp, monkeypatch, args, expected
):
    class StartupObserved(Exception):
        pass

    def observe_startup(app, _geometry):
        assert app.property("assistant_startup_mode") == expected
        raise StartupObserved

    monkeypatch.setattr("sys.argv", ["run.py", *args])
    monkeypatch.setattr(run_entrypoint, "QApplication", lambda _argv: qapp)
    monkeypatch.setattr(run_entrypoint, "_create_centered_splash", observe_startup)
    previous = qapp.property("assistant_startup_mode")
    try:
        with pytest.raises(StartupObserved):
            main()
    finally:
        qapp.setProperty("assistant_startup_mode", previous)


def test_qt_application_attributes_keep_file_dialogs_in_qt():
    _configure_qt_application_attributes()

    assert QApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)


def test_startup_smoke_qsettings_is_explicit_and_isolated(
    monkeypatch,
    tmp_path,
) -> None:
    assert _configure_startup_smoke_qsettings({}) is None

    settings_root = tmp_path / "Native settings"
    monkeypatch.setenv("XBRAINLAB_STARTUP_SMOKE_CLOSE_MS", "1000")
    monkeypatch.setenv("XBRAINLAB_CONFIG_DIR", str(settings_root))
    resolved = _configure_startup_smoke_qsettings()

    assert resolved == settings_root.resolve()
    assert settings_root.is_dir()
    settings = run_entrypoint.application_settings()
    assert settings.format() == QSettings.Format.IniFormat
    assert Path(settings.fileName()).is_relative_to(settings_root)
    geometry = QByteArray(b"splash geometry")
    settings.setValue("main_window/geometry", geometry)
    settings.sync()
    assert settings.status() == QSettings.Status.NoError
    assert (
        run_entrypoint.application_settings().value("main_window/geometry") == geometry
    )


def test_startup_smoke_qsettings_rejects_missing_or_relative_config() -> None:
    with pytest.raises(ValueError, match="requires an isolated"):
        _configure_startup_smoke_qsettings({"XBRAINLAB_STARTUP_SMOKE_CLOSE_MS": "1000"})
    with pytest.raises(ValueError, match="must be absolute"):
        _configure_startup_smoke_qsettings(
            {
                "XBRAINLAB_STARTUP_SMOKE_CLOSE_MS": "1000",
                "XBRAINLAB_CONFIG_DIR": "relative/settings",
            }
        )


class _SplashStub:
    def __init__(self) -> None:
        self.finished_with = None

    def finish(self, window) -> None:
        self.finished_with = window


def _assert_splash_branding(image):
    background = image.pixelColor(20, 20)
    changed_pixels = sum(
        image.pixelColor(x, y) != background
        for x in range(image.width())
        for y in range(image.height())
    )
    assert changed_pixels > 1000
    assert image.pixelColor(image.width() // 2, 3) == QColor("#0e7ac4")


def test_splash_pixmap_contains_branded_loading_text(qapp):
    _assert_splash_branding(_create_splash_pixmap().toImage())


def test_splash_is_centered_before_show(qapp, qtbot, monkeypatch):
    screen = qapp.primaryScreen()
    monkeypatch.setattr(QCursor, "pos", lambda: screen.geometry().center())
    splash = _create_centered_splash(qapp, saved_geometry=None)
    qtbot.addWidget(splash)

    available = screen.availableGeometry()
    center = splash.geometry().center()

    assert not splash.isVisible()
    assert abs(center.x() - available.center().x()) <= 1
    assert abs(center.y() - available.center().y()) <= 1


def test_splash_is_recentered_after_show(qapp, qtbot, monkeypatch):
    screen = qapp.primaryScreen()
    monkeypatch.setattr(QCursor, "pos", lambda: screen.geometry().center())
    splash = _create_centered_splash(qapp, saved_geometry=None)
    qtbot.addWidget(splash)

    available = screen.availableGeometry()
    splash.move(available.topLeft())

    _show_centered_splash(qapp, splash, paint_wait_ms=0)

    center = splash.geometry().center()
    assert splash.isVisible()
    assert abs(center.x() - available.center().x()) <= 1
    assert abs(center.y() - available.center().y()) <= 1


def test_splash_window_grab_contains_branding(qapp, qtbot):
    splash = _create_centered_splash(qapp, saved_geometry=None)
    qtbot.addWidget(splash)

    _show_centered_splash(qapp, splash, paint_wait_ms=0)

    _assert_splash_branding(splash.grab().toImage())


def test_main_window_is_presented_after_splash_finishes(qapp, qtbot, monkeypatch):
    window = QMainWindow()
    qtbot.addWidget(window)
    splash = _SplashStub()
    calls: list[str] = []
    original_raise = window.raise_
    original_activate = window.activateWindow

    def record_raise() -> None:
        calls.append("raise")
        original_raise()

    def record_activate() -> None:
        calls.append("activate")
        original_activate()

    monkeypatch.setattr(window, "raise_", record_raise)
    monkeypatch.setattr(window, "activateWindow", record_activate)

    _present_main_window(qapp, splash, window)
    qtbot.waitUntil(lambda: calls.count("activate") >= 2, timeout=1_000)

    assert window.isVisible()
    assert qapp.activeWindow() is window
    assert splash.finished_with is window
    assert calls[:2] == ["raise", "activate"]


def test_product_entrypoint_configures_native_window_disposal(qtbot) -> None:
    window = QMainWindow()
    qtbot.addWidget(window)
    assert not window.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    _configure_product_window_lifetime(window)
    assert window.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    with qtbot.waitSignal(window.destroyed):
        window.close()


def test_startup_smoke_close_delay_is_explicit_and_bounded() -> None:
    assert _startup_smoke_close_delay_ms({}) is None
    assert (
        _startup_smoke_close_delay_ms({"XBRAINLAB_STARTUP_SMOKE_CLOSE_MS": "750"})
        == 750
    )

    with pytest.raises(ValueError, match="between 0 and 10000"):
        _startup_smoke_close_delay_ms({"XBRAINLAB_STARTUP_SMOKE_CLOSE_MS": "10001"})


def test_main_drains_qt_runtime_after_event_loop_before_exiting():
    source = inspect.getsource(main)

    assert "configure_mne_product_logging()" in source
    assert "_configure_product_window_lifetime(window)" in source
    assert "raise SystemExit(run_qt_event_loop(app))" in source
    assert "sys.exit(app.exec())" not in source


def test_entrypoint_disables_xet_before_any_product_import() -> None:
    source = Path("run.py").read_text(encoding="utf-8")

    disable_at = source.index('os.environ["HF_HUB_DISABLE_XET"] = "1"')
    timeout_at = source.index('os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")')
    first_product_import_at = source.index("from XBrainLab")

    assert disable_at < first_product_import_at
    assert timeout_at < first_product_import_at
