"""Application boundary: montage behavior."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from threading import Event

import numpy as np
import pytest

from tests.split_data import materialized_dataset, split_epochs
from tests.unit.backend.application.application_test_support import (
    _positive_epoch_data,
    _sample_recording,
)
from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationService,
    ApplyMontageCommand,
    ClearDatasetsCommand,
    CommandName,
    RemoveFilesCommand,
)
from XBrainLab.backend.application.bids_montage_preparation import (
    AggregateMontageCompatibility,
    BidsMontageRecordingRequest,
    BidsMontageResourceReceipt,
    MontagePreparationSnapshot,
    RecordingMontagePreparation,
)
from XBrainLab.backend.application.montage_preparation_lifecycle import (
    ManualMontageOverride,
)
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.trainer import Trainer


def _three_channel_study() -> Study:
    study = Study()
    study.data_manager.loaded_data_list = [
        _minimal_raw(Path("sub-01_task-rest_eeg.fif"), channel_names=("C3", "Cz", "C4"))
    ]
    return study


def test_apply_montage_command_routes_confirmed_positions():
    service = ApplicationService(_three_channel_study())
    result = service.execute(
        ApplyMontageCommand(
            channels=["C3", "Cz", "C4"],
            positions=[(-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0)],
            montage_name="standard_1020",
        ),
    )

    assert result.ok is True
    assert result.command_name == CommandName.APPLY_MONTAGE.value
    effective = service.bids_montage_preparation.effective_montage()
    assert effective is not None
    assert effective.channel_names == ("C3", "Cz", "C4")


def test_removing_file_refreshes_montage_for_the_remaining_recording(monkeypatch):
    service = ApplicationService(Study())
    first, remaining = _sample_recording(), _sample_recording("remaining.fif")
    service.study.set_loaded_data_list([first, remaining])
    admitted = []

    def schedule(recordings):
        admitted.extend(recordings)
        return MontagePreparationSnapshot.pending(
            generation=1,
            recording_paths=tuple(row.get_filepath() for row in recordings),
        )

    monkeypatch.setattr(
        service.bids_montage_preparation, "synchronize_loaded_recordings", schedule
    )
    result = service.execute(RemoveFilesCommand(indices=[0]))

    assert result.ok, result.message
    assert admitted == [remaining]
    assert result.diagnostics["montage_preparation"]["state"] == "pending"


def test_manual_montage_publishes_only_validated_coordinates() -> None:
    from XBrainLab.backend.application.bids_montage_coordinator import (
        BidsMontagePreparationCoordinator,
    )

    class ChangingCoordinate(float):
        reads = 0

        def __float__(self):
            self.reads += 1
            return -1.0 if self.reads == 1 else float("nan")

    x = ChangingCoordinate(-1.0)
    channels = ("C3", "Cz", "C4")
    layout = BidsMontagePreparationCoordinator().build_manual_override(
        name="manual",
        selected_channel_names=channels,
        channel_names=channels,
        positions=[(x, 0, 0), (0, 1, 0), (1, 0, 0)],
    )
    assert layout.positions_m == ((-1, 0, 0), (0, 1, 0), (1, 0, 0))
    assert x.reads == 1


def test_clear_datasets_preserves_epoch_scoped_manual_montage() -> None:
    service = ApplicationService(Study())
    epoch = split_epochs(stride=32, samples=16)
    service.study.data_manager.epoch_data = epoch
    service.study.data_manager.datasets = [materialized_dataset(epoch)]
    service.bids_montage_preparation.select_manual(
        ManualMontageOverride(
            name="manual",
            channel_names=("C3", "C4"),
            positions_m=((0.0, 0.1, 0.0), (0.0, -0.1, 0.0)),
            coordinate_frame="head",
        )
    )
    service.get_state()

    result = service.execute(ClearDatasetsCommand(confirmed=True))

    assert result.ok is True
    assert result.state.dataset.available is False
    assert result.state.epoch.available is True
    assert result.state.visualization.montage_source == "manual"
    effective = service.bids_montage_preparation.effective_montage()
    assert effective is not None
    assert effective.source == "manual"
    service.close()


@pytest.mark.parametrize("failure", ["refresh", "projection"])
@pytest.mark.parametrize(
    "recovery", ["view", "intervening_read", "script_wait", "still_failing"]
)
def test_bids_montage_failure_retains_candidate_until_view_recovers(
    failure, recovery, monkeypatch
) -> None:
    service = ApplicationService(Study())
    service.study.data_manager.epoch_data = _positive_epoch_data()
    service.get_state()
    request = BidsMontageRecordingRequest(
        recording_path="/tmp/sub-01_task-rest_eeg.fif",
        channel_names=("C3", "C4"),
        channel_types=("eeg", "eeg"),
    )

    def admit(recordings) -> BidsMontageResourceReceipt:
        return BidsMontageResourceReceipt(
            recording_resources=tuple((item.recording_path, ()) for item in recordings)
        )

    def prepare(recordings, *, generation, **_kwargs):
        paths = tuple(item.recording_path for item in recordings)
        return MontagePreparationSnapshot(
            state="ready",
            generation=generation,
            requested_recording_paths=paths,
            recordings=tuple(
                RecordingMontagePreparation(
                    recording_path=item.recording_path,
                    state="ready",
                    recording_channel_names=item.channel_names,
                    channel_names=item.channel_names,
                    positions_m=((0.1, 0.0, 0.0), (-0.1, 0.0, 0.0)),
                    coordinate_system="CapTrak",
                    coordinate_frame="head",
                    coordinate_units="m",
                    source_coordinate_units="m",
                )
                for item in recordings
            ),
            aggregate=AggregateMontageCompatibility(
                compatible=True,
                channel_names=("C3", "C4"),
                positions_m=((0.1, 0.0, 0.0), (-0.1, 0.0, 0.0)),
                coordinate_frame="head",
                coordinate_units="m",
            ),
        )

    service.bids_montage_preparation._admit = admit
    service.bids_montage_preparation._prepare = prepare
    epoch = service.study.epoch_data
    assert epoch is not None
    previous = [(0.0, 0.1, 0.0), (0.0, -0.1, 0.0)]
    epoch.channel_position = previous
    owner, method = (
        (service.state_snapshot, "build")
        if failure == "refresh"
        else (epoch, "set_channel_positions")
    )
    original = getattr(owner, method)
    refresh_attempted = Event()

    def fail_once(*args, **kwargs):
        if recovery == "still_failing" or not refresh_attempted.is_set():
            refresh_attempted.set()
            raise RuntimeError("forced montage failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, method, fail_once)
    pending = service.bids_montage_preparation.start((request,))
    assert pending.state == "pending"
    assert refresh_attempted.wait(timeout=2.0)
    assert service.bids_montage_preparation.wait_for_idle(timeout=2.0)

    failed_view = service._view_coordinator.committed()
    assert failed_view.usable is False
    assert epoch.channel_position == previous
    assert service.bids_montage_preparation.snapshot().state == "pending"

    if recovery == "intervening_read":
        # An intervening read can publish the pending status again.
        service.get_state()
    if recovery == "still_failing":
        assert not service.wait_for_background_tasks(timeout=2.0)
        assert service.bids_montage_preparation.has_pending_promotion
        assert not service._view_coordinator.committed().usable
        assert epoch.channel_position == previous
        service.close()
        return
    if recovery == "script_wait":
        assert service.wait_for_background_tasks(timeout=2.0)
        assert not service.bids_montage_preparation.has_pending_promotion
    recovered = service.get_view_publication()

    assert recovered.usable is True
    assert epoch.channel_position == [(0.1, 0.0, 0.0), (-0.1, 0.0, 0.0)]
    assert recovered.state.visualization.montage_preparation_state == "ready"
    assert recovered.state.visualization.montage_source == "bids"
    assert service.bids_montage_preparation.snapshot().state == "ready"
    service.close()


def test_apply_montage_rejects_partial_layout_without_changing_epoch_identity():
    study = Study()
    epoch = _positive_epoch_data()
    study.data_manager.epoch_data = epoch
    raw = _sample_recording()
    study.data_manager.loaded_data_list = [raw]
    service = ApplicationService(study)

    result = service.execute(
        ApplyMontageCommand(
            channels=["C3"],
            positions=[(0.0, 0.0, 1.0)],
        ),
    )

    assert result.failed is True
    assert study.epoch_data is epoch
    assert epoch.get_channel_names() == ["C3", "C4"]
    assert epoch.channel_position is None


_CHANNELS = ("C3", "Cz", "C4")
_TOPOGRAPHY = ((-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0))


def test_reapplying_montage_with_new_positions_marks_visualization_changed():
    study = _three_channel_study()
    epoch = _positive_epoch_data()
    epoch.ch_names = list(_CHANNELS)
    epoch.data = np.zeros((6, 3, 16), dtype=np.float32)
    epoch.channel_position = list(_TOPOGRAPHY)
    study.data_manager.epoch_data = epoch
    updated = [(-0.9, 0.0, 0.0), (0.0, 1.1, 0.0), (0.9, 0.0, 0.0)]
    with closing(ApplicationService(study)) as service:
        for name, positions in (("custom-a", list(_TOPOGRAPHY)), ("custom-b", updated)):
            result = service.execute(
                ApplyMontageCommand(
                    channels=list(_CHANNELS), positions=positions, montage_name=name
                )
            )
            assert result.ok
    assert result.changed_state.visualization_changed
    assert result.state.visualization.montage_channels == list(_CHANNELS)
    assert result.state.visualization.montage_positions == list(map(list, updated))
    np.testing.assert_allclose(epoch.channel_position, updated)


def _topographic_layout(count=3):
    return ApplyMontageCommand(
        channels=list(_CHANNELS[:count]),
        electrode_names=list(_CHANNELS[:count]),
        positions=list(_TOPOGRAPHY[:count]),
    )


def _publish_retained_geometry(service, positions):
    request = BidsMontageRecordingRequest(
        recording_path="/tmp/sub-01_task-rest_eeg.fif",
        channel_names=_CHANNELS[: len(positions)],
        channel_types=("eeg",) * len(positions),
    )
    work = service.bids_montage_preparation._lifecycle.begin((request,))
    admitted_request = work.recordings[0]
    retained = MontagePreparationSnapshot(
        state="ready",
        generation=work.generation,
        requested_recording_paths=(admitted_request.recording_path,),
        recordings=(
            RecordingMontagePreparation(
                recording_path=admitted_request.recording_path,
                state="ready",
                recording_channel_names=request.channel_names,
                channel_names=request.channel_names,
                positions_m=positions,
                coordinate_system="CapTrak",
                coordinate_frame="head",
                coordinate_units="m",
                source_coordinate_units="m",
            ),
        ),
        aggregate=AggregateMontageCompatibility(
            compatible=True,
            channel_names=request.channel_names,
            positions_m=positions,
            coordinate_frame="head",
            coordinate_units="m",
        ),
    )
    assert service.bids_montage_preparation._lifecycle.publish(work, retained).accepted


@pytest.mark.parametrize("source", ["manual", "bids"])
@pytest.mark.parametrize("count", [2, 3], ids=["partial", "complete"])
def test_topography_requires_all_current_channels(source, count):
    with closing(ApplicationService(_three_channel_study())) as service:
        montage = service.bids_montage_preparation
        if source == "bids":
            _publish_retained_geometry(service, _TOPOGRAPHY[:count])
            assert service.execute(_topographic_layout()).ok
            command = ApplyMontageCommand(restore_bids=True)
        else:
            command = _topographic_layout(count)
            if count == 2:
                montage.select_manual(
                    ManualMontageOverride(
                        name="existing",
                        channel_names=("C3",),
                        positions_m=((0.0, 0.0, 1.0),),
                        coordinate_frame="head",
                    )
                )
        previous = montage.snapshot(), montage.effective_montage()
        result = service.execute(command)
        effective = montage.effective_montage()
        assert effective is not None
        if count == 2:
            assert result.failed
            assert (montage.snapshot(), effective) == previous
            if source == "manual":
                assert effective.name == "existing"
        else:
            assert result.ok
            assert effective.source == source
            assert effective.channel_names == _CHANNELS


def test_peer_keeps_layout_and_receives_publication_after_origin_closes():
    study = _three_channel_study()
    with (
        closing(ApplicationService(study)) as writer,
        closing(ApplicationService(study)) as reader,
    ):
        delivered = []
        reader.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, delivered.append)
        _publish_retained_geometry(writer, _TOPOGRAPHY)
        assert writer.execute(_topographic_layout()).ok
        manual = writer.get_view_publication()
        assert delivered == [manual]
        assert reader.get_state().electrode_layout.source == "manual"
        writer.close()
        assert reader.get_view_publication() == manual
        assert reader.execute(ApplyMontageCommand(restore_bids=True)).ok
        restored = reader.get_view_publication()
        assert restored.state.electrode_layout.source == "bids"
        assert restored.generation > manual.generation

    with closing(ApplicationService(study)) as reopened:
        assert reopened.get_view_publication().generation > restored.generation


@pytest.mark.parametrize("shape", [(2, 10), (2, 1, 10), (2, 3, 10)])
def test_apply_montage_checks_epoch_axis_before_changing_layout(shape) -> None:
    study = _three_channel_study()
    epoch = Epochs([])
    epoch.ch_names = ["C3", "Cz", "C4"]
    epoch.data = np.zeros(shape)
    study.data_manager.epoch_data = epoch
    service = ApplicationService(study)
    service.bids_montage_preparation.select_manual(
        ManualMontageOverride(
            name="existing",
            channel_names=("C3",),
            positions_m=((0.0, 0.0, 0.0),),
            coordinate_frame="head",
        )
    )

    result = service.execute(
        ApplyMontageCommand(
            montage_name="replacement",
            channels=["C3", "Cz", "C4"],
            positions=[(-0.07, 0, 0), (0, 0.07, 0), (0.07, 0, 0)],
        )
    )

    layout = service.bids_montage_preparation.effective_montage()
    assert layout is not None
    if shape == (2, 3, 10):
        assert result.ok and layout.name == "replacement"
    else:
        assert result.failed and layout.name == "existing"


@pytest.mark.parametrize(
    "command",
    [
        ApplyMontageCommand(channels=["C3", "C3"], positions=[(0, 0, 0), (0, 0, 0)]),
        ApplyMontageCommand(
            channels=["C3"], positions=[(0, 0, 0)], electrode_names=[""]
        ),
        ApplyMontageCommand(
            channels=["C3", "C4"],
            positions=[(0, 0, 0), (0, 0, 0)],
            electrode_names=["Cz", "Cz"],
        ),
        ApplyMontageCommand(channels=[" C3"], positions=[(0, 0, 0)]),
        ApplyMontageCommand(channels=["C3"], positions=[(float("nan"), 0, 0)]),
        ApplyMontageCommand(channels=["C3"], positions=[(float("inf"), 0, 0)]),
        ApplyMontageCommand(channels=["C3"], positions=[(0, 0, 0)], electrode_names=[]),
    ],
)
def test_invalid_montage_payload_preserves_existing_effective_layout(command) -> None:
    study = Study()
    study.data_manager.loaded_data_list = [_sample_recording()]
    service = ApplicationService(study)
    service.bids_montage_preparation.select_manual(
        ManualMontageOverride(
            name="existing",
            channel_names=("C4",),
            positions_m=((0.1, 0.2, 0.3),),
            coordinate_frame="head",
        )
    )

    result = service.execute(command)

    assert result.failed is True
    effective = service.bids_montage_preparation.effective_montage()
    assert effective is not None
    assert effective.name == "existing"
    assert effective.channel_names == ("C4",)
    assert effective.positions_m == ((0.1, 0.2, 0.3),)


def test_apply_montage_trainer_allows_first_attach_then_freezes_layout() -> None:
    study = _three_channel_study()
    study.training_manager.trainer = Trainer([])
    service = ApplicationService(study)
    command = ApplyMontageCommand(
        channels=["C3", "Cz", "C4"],
        positions=[(-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0)],
        montage_name="first",
    )

    first = service.execute(command)
    exact = service.execute(command)
    replacement = service.execute(
        ApplyMontageCommand(
            channels=["C3", "Cz", "C4"],
            positions=[(-0.9, 0.0, 0.0), (0.0, 1.1, 0.0), (0.9, 0.0, 0.0)],
            montage_name="other",
        )
    )

    assert first.ok is True
    assert exact.ok is True
    assert exact.diagnostics["layout_noop"] is True
    assert replacement.failed is True
    effective = service.bids_montage_preparation.effective_montage()
    assert effective is not None
    assert effective.channel_names == ("C3", "Cz", "C4")


def _three_channel_service() -> ApplicationService:
    study = _three_channel_study()
    epoch = _positive_epoch_data()
    epoch.data = np.zeros((len(epoch.label), 3, 16), dtype=np.float32)
    epoch.ch_names = ["C3", "Cz", "C4"]
    study.data_manager.epoch_data = epoch
    return ApplicationService(study)


@pytest.mark.parametrize("case", ["mixed", "missing", "trainer", "restore"])
def test_restore_bids_preserves_manual_layout_until_valid(case):
    positions = ((-0.1, 0.0, 0.0), (0.0, 0.1, 0.0), (0.1, 0.0, 0.0))
    with closing(_three_channel_service()) as service:
        manual = list(positions)
        if case != "missing":
            _publish_retained_geometry(service, positions)
            manual[1] = (0.0, -0.1, 0.0)
        assert service.execute(
            ApplyMontageCommand(
                channels=list(_CHANNELS), positions=manual, montage_name="manual"
            )
        ).ok
        if case == "trainer":
            service.study.training_manager.trainer = Trainer([])
        command = (
            ApplyMontageCommand(
                channels=["C3"], positions=[(0.0, 0.0, 0.1)], restore_bids=True
            )
            if case == "mixed"
            else ApplyMontageCommand(restore_bids=True)
        )
        result = service.execute(command)
        effective = service.bids_montage_preparation.effective_montage()
        assert effective is not None
        if case == "restore":
            assert result.ok
            assert result.state.electrode_layout.source == "bids"
            assert effective.positions_m == positions
            assert service.study.epoch_data.channel_position == list(positions)
        else:
            assert result.failed
            assert effective.source == "manual"
            assert effective.positions_m == tuple(manual)
