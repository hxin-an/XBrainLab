"""Replaying a manual montage preserves the desk's BIDS restore action."""

import threading
from contextlib import closing

from tests.integration import script_study as scripts
from XBrainLab import Session
from XBrainLab.backend.application.bids_montage_coordinator import (
    BidsMontagePreparationCoordinator,
)
from XBrainLab.backend.application.commands import ResetPreprocessCommand
from XBrainLab.scripting.execution import build_script_session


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
    root, source = scripts.bids_layout_files(tmp_path)
    with scripts.analysis() as (original, service):
        _import(original, root, source)
        assert service.wait_for_background_tasks(timeout=5)
        original_bids = service.bids_montage_preparation.effective_montage()
        assert original_bids is not None, service.bids_montage_preparation.snapshot()
        original.set_electrode_layout(
            channels=list(original_bids.channel_names),
            positions_m=list(original_bids.positions_m),
            name="Reviewed",
        )
        assert service.get_state().electrode_layout.bids_restore_available
        script = scripts.export(service)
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
            with scripts.analysis(script) as (replay, rebuilt):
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
    root, source = scripts.bids_layout_files(tmp_path)
    with scripts.analysis() as (original, service):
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
        script = scripts.export(service)
        import_data = Session.import_data

        def import_with_ready_sidecars(replay, *args, **kwargs):
            import_data(replay, *args, **kwargs)
            replay_service = scripts.backend(replay)
            assert replay_service.wait_for_background_tasks(timeout=5)
            automatic = replay_service.bids_montage_preparation.effective_montage()
            assert automatic is not None and automatic.source == "bids"

        monkeypatch.setattr(Session, "import_data", import_with_ready_sidecars)
        with scripts.analysis(script) as (_, rebuilt):
            assert not rebuilt.get_state().electrode_layout.bids_restore_available
            assert (
                rebuilt.bids_montage_preparation.effective_montage()
                == service.bids_montage_preparation.effective_montage()
            )


def test_reset_discovers_bids_geometry_after_single_file_import_and_replays_in_window(
    tmp_path,
):
    _, source = scripts.bids_layout_files(tmp_path)
    with (
        scripts.analysis() as (original, service),
        scripts.analysis() as (desktop, target),
    ):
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
            script = scripts.export(service)
            with closing(build_script_session(script)) as replay:
                scripts.apply_script(
                    target,
                    replay,
                    target.get_view_publication().generation,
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
