"""Replaying a manual montage preserves the desk's BIDS restore action."""

import threading
from contextlib import closing

from tests.integration.io.test_python_script_projection import _write_eeg
from XBrainLab import Session
from XBrainLab.backend.application.bids_montage_coordinator import (
    BidsMontagePreparationCoordinator,
)
from XBrainLab.backend.application.commands import ResetPreprocessCommand
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.scripting.execution import build_script_session


def _bids_layout_files(tmp_path):
    root = tmp_path / "bids"
    eeg = root / "sub-01" / "eeg"
    eeg.mkdir(parents=True)
    source = eeg / "sub-01_task-rest_eeg.fif"
    _write_eeg(source)
    (root / "dataset_description.json").write_text(
        '{"Name":"montage","BIDSVersion":"1.9.0"}'
    )
    (eeg / "sub-01_electrodes.tsv").write_text(
        "name\tx\ty\tz\nC3\t-0.07\t0.0\t0.05\nC4\t0.07\t0.0\t0.05\nCz\t0.0\t0.06\t0.09\n"
    )
    (eeg / "sub-01_coordsystem.json").write_text(
        '{"EEGCoordinateSystem":"CapTrak","EEGCoordinateUnits":"m"}'
    )
    return root, source


def _import(session, root, source):
    session.import_data(
        root,
        source_hint="bids",
        choices={"selected_eeg_files": [str(source)], "skip_labels": True},
        confirmed=True,
    )


def test_manual_layout_waits_for_previously_available_bids_fallback(
    tmp_path, monkeypatch
):
    root, source = _bids_layout_files(tmp_path)
    with closing(Session()) as original:
        _import(original, root, source)
        service = get_application_service(original.study)
        assert service.wait_for_background_tasks(timeout=5)
        original_bids = service.bids_montage_preparation.effective_montage()
        assert original_bids is not None, service.bids_montage_preparation.snapshot()
        original.set_electrode_layout(
            channels=list(original_bids.channel_names),
            positions_m=list(original_bids.positions_m),
            name="Reviewed",
        )
        assert service.get_state().electrode_layout.bids_restore_available
        script, reason = service.get_python_script_preview()
        assert not reason, reason
        # The sidecar read is real. Hold its worker until replay either waits for it
        # or supersedes it with the manual layout before it can publish.
        gate = threading.Event()
        run = BidsMontagePreparationCoordinator._run
        wait_idle = BidsMontagePreparationCoordinator.wait_for_idle
        select = BidsMontagePreparationCoordinator.select_manual

        def delayed(self, work):
            assert gate.wait(5)
            return run(self, work)

        def wait(self, timeout=None):
            gate.set()
            return wait_idle(self, timeout)

        def install(self, *args, **kwargs):
            try:
                return select(self, *args, **kwargs)
            finally:
                gate.set()

        monkeypatch.setattr(BidsMontagePreparationCoordinator, "_run", delayed)
        monkeypatch.setattr(BidsMontagePreparationCoordinator, "wait_for_idle", wait)
        monkeypatch.setattr(BidsMontagePreparationCoordinator, "select_manual", install)
        try:
            with closing(build_script_session(script)) as replay:
                rebuilt = get_application_service(replay.study)
                assert rebuilt.wait_for_background_tasks(timeout=5)
                assert rebuilt.get_state().electrode_layout.bids_restore_available
                replay.restore_bids_layout()
                assert (
                    rebuilt.bids_montage_preparation.effective_montage()
                    == original_bids
                )
        finally:
            gate.set()


def test_manual_layout_without_restore_stays_manual_when_sidecars_finish_first(
    tmp_path, monkeypatch
):
    root, source = _bids_layout_files(tmp_path)
    with closing(Session()) as original:
        service = get_application_service(original.study)
        gate = threading.Event()
        run = service.bids_montage_preparation._run

        def delayed(work):
            assert gate.wait(5)
            return run(work)

        monkeypatch.setattr(service.bids_montage_preparation, "_run", delayed)
        try:
            _import(original, root, source)
            original.set_electrode_layout(
                channels=["C3", "C4", "Cz"],
                positions_m=[(-0.07, 0.0, 0.03), (0.07, 0.0, 0.03), (0.0, 0.08, 0.03)],
                name="Manual first",
            )
        finally:
            gate.set()
        assert service.wait_for_background_tasks(timeout=5)
        assert not service.get_state().electrode_layout.bids_restore_available
        script, reason = service.get_python_script_preview()
        assert not reason, reason
        import_data = Session.import_data

        def import_with_ready_sidecars(replay, *args, **kwargs):
            import_data(replay, *args, **kwargs)
            backend = get_application_service(replay.study)
            assert backend.wait_for_background_tasks(timeout=5)
            assert backend.bids_montage_preparation.effective_montage().source == "bids"

        monkeypatch.setattr(Session, "import_data", import_with_ready_sidecars)
        with closing(build_script_session(script)) as replay:
            rebuilt = get_application_service(replay.study)
            assert not rebuilt.get_state().electrode_layout.bids_restore_available
            assert (
                rebuilt.bids_montage_preparation.effective_montage()
                == service.bids_montage_preparation.effective_montage()
            )


def test_reset_discovers_bids_geometry_after_single_file_import_and_replays_in_window(
    tmp_path,
):
    _, source = _bids_layout_files(tmp_path)
    with closing(Session()) as original, closing(Session()) as desktop:
        service = get_application_service(original.study)
        original.import_data(
            source, source_hint="file", choices={"skip_labels": True}, confirmed=True
        )
        assert service.get_state().electrode_layout.source is None
        original.resample(100)
        assert service.execute(ResetPreprocessCommand(confirmed=True)).ok
        assert service.wait_for_background_tasks(timeout=5)
        automatic = service.bids_montage_preparation.effective_montage()
        assert automatic is not None and automatic.source == "bids"
        for manual in (False, True):
            if manual:
                original.set_electrode_layout(
                    channels=automatic.channel_names,
                    positions_m=automatic.positions_m,
                    name="Manual",
                )
                assert service.get_state().electrode_layout.bids_restore_available
            script, reason = service.get_python_script_preview()
            assert not reason, reason
            target = get_application_service(desktop.study)
            with closing(build_script_session(script)) as replay:
                target.apply_python_script_study(
                    replay.study,
                    expected_publication_generation=target.get_view_publication().generation,
                    confirmed=True,
                )
            assert (
                target.get_state().electrode_layout
                == service.get_state().electrode_layout
            )
            assert (
                target.bids_montage_preparation.effective_montage()
                == service.bids_montage_preparation.effective_montage()
            )
        desktop.restore_bids_layout()
        assert target.bids_montage_preparation.effective_montage() == automatic
