from threading import Event, Thread
from unittest.mock import MagicMock

import mne
import numpy as np
import pytest

from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    OwnedWorkKind,
    OwnedWorkPhase,
    OwnedWorkRegistry,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.preprocessor.time_epoch import (
    TimeEpoch,
    summarize_epoch_boundaries,
)


class TestTimeEpoch:
    @pytest.fixture
    def mock_raw(self):
        # Create a dummy Raw object
        sfreq = 1000.0
        n_channels = 1
        n_samples = 10000
        data = np.random.randn(n_channels, n_samples)
        info = mne.create_info(ch_names=["EEG1"], sfreq=sfreq, ch_types="eeg")
        mne_raw = mne.io.RawArray(data, info)

        # Add some events
        # Event 1 at 1000, Event 2 at 5000
        events = np.array([[1000, 0, 1], [5000, 0, 2]])
        event_id = {"Event1": 1, "Event2": 2}

        # Mock the Raw wrapper
        raw = MagicMock(spec=Raw)
        raw.get_mne.return_value = mne_raw
        raw.get_sfreq.return_value = sfreq
        raw.is_raw.return_value = True
        raw.get_event_list.return_value = (events, event_id)

        # Model the Raw transition that clears source events after selection.
        def set_mne_side_effect(new_mne):
            raw.get_mne.return_value = new_mne
            raw.is_raw.return_value = False  # Becomes epoched

        raw.set_mne_and_wipe_events.side_effect = set_mne_side_effect

        return raw, events, event_id

    def test_time_epoch_success(self, mock_raw):
        raw, _events, _event_id = mock_raw
        time_epoch = TimeEpoch([raw])

        # Select Event1
        time_epoch._data_preprocess(
            raw, selected_event_names=["Event1"], tmin=-0.1, tmax=0.5, baseline=None
        )

        args, _ = raw.set_mne_and_wipe_events.call_args
        new_mne = args[0]
        assert isinstance(new_mne, mne.Epochs)
        assert len(new_mne) == 1  # Only 1 event selected
        assert new_mne.events[0, 2] == 1  # Event ID 1

    def test_time_epoch_no_matching_events(self, mock_raw):
        raw, _events, _event_id = mock_raw
        time_epoch = TimeEpoch([raw])

        # Select non-existent event
        with pytest.raises(ValueError, match=r"No event markers found"):
            time_epoch._data_preprocess(
                raw, selected_event_names=["Event3"], tmin=-0.1, tmax=0.5, baseline=None
            )

    def test_time_epoch_duplicate_events(self, mock_raw):
        raw, _, event_id = mock_raw

        # Create duplicate events at same sample
        events = np.array([[1000, 0, 1], [1000, 0, 1]])
        raw.get_event_list.return_value = (events, event_id)

        time_epoch = TimeEpoch([raw])

        time_epoch._data_preprocess(
            raw, selected_event_names=["Event1"], tmin=-0.1, tmax=0.5, baseline=None
        )

        args, _ = raw.set_mne_and_wipe_events.call_args
        new_mne = args[0]
        assert len(new_mne) == 1  # Duplicate dropped

    def test_time_epoch_blocks_window_that_would_drop_boundary_event(self, mock_raw):
        raw, _, event_id = mock_raw
        raw.get_event_list.return_value = (
            np.array([[9500, 0, event_id["Event1"]]]),
            event_id,
        )
        time_epoch = TimeEpoch([raw])

        with pytest.raises(
            ValueError,
            match=r"Epoch window .* exceeds recording bounds for 1 selected event",
        ):
            time_epoch._data_preprocess(
                raw,
                selected_event_names=["Event1"],
                tmin=0.0,
                tmax=1.0,
                baseline=None,
            )

        raw.set_mne_and_wipe_events.assert_not_called()

    def test_time_epoch_can_exclude_reviewed_boundary_event(self, mock_raw):
        raw, _, event_id = mock_raw
        raw.get_event_list.return_value = (
            np.array(
                [
                    [1000, 0, event_id["Event1"]],
                    [9500, 0, event_id["Event1"]],
                ]
            ),
            event_id,
        )
        time_epoch = TimeEpoch([raw])

        summary = summarize_epoch_boundaries(
            [raw],
            ["Event1"],
            tmin=0.0,
            tmax=1.0,
        )
        time_epoch._data_preprocess(
            raw,
            selected_event_names=["Event1"],
            tmin=0.0,
            tmax=1.0,
            baseline=None,
            allow_boundary_drop=True,
        )

        assert summary.selected_event_count == 2
        assert summary.excluded_event_count == 1
        assert summary.remaining_event_count == 1
        args, _ = raw.set_mne_and_wipe_events.call_args
        assert len(args[0]) == 1

    def test_time_epoch_rejects_when_mne_drops_every_selected_event(self, mock_raw):
        raw, _, event_id = mock_raw
        mne_raw = raw.get_mne()
        mne_raw.set_annotations(
            mne.Annotations(
                onset=[0.0],
                duration=[float(mne_raw.times[-1])],
                description=["BAD_motion"],
            )
        )
        raw.get_event_list.return_value = (
            np.array([[1000, 0, event_id["Event1"]]]),
            event_id,
        )
        time_epoch = TimeEpoch([raw])

        with pytest.raises(ValueError, match=r"No usable epochs remain"):
            time_epoch._data_preprocess(
                raw,
                selected_event_names=["Event1"],
                tmin=-0.1,
                tmax=0.5,
                baseline=None,
            )

        raw.set_mne_and_wipe_events.assert_not_called()

    def test_time_epoch_already_epoched(self, mock_raw):
        raw, _, _ = mock_raw
        raw.is_raw.return_value = False

        with pytest.raises(
            ValueError, match=r"Only raw data can be epoched, got epochs"
        ):
            TimeEpoch([raw])

    def test_time_epoch_requires_one_sampling_frequency(self, mock_raw):
        raw, events, event_id = mock_raw
        other = MagicMock(spec=Raw)
        other.get_sfreq.return_value = 256.0
        other.is_raw.return_value = True
        other.get_event_list.return_value = (events, event_id)

        with pytest.raises(
            ValueError,
            match=r"different sampling frequencies .*Resample them to one shared rate",
        ):
            TimeEpoch([raw, other])

    def test_multi_recording_epoch_reports_progress_and_cancels_between_records(
        self,
        mock_raw,
    ):
        raw, events, event_id = mock_raw
        rows = [raw]
        for index in range(1, 3):
            other = MagicMock(spec=Raw)
            other.get_mne.return_value = raw.get_mne().copy()
            other.get_sfreq.return_value = raw.get_sfreq()
            other.is_raw.return_value = True
            other.get_event_list.return_value = (events.copy(), dict(event_id))
            other.get_filename.return_value = f"recording-{index}.fif"
            rows.append(other)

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
        assert (
            registry.snapshot(operation.operation_id).phase is OwnedWorkPhase.CANCELLED
        )
        assert processed_recordings == [0, 1]
