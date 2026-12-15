"""Isolation, cancellation and publication for real preprocessing recipes."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import mne
import numpy as np
import pytest

from XBrainLab.backend.application import ApplicationService, PreprocessCommand
from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    OwnedWorkKind,
    OwnedWorkPhase,
    OwnedWorkRegistry,
)
from XBrainLab.backend.preprocessor import (
    Filtering,
    Resample,
    TimeEpoch,
    WindowEpoch,
    base,
)
from XBrainLab.backend.preprocessor.state import PreprocessStep
from XBrainLab.backend.study import Study

from .preprocess_test_support import _minimal_raw


def _study(count=1):
    study = Study()
    rows = []
    for index in range(count):
        raw = _minimal_raw(
            Path(f"recording-{index}.fif"), sfreq=200, channel_names=("C3", "C4")
        )
        raw.get_mne().apply_function(lambda data: np.sin(np.arange(len(data))))
        raw.set_event(np.array([[200, 0, 1], [600, 0, 2]]), {"left": 1, "right": 2})
        raw.add_preprocess(f"loaded-{index}")
        rows.append(raw)
    study.set_loaded_data_list(rows, force_update=True)
    notifications = []
    study.preprocess_state_service.subscribe(
        "preprocess_changed", lambda: notifications.append("changed")
    )
    return study, notifications


@pytest.mark.parametrize("method", ["z score", "invalid"])
def test_standard_pipeline_uses_one_detached_copy_and_one_publication(method):
    study, notifications = _study(2)
    original = study.preprocessed_data_list
    sources = tuple(original)
    samples = [row.get_mne().get_data() for row in sources]
    service = ApplicationService(study)
    try:
        with (
            patch.object(base, "deepcopy", wraps=base.deepcopy) as clone,
            patch.object(
                study,
                "set_preprocessed_data_list",
                wraps=study.set_preprocessed_data_list,
            ) as commit,
        ):
            result = service.execute(
                PreprocessCommand(
                    "standard",
                    low_freq=4,
                    high_freq=40,
                    notch_freq=50,
                    rate=100,
                    channels=["average"],
                    method=method,
                )
            )
        assert clone.call_count == len(original)
        assert len(original) == len(sources)
        for index, row in enumerate(original):
            assert row is sources[index]
            np.testing.assert_array_equal(row.get_mne().get_data(), samples[index])
            assert row.get_sfreq() == 200
            assert row.get_preprocess_history() == [f"loaded-{index}"]
            assert row.get_runtime_detail("normalization") is None
            assert row.runtime_signals == []
        if method == "invalid":
            assert result.failed and "Unknown normalization method" in result.message
            assert study.preprocessed_data_list is original
            commit.assert_not_called()
            assert not notifications
            return
        assert result.ok, result.message
        commit.assert_called_once_with(study.preprocessed_data_list, force_update=True)
        assert notifications == ["changed"]
        for index, row in enumerate(study.preprocessed_data_list):
            assert row is not original[index]
            assert row.get_preprocess_history() == [
                f"loaded-{index}",
                "Filtering 4 ~ 40 Hz",
                "Notch 50 Hz",
                "Resample to 100Hz",
                "Re-reference (Average)",
                "z score normalization requested (deferred to per-epoch application)",
            ]
            normalization = row.get_runtime_detail("normalization")
            assert (
                isinstance(normalization, dict) and normalization["status"] == "pending"
            )
            assert row.get_sfreq() == 100
            np.testing.assert_array_equal(row.get_event_list()[0][:, 0], [100, 300])
    finally:
        service.close()


def test_standard_pipeline_stops_before_the_next_step_after_cancellation(monkeypatch):
    study, notifications = _study()
    service = ApplicationService(study)
    original = study.preprocessed_data_list
    command = PreprocessCommand("standard", rate=100)
    operation = service.begin_owned_operation(command)
    apply_filter = Filtering.data_preprocess

    def cancel_after_filter(processor, *args, **kwargs):
        result = apply_filter(processor, *args, **kwargs)
        assert service.cancel_owned_operation(operation.operation_id)
        return result

    monkeypatch.setattr(Filtering, "data_preprocess", cancel_after_filter)
    try:
        with patch.object(Resample, "data_preprocess") as resample:
            result = service.execute(command, operation_id=operation.operation_id)
        assert result.failed
        assert (
            service.get_owned_operation(operation.operation_id).phase
            is OwnedWorkPhase.CANCELLED
        )
        resample.assert_not_called()
        assert study.preprocessed_data_list is original
        assert original[0].get_preprocess_history() == ["loaded-0"]
        assert not notifications
    finally:
        service.close()


def test_preparation_uses_captured_rows_and_rejects_replaced_live_state():
    study, notifications = _study()
    service = study.preprocess_state_service
    captured = study.preprocessed_data_list
    replacement = _minimal_raw(Path("replacement.fif"))
    study.set_loaded_data_list([replacement], force_update=True)
    prepared = service.prepare(captured, PreprocessStep("Resampling", Resample, (50,)))

    assert prepared.source_identity == (id(captured[0]),)
    assert prepared.data[0].get_sfreq() == 50
    assert prepared.data[0].get_mne().n_times == 250
    assert np.any(prepared.data[0].get_mne().get_data())
    assert captured[0].get_sfreq() == 200
    assert captured[0].get_preprocess_history() == ["loaded-0"]
    assert replacement.get_sfreq() == 100
    np.testing.assert_array_equal(replacement.get_mne().get_data(), 0)
    assert replacement.get_preprocess_history() == []
    with pytest.raises(RuntimeError, match="state changed"):
        service.commit_prepared(prepared)
    assert study.preprocessed_data_list == [replacement]
    assert not notifications


def test_prepared_channel_selection_only_publishes_on_commit():
    study, _ = _study()
    service = study.dataset_state_service
    original = study.loaded_data_list
    backup = study.data_manager.backup_loaded_data_list
    with patch.object(
        study, "set_loaded_data_list", wraps=study.set_loaded_data_list
    ) as publish:
        registry = OwnedWorkRegistry()
        operation = registry.begin(OwnedWorkKind.PREPROCESS, cancellable=True)
        with (
            pytest.raises(OwnedOperationCancelledError),
            registry.bind(operation.operation_id),
        ):
            registry.claim_start(operation.operation_id)
            prepared = service.prepare_channel_selection(["C4"], source_data=original)
            assert registry.cancel(operation.operation_id)
            service.commit_prepared_channel_selection(prepared)
        assert (
            registry.snapshot(operation.operation_id).phase is OwnedWorkPhase.CANCELLED
        )
        publish.assert_not_called()
        assert study.loaded_data_list is original
        assert study.data_manager.backup_loaded_data_list is backup
        assert not study.is_locked()
        prepared = service.prepare_channel_selection(["C4"], source_data=original)
        assert service.commit_prepared_channel_selection(prepared)
        publish.assert_called_once_with(list(prepared.selected_data), force_update=True)
    assert study.is_locked()
    assert study.loaded_data_list[0].get_mne().ch_names == ["C4"]
    backup = study.data_manager.backup_loaded_data_list
    assert backup is not None
    assert backup[0].get_mne().ch_names == ["C3", "C4"]


@pytest.mark.parametrize(
    ("epoch", "expected_count", "invalid_events", "error"),
    [
        (
            PreprocessStep("Epoch", TimeEpoch, (None, None, -0.1, 0.5)),
            1,
            False,
            "No event markers",
        ),
        (
            PreprocessStep("Windows", WindowEpoch, (1.0, 0.0)),
            5,
            True,
            "single event label",
        ),
    ],
)
def test_epoch_step_after_resampling_still_validates_the_private_batch(
    epoch, expected_count, invalid_events, error
):
    study, notifications = _study()
    service = study.preprocess_state_service
    source = _minimal_raw(Path("events.fif"), sfreq=200)
    source.set_event(np.array([[200, 0, 1]]), {"left": 1})
    recipe = (
        PreprocessStep("Filter", Filtering, (4, 40)),
        PreprocessStep("Resample", Resample, (100,)),
        epoch,
    )
    with patch.object(base, "deepcopy", wraps=base.deepcopy) as clone:
        prepared = service.prepare([source], *recipe, lock_dataset=True)
    assert clone.call_count == 1
    assert prepared.data[0].get_epochs_length() == expected_count
    assert prepared.data[0].get_sfreq() == 100
    assert source.is_raw() and source.get_sfreq() == 200
    assert not source.get_preprocess_history()
    invalid = (
        study.preprocessed_data_list
        if invalid_events
        else [_minimal_raw(Path("empty.fif"))]
    )
    with pytest.raises(ValueError, match=error):
        service.prepare(invalid, *recipe, lock_dataset=True)
    assert not notifications
    assert not study.is_locked()


def test_epoch_detection_populates_only_detached_recordings():
    raw = _minimal_raw(Path("events.fif"))
    raw.get_mne().set_annotations(mne.Annotations([1, 3], [0, 0], ["left", "right"]))
    study = Study()
    study.set_loaded_data_list([raw], force_update=True)
    service = study.preprocess_state_service
    assert raw._detected_events_cache is None
    prepared = service.prepare(
        [raw],
        PreprocessStep("Epoch", TimeEpoch, (None, None, -0.1, 0.5)),
        lock_dataset=True,
    )
    assert prepared.data[0].get_epochs_length() == 2
    assert raw._detected_events_cache is None
    assert raw.is_raw()
    assert not study.is_locked()


@pytest.mark.parametrize("kind", [OwnedWorkKind.PREPROCESS, OwnedWorkKind.EPOCH])
def test_cancellation_before_commit_preserves_state_and_can_retry(kind):
    study, notifications = _study(3)
    original = study.preprocessed_data_list
    service = study.preprocess_state_service
    epoch = kind == OwnedWorkKind.EPOCH
    step = (
        PreprocessStep("Epoch", TimeEpoch, (None, None, -0.1, 0.5))
        if epoch
        else PreprocessStep("Filter", Filtering, (4, 40))
    )
    registry = OwnedWorkRegistry()
    operation = registry.begin(kind, cancellable=True)
    with (
        pytest.raises(OwnedOperationCancelledError),
        registry.bind(operation.operation_id),
    ):
        registry.claim_start(operation.operation_id)
        prepared = service.prepare(original, step, lock_dataset=epoch)
        assert prepared.source_identity == tuple(map(id, original))
        assert all(len(row.get_preprocess_history()) == 2 for row in prepared.data)
        with ThreadPoolExecutor(max_workers=1) as caller:
            assert caller.submit(registry.cancel, operation.operation_id).result(
                timeout=5
            )
        service.commit_prepared(prepared)
    assert registry.snapshot(operation.operation_id).phase is OwnedWorkPhase.CANCELLED
    assert study.preprocessed_data_list is original
    assert [row.get_preprocess_history() for row in original] == [
        [f"loaded-{i}"] for i in range(3)
    ]
    assert not study.is_locked()
    assert not notifications

    retry = registry.begin(kind, cancellable=True)
    with registry.bind(retry.operation_id):
        registry.claim_start(retry.operation_id)
        assert service.commit_prepared(
            service.prepare(original, step, lock_dataset=epoch)
        )
        registry.complete(retry.operation_id)

    assert registry.snapshot(retry.operation_id).phase is OwnedWorkPhase.COMPLETED
    assert study.preprocessed_data_list is not original
    for row, expected in zip(study.preprocessed_data_list, prepared.data, strict=True):
        assert row.get_preprocess_history() == expected.get_preprocess_history()
        assert row.is_raw() is not epoch
    assert study.is_locked() is epoch
    assert notifications == ["changed"]


def test_cancel_after_commit_admission_is_rejected_and_commit_completes(monkeypatch):
    study, notifications = _study()
    service = study.preprocess_state_service
    original = study.preprocessed_data_list
    commit_admitted = Event()
    release_commit = Event()
    original_commit = study.set_preprocessed_data_list

    def blocking_commit(rows, force_update=False):
        commit_admitted.set()
        assert release_commit.wait(timeout=5)
        original_commit(rows, force_update=force_update)

    monkeypatch.setattr(study, "set_preprocessed_data_list", blocking_commit)
    registry = OwnedWorkRegistry()
    operation = registry.begin(OwnedWorkKind.PREPROCESS, cancellable=True)

    def run():
        with registry.bind(operation.operation_id):
            registry.claim_start(operation.operation_id)
            prepared = service.prepare(
                original, PreprocessStep("Filter", Filtering, (4, 40))
            )
            assert service.commit_prepared(prepared)
            registry.complete(operation.operation_id)

    with ThreadPoolExecutor(max_workers=1) as executor:
        work = executor.submit(run)
        try:
            assert commit_admitted.wait(timeout=5)
            assert not registry.snapshot(operation.operation_id).cancellable
            assert not registry.cancel(operation.operation_id)
            assert study.preprocessed_data_list is original
            assert original[0].get_preprocess_history() == ["loaded-0"]
        finally:
            release_commit.set()
        work.result(timeout=5)
    assert registry.snapshot(operation.operation_id).phase is OwnedWorkPhase.COMPLETED
    assert study.preprocessed_data_list is not original
    assert study.preprocessed_data_list[0].get_preprocess_history() == [
        "loaded-0",
        "Filtering 4 ~ 40 Hz",
    ]
    assert notifications == ["changed"]


def test_application_preprocess_composition_uses_study_state_service():
    study = Study()
    service = ApplicationService(study)
    try:
        assert service.execute(
            PreprocessCommand("bandpass", low_freq=4, high_freq=40)
        ).failed
        assert service.preprocess is study.preprocess_state_service
    finally:
        service.close()
