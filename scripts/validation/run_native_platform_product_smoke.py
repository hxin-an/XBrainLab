#!/usr/bin/env python3
"""Exercise one bounded native desktop lifecycle and write exact evidence."""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_RELATIVE_PATHS = {
    "TMPDIR": "temp",
    "TEMP": "temp",
    "TMP": "temp",
    "XBRAINLAB_CONFIG_DIR": "config",
    "XBRAINLAB_DATA_DIR": "data",
    "XBRAINLAB_CACHE_DIR": "cache",
    "XBRAINLAB_LOG_DIR": "logs",
    "XBRAINLAB_MODEL_CACHE_DIR": "models",
    "HF_HOME": "huggingface cache",
    "MPLCONFIGDIR": "matplotlib cache",
}
REQUIRED_ISOLATED_ENV = tuple(_RELATIVE_PATHS)
PANEL_NAMES = ("dataset", "preprocess", "training", "evaluation", "visualization")
PANEL_TIMEOUT_MS = 20_000
MAX_PANEL_TIMEOUT_MS = 60_000
SHUTDOWN_TIMEOUT_MS = 20_000


if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _resolved_child(path: str | Path, root: Path) -> Path:
    candidate = Path(path).expanduser().resolve()
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise ValueError(
            f"Path escapes the isolated native root: {candidate}"
        ) from error
    return candidate


def isolated_paths(root: Path) -> dict[str, str]:
    """Describe the CI probe layout without writing paths during artifact review."""
    root = root.expanduser().resolve()
    return {name: str(root / folder) for name, folder in _RELATIVE_PATHS.items()}


def build_isolated_environment(root: str | Path) -> dict[str, str]:
    """Prepare only this probe's paths, before importing Qt or the product."""
    return validate_isolated_environment(root, isolated_paths(Path(root)))


def validate_isolated_environment(
    expected_root: str | Path, environment: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Require every mutable smoke path below one owned Unicode root."""
    root = Path(expected_root).expanduser().resolve()
    if " " not in root.name or not any(ord(char) > 127 for char in root.name):
        raise ValueError(
            "The isolated native root must contain a space and non-ASCII text."
        )
    if environment is None:
        environment = os.environ
    resolved: dict[str, str] = {}
    for variable in REQUIRED_ISOLATED_ENV:
        value = environment.get(variable, "").strip()
        if not value:
            raise ValueError(
                f"Required isolated environment variable is missing: {variable}"
            )
        path = _resolved_child(value, root)
        path.mkdir(parents=True, exist_ok=True)
        resolved[variable] = str(path)
    return resolved


def shutdown_snapshot_is_clean(snapshot: object) -> bool:
    if not isinstance(snapshot, Mapping):
        return False
    return (
        snapshot.get("application_closed") is True
        and snapshot.get("pre_close_application_idle") is True
        and all(
            type(snapshot.get(key)) is int and snapshot[key] == 0
            for key in (
                "pre_close_remaining_workers",
                "pre_close_remaining_subprocesses",
            )
        )
        and isinstance(snapshot.get("close_attempt_id"), str)
        and bool(str(snapshot["close_attempt_id"]).strip())
    )


def run_native_product_smoke(
    *,
    expected_platform: str,
    expected_isolated_root: str | Path,
    panel_timeout_ms: int = PANEL_TIMEOUT_MS,
) -> dict[str, Any]:
    """Run the real MainWindow, command spine, panel routing, and close path."""
    if not 1 <= panel_timeout_ms <= MAX_PANEL_TIMEOUT_MS:
        raise ValueError(
            "The native panel timeout must be between 1 and "
            f"{MAX_PANEL_TIMEOUT_MS} milliseconds."
        )
    isolated_environment = validate_isolated_environment(expected_isolated_root)
    isolated_root = Path(expected_isolated_root).expanduser().resolve()

    from PyQt6.QtCore import QEventLoop, QSettings, QTimer
    from PyQt6.QtGui import QGuiApplication
    from PyQt6.QtWidgets import QApplication

    from XBrainLab.ui.qt_settings import application_settings

    settings = application_settings()
    qsettings_root = _resolved_child(
        Path(settings.fileName()).parent,
        Path(isolated_environment["XBRAINLAB_CONFIG_DIR"]),
    )
    if settings.format() != QSettings.Format.IniFormat:
        raise ValueError("Native smoke requires isolated INI preferences.")

    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)
    qt_platform = QGuiApplication.platformName()
    if qt_platform != expected_platform:
        raise RuntimeError(
            f"Expected native Qt platform {expected_platform!r}, got {qt_platform!r}."
        )

    from scripts.validation.ui_navigation import open_workflow_panel
    from XBrainLab.backend.application import (
        CommandName,
        NewSessionCommand,
        QueryStateCommand,
    )
    from XBrainLab.backend.application.runtime import (
        get_application_service,
    )
    from XBrainLab.backend.study import Study
    from XBrainLab.ui.main_window import MainWindow

    study = Study()
    service = get_application_service(study)
    window: MainWindow | None = None
    shutdown_snapshots: list[dict[str, Any]] = []
    materialized_panels: list[dict[str, str]] = []
    try:
        initial_publication = service.get_view_publication()
        initial_query = service.execute(QueryStateCommand(query="state"))
        new_session_capability = service.get_capabilities().get(CommandName.NEW_SESSION)
        if not initial_query.ok:
            raise RuntimeError(f"Initial state query failed: {initial_query.message}")
        if new_session_capability.confirmation_required:
            raise RuntimeError(
                "An empty native session unexpectedly requires confirmation."
            )

        window = MainWindow(study)
        window.shutdown_completed.connect(shutdown_snapshots.append)
        window.show()
        app.processEvents()

        for index, name in enumerate(PANEL_NAMES):
            panel = open_workflow_panel(window, index, timeout_ms=panel_timeout_ms)
            materialized_panels.append(
                {"index": str(index), "name": name, "class": type(panel).__name__}
            )

        new_session_result = service.execute(NewSessionCommand())
        final_publication = service.get_view_publication()
        if not new_session_result.ok:
            raise RuntimeError(f"New Session failed: {new_session_result.message}")
        if final_publication.generation <= initial_publication.generation:
            raise RuntimeError(
                "New Session did not advance application publication generation."
            )
    finally:
        primary_error = sys.exception()
        try:
            if window is None:
                service.close()
                if not service.is_closed:
                    raise RuntimeError(  # noqa: TRY301 - preserve primary failure
                        "ApplicationService shutdown did not complete."
                    )
            else:
                shutdown_loop = QEventLoop()

                def _finish_shutdown(snapshot: dict[str, Any]) -> None:
                    if shutdown_loop.isRunning():
                        shutdown_loop.quit()

                window.shutdown_completed.connect(_finish_shutdown)
                shutdown_timer = QTimer()
                shutdown_timer.setSingleShot(True)
                shutdown_timer.timeout.connect(shutdown_loop.quit)
                shutdown_timer.start(SHUTDOWN_TIMEOUT_MS)
                QTimer.singleShot(0, window.close)
                try:
                    shutdown_loop.exec()
                finally:
                    shutdown_timer.stop()
                    window.shutdown_completed.disconnect(_finish_shutdown)
                app.processEvents()
                snapshot = shutdown_snapshots[-1] if shutdown_snapshots else None
                if not shutdown_snapshot_is_clean(snapshot):
                    raise RuntimeError(  # noqa: TRY301 - preserve primary failure
                        "MainWindow did not publish a clean terminal shutdown snapshot."
                    )
        except Exception as cleanup_error:
            if primary_error is None:
                raise
            detail = f"Native smoke cleanup failed: {cleanup_error}"
            primary_error.add_note(detail)
            print(detail, file=sys.stderr)

    shutdown_snapshot = shutdown_snapshots[-1] if shutdown_snapshots else None

    return {
        "schema_version": 1,
        "artifact_type": "xbrainlab.native_platform_product_smoke",
        "passed": True,
        "system": platform.system(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "qt_platform": qt_platform,
        "expected_qt_platform": expected_platform,
        "isolated_root": str(isolated_root),
        "isolated_environment": isolated_environment,
        "qsettings_root": str(qsettings_root),
        "panel_timeout_ms": panel_timeout_ms,
        "panels": materialized_panels,
        "initial_query_ok": initial_query.ok,
        "empty_session_confirmation_required": (
            new_session_capability.confirmation_required
        ),
        "initial_generation": initial_publication.generation,
        "final_generation": final_publication.generation,
        "new_session_ok": new_session_result.ok,
        "shutdown": shutdown_snapshot,
    }


def write_smoke_artifact(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-platform", required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--panel-timeout-ms",
        type=int,
        default=PANEL_TIMEOUT_MS,
    )
    parser.add_argument("--output", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        os.environ.update(build_isolated_environment(args.root))
        result = run_native_product_smoke(
            expected_platform=args.expected_platform,
            expected_isolated_root=args.root,
            panel_timeout_ms=args.panel_timeout_ms,
        )
    except BaseException as error:
        result = {
            "schema_version": 1,
            "artifact_type": "xbrainlab.native_platform_product_smoke",
            "passed": False,
            "error_type": type(error).__name__,
            "error": str(error),
        }
    write_smoke_artifact(args.output, result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("passed") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
