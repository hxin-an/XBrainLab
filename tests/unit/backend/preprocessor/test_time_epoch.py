from threading import Event, Thread

import mne
import numpy as np
import pytest

from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    OwnedWorkKind,
    OwnedWorkPhase,
    OwnedWorkRegistry,
)
from XBrainLab.backend.application.resource_guard import ResourceChecker
from XBrainLab.backend.preprocessor.time_epoch import (
    TimeEpoch,
    summarize_epoch_boundaries,
)


@pytest.mark.parametrize(
    "events",
    [((1000, 0, 1), (5000, 0, 2)), ((1000, 0, 1), (1000, 0, 1))],
    ids=["select-class", "drop-duplicate"],
)
def test_epoch_selection_returns_one_trial_and_preserves_source(recording, events):
    raw = recording(events)
    result = TimeEpoch([raw]).data_preprocess(None, ["Event1"], -0.1, 0.5)[0]
    np.testing.assert_array_equal(result.get_mne().events, [[1000, 0, 1]])
    assert result.get_mne().event_id == {"Event1": 1}
    assert raw.is_raw()
    np.testing.assert_array_equal(raw.get_event_list()[0], events)


def test_resource_and_boundary_counts_match_inclusive_mne_samples(recording):
    # Rounding the duration instead of both endpoints would give 26 samples.
    raw = recording(((13, 0, 2), (100, 0, 1), (986, 0, 2)), sfreq=126, samples=1000)
    selection = {"Event2": 99}  # The recording owns the numeric code.
    window = {"tmin": -0.1, "tmax": 0.1}
    estimate = ResourceChecker.estimate_epoch_ram(
        [raw], selected_event_names=selection, **window
    )
    summary = summarize_epoch_boundaries([raw], selection, **window)
    epochs = TimeEpoch([raw]).data_preprocess(None, selection, **window)[0].get_mne()

    assert summary.selected_event_count == estimate["selected_event_count"] == 2
    assert summary.excluded_event_count == 0
    assert epochs.get_data().shape == (2, 1, 27)
    assert estimate["epoch_payload_bytes"] == epochs.get_data().nbytes
    np.testing.assert_array_equal(epochs.events[:, 0], [13, 986])


def test_epoch_rejects_unknown_class(recording):
    with pytest.raises(ValueError, match="No event markers found"):
        TimeEpoch([recording()]).data_preprocess(None, ["Event3"], -0.1, 0.5)


def test_epoch_excludes_boundary_trials_only_after_review(recording):
    raw = recording(((1000, 0, 1), (9500, 0, 1)))
    args = (None, ["Event1"], 0.0, 1.0)
    with pytest.raises(
        ValueError, match="exceeds recording bounds for 1 selected event"
    ):
        TimeEpoch([raw]).data_preprocess(*args)
    summary = summarize_epoch_boundaries([raw], ["Event1"], tmin=0.0, tmax=1.0)
    assert (
        summary.selected_event_count,
        summary.excluded_event_count,
        summary.remaining_event_count,
    ) == (2, 1, 1)
    result = TimeEpoch([raw]).data_preprocess(*args, allow_boundary_drop=True)[0]
    np.testing.assert_array_equal(result.get_mne().events, [[1000, 0, 1]])
    assert raw.is_raw()
    np.testing.assert_array_equal(raw.get_event_list()[0][:, 0], [1000, 9500])


def test_epoch_rejects_when_mne_drops_every_selected_event(recording):
    raw = recording()
    raw.get_mne().set_annotations(mne.Annotations([0.0], [10.0], ["BAD_motion"]))
    with pytest.raises(ValueError, match="No usable epochs remain"):
        TimeEpoch([raw]).data_preprocess(None, ["Event1"], -0.1, 0.5)
    assert raw.is_raw()
    assert raw.get_preprocess_history() == []


def test_time_epoch_requires_one_sampling_frequency(recording):
    with pytest.raises(
        ValueError,
        match=r"different sampling frequencies .*Resample them to one shared rate",
    ):
        TimeEpoch([recording(), recording(sfreq=256)])


def test_multi_recording_epoch_reports_progress_and_cancels_between_records(recording):
    rows = [recording() for _ in range(3)]

    entered_second_recording = Event()
    release_second_recording = Event()
    processed_recordings: list[int] = []

    class CancellableTimeEpoch(TimeEpoch):
        def _data_preprocess(self, *_args, **_kwargs):
            processed_recordings.append(len(processed_recordings))
            if len(processed_recordings) == 2:
                entered_second_recording.set()
                assert release_second_recording.wait(timeout=2.0)

    registry = OwnedWorkRegistry()
    operation = registry.begin(OwnedWorkKind.EPOCH, cancellable=True)
    cancellation_errors: list[OwnedOperationCancelledError] = []
    thread_errors: list[BaseException] = []

    def run_epoch() -> None:
        try:
            with registry.bind(operation.operation_id):
                registry.claim_start(operation.operation_id)
                CancellableTimeEpoch(rows).data_preprocess(
                    None,
                    ["Event1"],
                    -0.1,
                    0.5,
                )
        except OwnedOperationCancelledError as exc:
            cancellation_errors.append(exc)
        except BaseException as exc:
            thread_errors.append(exc)

    worker = Thread(target=run_epoch, daemon=True)
    worker.start()
    assert entered_second_recording.wait(timeout=2.0)

    active = registry.snapshot(operation.operation_id)
    assert active.stage == "Creating EEG epochs"
    assert active.completed == 1
    assert active.total == 3
    assert active.indeterminate is False

    assert registry.cancel(operation.operation_id) is True
    release_second_recording.set()
    worker.join(timeout=2.0)

    assert not worker.is_alive()
    assert thread_errors == []
    assert len(cancellation_errors) == 1
    assert registry.snapshot(operation.operation_id).phase is OwnedWorkPhase.CANCELLED
    assert processed_recordings == [0, 1]
