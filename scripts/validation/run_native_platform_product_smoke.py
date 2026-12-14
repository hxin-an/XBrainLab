#!/usr/bin/env python3
"""Exercise one bounded native desktop lifecycle and write exact evidence."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.dev.evidence_io import write_json_atomic
from scripts.dev.owned_process_group import spawn_owned_process, terminate_and_collect

ROOT = Path(__file__).resolve().parents[2]
TIMEOUT_SECONDS = 25
TERMINATION_GRACE_SECONDS = 5
QUIESCENCE_GRACE_SECONDS = 5
INITIALIZED_MARKER = "MainWindow initialized"
CLOSE_REQUESTED_MARKER = "XBrainLab startup smoke close requested"
PLATFORM_MARKER = "XBrainLab startup smoke platform:"
STARTUP_CLOSE_DELAY_MS = "1000"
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

                window.shutdown_completed.connect(shutdown_loop.quit)
                shutdown_timer = QTimer()
                shutdown_timer.setSingleShot(True)
                shutdown_timer.timeout.connect(shutdown_loop.quit)
                shutdown_timer.start(SHUTDOWN_TIMEOUT_MS)
                QTimer.singleShot(0, window.close)
                try:
                    shutdown_loop.exec()
                finally:
                    shutdown_timer.stop()
                    window.shutdown_completed.disconnect(shutdown_loop.quit)
                app.processEvents()
                if not shutdown_snapshots or not shutdown_snapshot_is_clean(
                    shutdown_snapshots[-1]
                ):
                    raise RuntimeError(  # noqa: TRY301 - preserve primary failure
                        "MainWindow did not publish a clean terminal shutdown snapshot."
                    )
        except Exception as cleanup_error:
            if primary_error is None:
                raise
            detail = f"Native smoke cleanup failed: {cleanup_error}"
            primary_error.add_note(detail)
            print(detail, file=sys.stderr)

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
        "shutdown": shutdown_snapshots[-1],
    }


def run_startup_smoke(
    *,
    expected_platform: str | None = None,
    expected_isolated_root: str | Path | None = None,
) -> dict[str, object]:
    """Launch the real entrypoint and stop only its owned process tree."""
    if expected_isolated_root is None:
        with TemporaryDirectory(prefix="XBrainLab Native 測試 ") as directory:
            root = Path(directory).resolve()
            return _probe_entrypoint(
                expected_platform, root, build_isolated_environment(root)
            )
    root = Path(expected_isolated_root).expanduser().resolve()
    return _probe_entrypoint(
        expected_platform, root, validate_isolated_environment(root)
    )


def _probe_entrypoint(
    expected_platform: str | None,
    isolated_root: Path,
    isolated_environment: dict[str, str],
) -> dict[str, object]:
    argv = (sys.executable, "run.py")
    environment = os.environ.copy()
    environment.update(isolated_environment)
    environment["XBRAINLAB_STARTUP_SMOKE_CLOSE_MS"] = STARTUP_CLOSE_DELAY_MS
    process, owner = spawn_owned_process(
        argv,
        cwd=ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    timed_out = False
    process_tree_quiescent = False
    try:
        stdout, stderr = process.communicate(timeout=TIMEOUT_SECONDS)
        process_tree_quiescent = owner.wait_for_exit(QUIESCENCE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        timed_out = True
        stdout, stderr = terminate_and_collect(
            process,
            owner,
            grace_seconds=TERMINATION_GRACE_SECONDS,
        )
    finally:
        owner.close(grace_seconds=TERMINATION_GRACE_SECONDS)
    return_code = 124 if timed_out else int(process.returncode or 0)
    combined_output = f"{stdout}\n{stderr}"
    saw_initialized = INITIALIZED_MARKER in combined_output
    saw_close_requested = CLOSE_REQUESTED_MARKER in combined_output
    platform_match = re.search(
        rf"{re.escape(PLATFORM_MARKER)}\s*([^\s]+)", combined_output
    )
    qt_platform = platform_match.group(1) if platform_match is not None else ""
    platform_matches = expected_platform is None or qt_platform == expected_platform
    passed = (
        saw_initialized
        and saw_close_requested
        and bool(qt_platform)
        and platform_matches
        and not timed_out
        and process_tree_quiescent
        and return_code == 0
    )
    return {
        "schema_version": 1,
        "artifact_type": "xbrainlab.startup_smoke",
        "command": list(argv),
        "timeout_seconds": TIMEOUT_SECONDS,
        "timed_out": timed_out,
        "return_code": return_code,
        "process_tree_quiescent": process_tree_quiescent,
        "saw_main_window_initialized": saw_initialized,
        "saw_close_requested": saw_close_requested,
        "qt_platform": qt_platform,
        "expected_qt_platform": expected_platform,
        "isolated_root": str(isolated_root),
        "isolated_environment": isolated_environment,
        "passed": passed,
        "stdout_tail": stdout[-4_000:],
        "stderr_tail": stderr[-4_000:],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--startup",
        action="store_true",
        help="Exercise run.py in an isolated child process.",
    )
    mode.add_argument("--panel-timeout-ms", type=int, default=PANEL_TIMEOUT_MS)
    parser.add_argument("--expected-platform")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.startup:
        if args.root is not None:
            os.environ.update(build_isolated_environment(args.root))
        result = run_startup_smoke(
            expected_platform=args.expected_platform, expected_isolated_root=args.root
        )
    else:
        if args.root is None or args.output is None or args.expected_platform is None:
            parser.error(
                "The product probe requires --expected-platform, --root and --output."
            )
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
    if args.output is not None:
        write_json_atomic(args.output, result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("passed") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
