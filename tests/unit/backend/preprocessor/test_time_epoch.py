import mne
import numpy as np
import pytest

from tests.unit.backend.preprocessor.cancellation import cancel_during_second_recording
from XBrainLab.backend.application.owned_work import (
    OwnedWorkKind,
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
    epochs = result.get_mne()
    assert isinstance(epochs, mne.BaseEpochs)
    np.testing.assert_array_equal(epochs.events, [[1000, 0, 1]])
    assert epochs.event_id == {"Event1": 1}
    assert raw.is_raw()
    np.testing.assert_array_equal(raw.get_event_list()[0], events)


def test_resource_and_boundary_counts_match_inclusive_mne_samples(recording):
    # Rounding the duration instead of both endpoints would give 26 samples.
    raw = recording(((13, 0, 2), (100, 0, 1), (986, 0, 2)), sfreq=126, samples=1000)
    selection = {"Event2": 99}  # The recording owns the numeric code.
    start, end = -0.1, 0.1
    estimate = ResourceChecker.estimate_epoch_ram(
        [raw], selected_event_names=selection, tmin=start, tmax=end
    )
    summary = summarize_epoch_boundaries([raw], selection, tmin=start, tmax=end)
    epochs = TimeEpoch([raw]).data_preprocess(None, selection, start, end)[0].get_mne()
    assert isinstance(epochs, mne.BaseEpochs)
    data = epochs.get_data()

    assert summary.selected_event_count == estimate["selected_event_count"] == 2
    assert summary.excluded_event_count == 0
    assert data.shape == (2, 1, 27)
    assert estimate["epoch_payload_bytes"] == data.nbytes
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
    epochs = result.get_mne()
    assert isinstance(epochs, mne.BaseEpochs)
    np.testing.assert_array_equal(epochs.events, [[1000, 0, 1]])
    assert raw.is_raw()
    np.testing.assert_array_equal(raw.get_event_list()[0][:, 0], [1000, 9500])


def test_epoch_rejects_when_mne_drops_every_selected_event(recording):
    raw = recording()
    source = raw.get_mne()
    assert isinstance(source, mne.io.BaseRaw)
    original = source.get_data()
    source.set_annotations(mne.Annotations([0.0], [10.0], ["BAD_motion"]))
    with pytest.raises(ValueError, match="No usable epochs remain"):
        TimeEpoch([raw]).data_preprocess(None, ["Event1"], -0.1, 0.5)
    assert raw.is_raw()
    assert raw.get_mne() is source
    np.testing.assert_array_equal(source.get_data(), original)
    assert raw.get_preprocess_history() == []


def test_time_epoch_requires_one_sampling_frequency(recording):
    with pytest.raises(
        ValueError,
        match=r"different sampling frequencies .*Resample them to one shared rate",
    ):
        TimeEpoch([recording(), recording(sfreq=256)])


def test_multi_recording_epoch_reports_progress_and_cancels_between_records(recording):
    cancel_during_second_recording(
        OwnedWorkKind.EPOCH,
        "Creating EEG epochs",
        recording(),
        lambda rows: TimeEpoch(rows).data_preprocess(None, ["Event1"], -0.1, 0.5),
    )
