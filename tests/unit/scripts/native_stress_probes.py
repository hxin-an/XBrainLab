"""Qt/native failure probes invoked by the bounded subprocess test."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scripts.validation import run_ui_native_render_stress as stress
from tests.integration.ui import test_preprocess_async_filter_lifecycle as filters


class _BeforeGui(RuntimeError):
    pass


@pytest.mark.parametrize("worker_kind", ["engine", "probe"])
@pytest.mark.parametrize("heartbeat_running", [True, False])
def test_active_worker_deletion_observes_real_delayed_or_stopped_heartbeat(
    qapp, monkeypatch, worker_kind, heartbeat_running
):
    from PyQt6 import sip
    from PyQt6.QtCore import QTimer

    heartbeat = QTimer()
    observed_ticks = []
    deleted_views = []
    owners = []
    original_delete = stress.Saliency3DPlotWidget.deleteLater

    def delete_with_controlled_heartbeat(view):
        deleted_views.append(view)
        owners.append(view._worker_pool_owner)
        # Reset a real Qt timer immediately before deletion so the next tick
        # falls outside the old fixed 12 ms observation window.
        heartbeat.stop()
        if heartbeat_running:
            heartbeat.start(250)
        original_delete(view)

    def record_tick():
        if deleted_views:
            owner = owners[-1]
            observed_ticks.append(
                (
                    sip.isdeleted(deleted_views[-1]),
                    not sip.isdeleted(owner) and owner.active_worker_count == 1,
                )
            )

    heartbeat.timeout.connect(record_tick)
    monkeypatch.setattr(stress, "QTimer", lambda: heartbeat)
    monkeypatch.setattr(
        stress.Saliency3DPlotWidget, "deleteLater", delete_with_controlled_heartbeat
    )

    safe, late_callbacks, _ticks = stress._exercise_one_active_3d_worker_deletion(
        app=qapp, worker_kind=worker_kind
    )

    # Neither outcome may abandon the real running worker or its cleanup owner.
    assert len(deleted_views) == len(owners) == 1
    assert sip.isdeleted(deleted_views[0])
    assert sip.isdeleted(owners[0])
    assert not heartbeat.isActive()
    assert late_callbacks == 0
    assert safe is heartbeat_running
    if heartbeat_running:
        assert (True, True) in observed_ticks
    else:
        assert observed_ticks == []


@pytest.mark.parametrize("worker_kind", ["engine", "probe"])
def test_deleted_view_rejects_a_late_finished_callback(qapp, monkeypatch, worker_kind):
    from PyQt6 import sip

    delete = stress.Saliency3DPlotWidget.deleteLater
    deliveries = []

    def delete_with_unguarded_finish(view):
        worker = (
            view._engine_worker
            if worker_kind == "engine"
            else view._runtime_probe_worker
        )

        def deliver():
            deliveries.append(sip.isdeleted(view))
            view._on_worker_finished(worker)

        # Only finished bypasses the live receiver guard. Result and error are untouched.
        worker.signals.finished.connect(deliver)
        delete(view)

    monkeypatch.setattr(
        stress.Saliency3DPlotWidget, "deleteLater", delete_with_unguarded_finish
    )
    safe, late_callbacks, _ = stress._exercise_one_active_3d_worker_deletion(
        app=qapp, worker_kind=worker_kind
    )
    assert deliveries == [True]
    assert late_callbacks == 1
    assert not safe


def test_stress_failure_returns_nonzero(monkeypatch, tmp_path):
    source = tmp_path / "recording.gdf"
    source.touch()
    monkeypatch.setattr(sys, "argv", [stress.__file__, "--fixture", str(source)])
    monkeypatch.setattr(
        stress, "run_stress", MagicMock(side_effect=RuntimeError("worker failed"))
    )
    assert stress.main() == 1


@pytest.mark.parametrize("owned", [True, False])
def test_active_render_close_releases_blocked_workers_on_failure(
    qapp, monkeypatch, owned
):
    from PyQt6 import sip
    from PyQt6.QtCore import QSignalBlocker, QThreadPool

    from scripts.validation.capture_config import isolated_capture_config
    from XBrainLab.backend.application import get_application_service
    from XBrainLab.backend.application.owned_work import OwnedWorkKind
    from XBrainLab.ui.main_window import MainWindow
    from XBrainLab.ui.panels.visualization.panel import VisualizationPanel

    class BlockedRender(stress._StressSaliencyFixture):
        def block_next_render(self, *, started, release):
            super().block_next_render(started=started, release=release)
            started.set()

    unrelated = []

    def fail_pump():
        assert unrelated
        raise RuntimeError("lost window")

    with isolated_capture_config():
        service = get_application_service()
        runtime = BlockedRender(service)
        window = MainWindow(service.study)
        panel = VisualizationPanel(parent=window)
        pool = QThreadPool()
        operation = None
        try:
            if owned:
                operation = service.owned_work.begin(
                    OwnedWorkKind.RENDER, cancellable=True
                )
                service.owned_work.claim_start(operation.operation_id)
            # Hold both jobs before scheduling. A failed pump must release both
            # barriers even though neither job can dispatch its finished signal.
            expected = "lost window" if owned else "Desktop does not own"
            with QSignalBlocker(panel.tabs), monkeypatch.context() as faults:
                faults.setattr(pool, "start", unrelated.append)
                faults.setattr(qapp, "processEvents", fail_pump)
                faults.setattr(panel, "native_render_work_idle", lambda: False)
                panel.tabs.setCurrentIndex(1)
                with pytest.raises(RuntimeError, match=expected):
                    stress._exercise_active_render_close(
                        app=qapp,
                        window=window,
                        visualization_panel=panel,
                        runtime=runtime,
                        application_service=service,
                        thread_pool=pool,
                        interactive_3d_status="SKIP",
                    )
            assert panel.tabs.currentIndex() == 0
            assert not panel.native_render_resources_finalized()
            assert runtime._barrier is not None
            assert runtime._barrier[1].is_set()
            if owned:
                [work] = unrelated
                assert work._release.is_set()
            else:
                assert not unrelated
        finally:
            if operation is not None:
                service.owned_work.finish_cancelled(operation.operation_id)
            panel.cleanup()
            panel.finalize_native_render_resources()
            sip.delete(window)
            service.close()


@pytest.mark.parametrize("filter_session", [True, False])
@pytest.mark.parametrize("fail", [False, True])
def test_native_stress_main_isolates_and_restores_host_preferences(
    monkeypatch, tmp_path, filter_session, fail
):
    from PyQt6.QtCore import QByteArray

    from XBrainLab.ui.qt_settings import application_settings

    host = tmp_path / "host config"
    host.mkdir()
    host_settings = host / "settings.json"
    host_settings.write_bytes(b'{"host": true}\n')
    fixture = tmp_path / "fixture.gdf"
    fixture.write_bytes(b"fixture")
    monkeypatch.setenv("XBRAINLAB_CONFIG_DIR", str(host))
    observed = []

    def fake_stress(*_args, **_kwargs):
        isolated = Path(os.environ["XBRAINLAB_CONFIG_DIR"])
        assert isolated != host
        assert isolated.is_dir()
        settings = application_settings()
        settings.setValue("stress-probe", QByteArray(b"isolated"))
        settings.sync()
        observed.append(isolated)
        if fail:
            raise _BeforeGui
        return {"interactive_3d_probe": {"status": "SKIP"}}

    if filter_session:
        monkeypatch.setattr(filters, "_exercise_filters", fake_stress)
        if fail:
            with pytest.raises(_BeforeGui):
                filters._run_child()
        else:
            filters._run_child()
    else:
        monkeypatch.setattr(stress, "run_stress", fake_stress)
        monkeypatch.setattr(
            sys, "argv", [stress.__file__, "--fixture", str(fixture), "--cycles", "1"]
        )
        assert stress.main() == (1 if fail else 0)
    assert os.environ["XBRAINLAB_CONFIG_DIR"] == str(host)
    assert host_settings.read_bytes() == b'{"host": true}\n'
    assert observed and all(not path.exists() for path in observed)


def test_async_stress_failed_import_releases_real_application_service(
    qapp, tmp_path: Path
) -> None:
    from XBrainLab.backend.application import ApplicationService

    service = ApplicationService()
    try:
        with pytest.raises(RuntimeError):
            filters._run_session(qapp, service, [str(tmp_path / "missing.gdf")])
        assert service.is_closed
    finally:
        service.close()


def test_native_stress_failed_load_restores_exception_hook(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.ui import preprocess_native_probe as runner

    original_hook = sys.excepthook
    monkeypatch.setattr(runner, "load_gdf_file", lambda _path: None)
    try:
        with pytest.raises(RuntimeError, match="Could not load real GDF"):
            runner.run_stress(tmp_path / "missing.gdf", cycles=1)
        assert sys.excepthook is original_hook
    finally:
        sys.excepthook = original_hook


@pytest.mark.parametrize("emit_update", [True, False])
def test_native_stress_observes_debounced_update_or_fails_closed(
    qapp, monkeypatch: pytest.MonkeyPatch, emit_update: bool
) -> None:
    from tests.integration.ui import preprocess_native_probe as runner

    def delayed_update(widget):
        if emit_update:
            widget.plot_timer.start(150)
        else:
            widget.plot_timer.stop()

    monkeypatch.setattr(runner.PreviewWidget, "_on_plot_param_changed", delayed_update)
    if emit_update:
        runner.run_stress(runner.DEFAULT_FIXTURE, cycles=1)
    else:
        with pytest.raises(TimeoutError, match="plot update"):
            runner.run_stress(runner.DEFAULT_FIXTURE, cycles=1)


def test_saliency_failure_releases_render_and_stops_timer(qapp, monkeypatch):
    timer = stress.QTimer()
    pump = stress._pump_events
    owners = []

    def abort_during_render(app, milliseconds=30):
        for view in app.topLevelWidgets():
            if isinstance(view, stress.BaseSaliencyView):
                owner = view._render_cleanup_owner
                if owner.active_worker_count:
                    owners.append(owner)
                    raise RuntimeError("injected GUI failure")
        pump(app, milliseconds)

    monkeypatch.setattr(stress, "QTimer", lambda: timer)
    monkeypatch.setattr(stress, "_pump_events", abort_during_render)
    with pytest.raises(RuntimeError, match="injected GUI failure"):
        stress._exercise_saliency_lifecycle(app=qapp, cycles=1)

    [owner] = owners
    # The blocked render times out after three seconds if it is abandoned.
    assert owner.thread_pool.waitForDone(1500)
    assert not timer.isActive()
    stress._pump_until(qapp, lambda: stress.sip.isdeleted(owner))
