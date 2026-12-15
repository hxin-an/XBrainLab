"""Run the real three-GDF async filter scenario in a crash-isolated interpreter."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

from scripts.dev.native_process_safety import disable_core_dumps
from tests.qt_lifecycle import run_native_child

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "data"
SUCCESS = "PREPROCESS_ASYNC_FILTER_STRESS=passed"


def test_three_real_gdf_files_filter_in_python_owned_worker_and_render() -> None:
    output = run_native_child(
        "-m", __name__, timeout=240, QT_QPA_PLATFORM="offscreen", PYTHONFAULTHANDLER="1"
    )
    assert output.splitlines().count(SUCCESS) == 1, output


def _run_child() -> None:
    safety = disable_core_dumps()
    posix = os.name == "posix"
    if (
        safety.core_dump_limit_supported is not posix
        or safety.core_dumps_disabled is not posix
    ):
        raise RuntimeError("Unsafe native core dump policy")
    if not __debug__:
        raise RuntimeError("Native filter assertions require Python without -O")

    from scripts.validation.capture_config import isolated_capture_config

    with isolated_capture_config():
        _exercise_filters()
    print(SUCCESS, flush=True)


def _wait(app, predicate, timeout, on_tick=None):
    from PyQt6.QtCore import QCoreApplication, QEvent

    deadline = time.monotonic() + timeout
    tick = 0
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Native filter wait exceeded {timeout}s")
        if on_tick:
            on_tick(tick)
        app.processEvents()
        if not on_tick:
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        time.sleep(0.01 if on_tick else 0.005)
        tick += 1


def _exercise_filters() -> None:
    from PyQt6.QtWidgets import QApplication

    from XBrainLab.backend.application.runtime import get_application_service

    app = QApplication.instance() or QApplication(["preprocess-filter"])
    paths = [str(FIXTURES / f"A0{index}T.gdf") for index in (1, 2, 3)]
    _run_session(app, get_application_service(), paths)


def _run_session(app, service, paths):
    from scripts.validation.ui_navigation import open_workflow_panel
    from XBrainLab.backend.application import (
        ApplyInterpretationCommand,
        PreviewInterpretationCommand,
        ResetPreprocessCommand,
        ScanSourceCommand,
        ValidateInterpretationCommand,
    )
    from XBrainLab.ui.main_window import MainWindow

    window = None
    try:
        for command in (
            ScanSourceCommand(source_path=paths[0], source_hint="file"),
            PreviewInterpretationCommand(
                choices={"selected_eeg_files": paths, "skip_labels": True}
            ),
            ValidateInterpretationCommand(),
            ApplyInterpretationCommand(confirmed=True),
        ):
            result = service.execute(command)
            if not result.ok:
                raise RuntimeError(result.message)
        assert result.state.preprocessed.count == 3
        window = MainWindow(service.study)
        window.resize(1280, 900)
        window.show()
        app.processEvents()
        panel = open_workflow_panel(window, 1, timeout_ms=15_000)
        completed = set()
        for cycle in range(2):
            if cycle:
                reset = service.execute(ResetPreprocessCommand(confirmed=True))
                assert reset.ok, reset.message
                app.processEvents()
            panel.update_panel()
            app.processEvents()
            completed.add(_filter_and_render(app, panel, service))
        assert len(completed) == 2
    finally:
        if window is None:
            service.close()
        else:
            window.close()
            _wait(app, lambda: not window.isVisible(), 30)


def _filter_and_render(app, panel, service) -> str:
    from XBrainLab.backend.application import PreprocessCommand, PreprocessOperation
    from XBrainLab.backend.application.owned_work import OwnedWorkPhase
    from XBrainLab.ui.application_capabilities import execute_application_command_async
    from XBrainLab.ui.async_command_runner import application_command_registry

    preview = panel.preview_widget
    tabs = preview.plot_tabs
    results, errors, threads, operations = [], [], [], []
    execute = service.execute

    def record_thread(command, **kwargs):
        if isinstance(command, PreprocessCommand):
            threads.append(threading.current_thread().name)
        return execute(command, **kwargs)

    def exercise_preview(tick):
        if tick % 5 == 0:
            tabs.setCurrentIndex((tabs.currentIndex() + 1) % 2)
        if tick % 7 == 0:
            preview.time_spin.setValue((tick % 20) / 10.0)

    with patch.object(service, "execute", record_thread):
        started = execute_application_command_async(
            panel.sidebar,
            PreprocessCommand(
                operation=PreprocessOperation.BANDPASS, low_freq=1.0, high_freq=40.0
            ),
            on_result=results.append,
            on_error=errors.append,
            busy_target=panel,
            on_operation_started=operations.append,
        )
        assert started
        _wait(app, lambda: results or errors, 180, exercise_preview)
        assert not errors, errors
        (result,) = results
        assert result.ok, result.message
        assert result.state.preprocessed.count == 3
        _wait(
            app,
            lambda: application_command_registry().active_count(panel.sidebar) == 0,
            10,
        )

    assert threads == ["XBrainLab-preprocess"]
    (operation_id,) = operations
    assert service.get_owned_operation(operation_id).phase is OwnedWorkPhase.COMPLETED
    panel.update_panel()
    app.processEvents()
    for index, curve in enumerate(("time_current_curve", "freq_current_curve")):
        tabs.setCurrentIndex(index)
        panel.update_plot_only()
        app.processEvents()
        values = getattr(preview, curve).xData
        assert values is not None and len(values) > 0, curve
    return operation_id


if __name__ == "__main__":
    _run_child()
