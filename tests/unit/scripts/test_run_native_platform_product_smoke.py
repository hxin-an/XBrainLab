from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QSettings

from scripts.validation import run_native_platform_product_smoke as smoke


def _set_isolated_environment(monkeypatch, root) -> None:
    for index, variable in enumerate(smoke.REQUIRED_ISOLATED_ENV):
        monkeypatch.setenv(variable, str(root / f"path {index}"))


def test_isolated_environment_requires_space_and_non_ascii_root(
    monkeypatch,
    tmp_path,
) -> None:
    root = tmp_path / "plain-root"
    _set_isolated_environment(monkeypatch, root)

    with pytest.raises(ValueError, match="space and non-ASCII"):
        smoke.validate_isolated_environment(root)


def test_isolated_environment_rejects_mutable_path_outside_owned_root(
    monkeypatch,
    tmp_path,
) -> None:
    root = tmp_path / "Native 測試"
    _set_isolated_environment(monkeypatch, root)
    monkeypatch.setenv("TEMP", str(tmp_path / "outside"))

    with pytest.raises(ValueError, match="escapes"):
        smoke.validate_isolated_environment(root)


def test_isolated_environment_returns_all_owned_paths(monkeypatch, tmp_path) -> None:
    root = tmp_path / "Native 測試"
    _set_isolated_environment(monkeypatch, root)

    resolved = smoke.validate_isolated_environment(root)

    assert set(resolved) == set(smoke.REQUIRED_ISOLATED_ENV)
    assert all(path.startswith(str(root.resolve())) for path in resolved.values())


def test_native_smoke_rejects_actual_preferences_outside_config_before_window_creation(
    monkeypatch, tmp_path, qapp
) -> None:
    from XBrainLab.ui import qt_settings

    root = tmp_path / "Native 測試"
    _set_isolated_environment(monkeypatch, root)
    outside_file = tmp_path / "outside.ini"
    settings = QSettings(str(outside_file), QSettings.Format.IniFormat)
    assert Path(settings.fileName()) == outside_file
    monkeypatch.setattr(qt_settings, "application_settings", lambda: settings)

    with pytest.raises(ValueError, match="escapes"):
        smoke.run_native_product_smoke(
            expected_platform="must-not-reach-platform-check",
            expected_isolated_root=root,
        )

    assert not outside_file.exists()


@pytest.mark.parametrize(
    ("change", "value"),
    (
        ("application_closed", False),
        ("pre_close_application_idle", False),
        ("pre_close_remaining_workers", 1),
        ("pre_close_remaining_subprocesses", 1),
        ("close_attempt_id", ""),
    ),
)
def test_shutdown_snapshot_rejects_incomplete_or_leaked_state(change, value) -> None:
    snapshot = {
        "close_attempt_id": "attempt-1",
        "pre_close_application_idle": True,
        "pre_close_remaining_workers": 0,
        "pre_close_remaining_subprocesses": 0,
        "application_closed": True,
    }
    snapshot[change] = value

    assert smoke.shutdown_snapshot_is_clean(snapshot) is False


def test_native_smoke_artifact_is_atomic_json(tmp_path) -> None:
    output = tmp_path / "artifact" / "native.json"
    payload = {"schema_version": 1, "passed": True}

    smoke._write_artifact(output, payload)

    assert json.loads(output.read_text(encoding="utf-8")) == payload
    assert not output.with_suffix(".json.tmp").exists()


def test_panel_failure_closes_real_service_and_window(monkeypatch, tmp_path, qapp):
    from scripts.validation import ui_navigation
    from XBrainLab.backend.application.runtime import get_application_service
    from XBrainLab.ui import main_window, qt_settings

    root = tmp_path / "Native 測試"
    _set_isolated_environment(monkeypatch, root)
    config_path = (
        root / f"path {smoke.REQUIRED_ISOLATED_ENV.index('XBRAINLAB_CONFIG_DIR')}"
    )
    settings = QSettings(str(config_path / "prefs.ini"), QSettings.Format.IniFormat)
    monkeypatch.setattr(qt_settings, "application_settings", lambda: settings)
    windows = []
    services = []
    real_window = main_window.MainWindow

    def observe_window(study):
        services.append(get_application_service(study))
        window = real_window(study)
        windows.append(window)
        return window

    def fail_panel(*_args, **_kwargs):
        raise OSError("native panel routing unavailable")

    monkeypatch.setattr(main_window, "MainWindow", observe_window)
    monkeypatch.setattr(ui_navigation, "open_workflow_panel", fail_panel)
    previous_quit_policy = qapp.quitOnLastWindowClosed()
    try:
        with pytest.raises(OSError, match="native panel routing unavailable"):
            smoke.run_native_product_smoke(
                expected_platform=qapp.platformName(),
                expected_isolated_root=root,
            )
        assert len(windows) == 1
        assert services[0].is_closed
        assert not windows[0].isVisible()
    finally:
        for window in windows:
            window.close()
            window.deleteLater()
        for service in services:
            service.close()
        qapp.setQuitOnLastWindowClosed(previous_quit_policy)


@pytest.mark.parametrize("panel_timeout_ms", (0, smoke.MAX_PANEL_TIMEOUT_MS + 1))
def test_native_product_smoke_rejects_unbounded_panel_timeout(
    panel_timeout_ms,
    tmp_path,
) -> None:
    with pytest.raises(ValueError, match="native panel timeout"):
        smoke.run_native_product_smoke(
            expected_platform="cocoa",
            expected_isolated_root=tmp_path,
            panel_timeout_ms=panel_timeout_ms,
        )


def test_main_forwards_explicit_panel_timeout(monkeypatch, tmp_path) -> None:
    output = tmp_path / "native.json"
    observed = {}
    monkeypatch.setattr(
        smoke,
        "_parse_args",
        lambda: SimpleNamespace(
            expected_platform="cocoa",
            expected_isolated_root=tmp_path,
            panel_timeout_ms=45_000,
            output=output,
        ),
    )

    def _run(**kwargs):
        observed.update(kwargs)
        return {"schema_version": 1, "passed": True}

    monkeypatch.setattr(smoke, "run_native_product_smoke", _run)

    assert smoke.main() == 0
    assert observed["panel_timeout_ms"] == 45_000
    assert json.loads(output.read_text(encoding="utf-8"))["passed"] is True
