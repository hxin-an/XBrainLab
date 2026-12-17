from datetime import UTC, datetime

import mne
import numpy as np
import pytest

from tests.eeg_annotations import annotation_rows
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.event_semantics import mark_gdf_rejected_trials
from XBrainLab.backend.load_data.event_loader import EventLoader


def _generate_mne_raw(fs=100, duration=1, *, first_samp=0):
    info = mne.create_info(ch_names=["O1", "O2"], sfreq=fs, ch_types="eeg")
    data = np.random.randn(2, fs * duration)
    return mne.io.RawArray(data, info, first_samp=first_samp)


def _sequence_recording(count: int):
    raw = Raw("test.fif", _generate_mne_raw())
    if count:
        raw.set_event(np.array([[10 * (i + 1), 0, 1] for i in range(count)]), {"A": 1})
    return raw


def test_event_loader_raw_no_events_raises_error():
    raw = _sequence_recording(0)
    assert not raw.has_event()
    loader = EventLoader(raw)
    loader.label_list = [1, 2, 3]
    with pytest.raises(
        ValueError, match="Raw data has no events for sequence alignment"
    ):
        loader.create_event({1: "A", 2: "B", 3: "C"})


@pytest.mark.parametrize("labels", [[1], [1, 2, 3]], ids=("too-few", "too-many"))
def test_event_loader_raw_mismatch_raises(labels):
    """Label rows must not be silently truncated against EEG events."""
    raw = _sequence_recording(2)
    loader = EventLoader(raw)
    loader.label_list = labels
    with pytest.raises(ValueError, match="Label count does not match"):
        loader.create_event({1: "A", 2: "B", 3: "C"})

    events, event_id = raw.get_event_list()
    np.testing.assert_array_equal(events, [[10, 0, 1], [20, 0, 1]])
    assert event_id == {"A": 1}


@pytest.mark.parametrize("as_array", [False, True], ids=("list", "numpy"))
def test_sequence_apply_preserves_selected_rows_and_source_until_commit(as_array):
    raw_mne = _generate_mne_raw(first_samp=500)
    raw = Raw("sequence.fif", raw_mne)
    original_events = np.array(
        [[510, 4, 7], [520, 5, 8], [530, 6, 7], [540, 7, 8], [550, 8, 7]]
    )
    original_ids = {"trial": 7, "other": 8}
    raw.set_event(original_events.copy(), original_ids.copy())
    labels = np.array([769, 770, 769]) if as_array else [769, 770, 769]
    loader = EventLoader(raw)
    loader.label_list = labels

    events, event_id = loader.create_event(
        {769: "Left", 770: "Right"}, selected_event_ids=[7]
    )

    assert events is not None
    np.testing.assert_array_equal(events, [[510, 4, 769], [530, 6, 770], [550, 8, 769]])
    assert event_id == {"Left": 769, "Right": 770}
    np.testing.assert_array_equal(raw.get_event_list()[0], original_events)
    assert raw.get_event_list()[1] == original_ids
    np.testing.assert_array_equal(labels, [769, 770, 769])

    loader.apply()

    np.testing.assert_array_equal(raw.get_event_list()[0], events)
    assert raw.get_event_list()[1] == event_id


@pytest.mark.parametrize(
    "labels", [[9], np.array([[10, 0, 9]])], ids=["sequence", "mne"]
)
def test_replaced_timestamp_draft_does_not_attach_on_sequence_apply(labels):
    raw = _sequence_recording(1)
    recording = raw.get_mne()
    assert isinstance(recording, mne.io.BaseRaw)
    recording.set_annotations(mne.Annotations([0.3], [0.1], ["acquisition"]))
    original = annotation_rows(recording.annotations)
    loader = EventLoader(raw)
    loader.label_list = [{"onset": 0.5, "duration": 0.1, "label": "discarded"}]
    loader.create_event({})

    loader.label_list = labels
    loader.create_event({9: "new"})
    loader.apply()

    assert annotation_rows(recording.annotations) == original
    events, ids = raw.get_event_list()
    np.testing.assert_array_equal(events, [[10, 0, 9]])
    assert ids == {"new": 9}


def test_failed_sequence_replacement_keeps_valid_timestamp_draft():
    raw = _sequence_recording(1)
    loader = EventLoader(raw)
    loader.label_list = [{"onset": 0.5, "duration": 0.1, "label": "cue"}]
    loader.create_event({})
    loader.label_list = [1, 2]
    with pytest.raises(ValueError, match="Label count does not match"):
        loader.create_event({})
    loader.apply()

    recording = raw.get_mne()
    assert isinstance(recording, mne.io.BaseRaw)
    assert annotation_rows(recording.annotations) == [(0.5, 0.1, "cue", ())]
    events, ids = raw.get_event_list()
    np.testing.assert_array_equal(events, [[50, 0, 1]])
    assert ids == {"cue": 1}


def test_event_loader_empty_labels_raises():
    loader = EventLoader(_sequence_recording(1))
    loader.label_list = []
    with pytest.raises(ValueError, match="Loaded labels are empty"):
        loader.create_event({1: "A"})


def test_event_loader_filtered_events_empty_raises():
    loader = EventLoader(_sequence_recording(2))
    loader.label_list = [1, 2]
    with pytest.raises(
        ValueError, match="No EEG events matched the selected event filter"
    ):
        loader.create_event({1: "A", 2: "B"}, selected_event_ids=[999])


@pytest.mark.parametrize(
    "labels, codes",
    [
        (["left", "right", "left"], [1, 2, 1]),
        (["769", "770"], [769, 770]),
        (["cue", "1", "cue", "1"], [1, 2, 1, 2]),
        (["0", "cue", "0"], [0, 1, 0]),
    ],
    ids=["categorical-sequential", "preserve-numeric-codes", "collision", "zero"],
)
def test_event_loader_string_labels(labels, codes):
    loader = EventLoader(_sequence_recording(len(labels)))
    loader.label_list = labels
    events, event_id = loader.create_event({labels[0]: "Left", labels[1]: "Right"})
    assert events is not None
    assert events[:, -1].tolist() == codes
    assert event_id == {"Left": codes[0], "Right": codes[1]}


def test_event_loader_timestamp_labels_use_class_map_names():
    """Timestamp labels should expose reviewed class names to Epoch setup."""
    raw_mne = _generate_mne_raw(duration=5)
    raw = Raw("test.fif", raw_mne)

    loader = EventLoader(raw)
    loader.label_list = [
        {"onset": 0.1, "duration": 0.5, "label": "left"},
        {"onset": 1.1, "duration": 0.5, "label": "right"},
    ]

    events, event_id = loader.create_event({"left": "Left hand", "right": "Right hand"})

    assert events is not None
    assert event_id is not None
    assert sorted(event_id) == ["Left hand", "Right hand"]


def test_timestamp_labels_accept_mne_microsecond_quantization():
    """Fractional-sample BIDS onsets survive MNE annotation quantization."""
    raw_mne = _generate_mne_raw(fs=256, duration=6)
    raw = Raw("p300.set", raw_mne)
    loader = EventLoader(raw)
    loader.label_list = [
        {"onset": 4.44921875, "duration": 0.0, "label": "standard"},
        {"onset": 5.2578125, "duration": 0.0, "label": "oddball"},
    ]

    events, event_id = loader.create_event(
        {"standard": "Standard", "oddball": "Oddball"}
    )
    loader.apply()

    assert events is not None
    assert events[:, 0].tolist() == [1139, 1346]
    assert event_id == {"Oddball": 1, "Standard": 2}
    assert raw_mne.annotations.description.tolist() == ["Standard", "Oddball"]
    np.testing.assert_allclose(
        raw_mne.annotations.onset,
        [4.44921875, 5.2578125],
        atol=1e-6,
        rtol=0.0,
    )


def test_timestamp_labels_preserve_existing_annotations_without_event_pollution():
    """External label events stay authoritative without erasing EEG context."""
    raw_mne = _generate_mne_raw(duration=5)
    raw_mne.set_annotations(
        mne.Annotations(
            onset=[0.05, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0],
            duration=[0.0, 0.1, 0.0, 0.0, 0.0, 0.2, 0.0],
            description=[
                "old_class",
                "BAD_rejected_trial",
                "boundary",
                "system/recording_start",
                "New Segment/",
                "artifact",
                "Stimulus/S 32766",
            ],
        )
    )
    raw = Raw("test.gdf", raw_mne)
    loader = EventLoader(raw)
    loader.label_list = [
        {"onset": 0.1, "duration": 0.2, "label": "left"},
        {"onset": 1.1, "duration": 0.2, "label": "right"},
    ]

    events, event_id = loader.create_event({"left": "Left hand", "right": "Right hand"})
    loader.apply()

    assert events is not None
    assert len(events) == 2
    assert event_id == {"Left hand": 1, "Right hand": 2}
    assert list(raw_mne.annotations.description) == [
        "old_class",
        "Left hand",
        "BAD_rejected_trial",
        "boundary",
        "Right hand",
        "system/recording_start",
        "New Segment/",
        "artifact",
        "Stimulus/S 32766",
    ]
    np.testing.assert_allclose(
        raw_mne.annotations.onset,
        [0.05, 0.1, 0.5, 1.0, 1.1, 1.5, 2.0, 2.5, 3.0],
    )
    np.testing.assert_allclose(
        raw_mne.annotations.duration,
        [0.0, 0.2, 0.1, 0.0, 0.2, 0.0, 0.0, 0.2, 0.0],
    )


def _apply_duplicate_class_rows(raw: Raw, label: str, class_name: str):
    loader = EventLoader(raw)
    loader.label_list = [
        {"onset": 1.0, "duration": 0.0, "label": label},
        {"onset": 1.0, "duration": 0.0, "label": label},
    ]
    events, event_id = loader.create_event({label: class_name})
    loader.apply()
    return events, event_id


def test_timestamp_annotation_merge_deduplicates_and_orders_exact_rows():
    """Exact duplicates collapse and equal-onset rows have canonical order."""
    raw_mne = _generate_mne_raw(duration=5)
    raw_mne.set_annotations(
        mne.Annotations(
            onset=[1.0, 1.0, 1.0],
            duration=[0.0, 0.0, 0.2],
            description=["boundary", "boundary", "artifact"],
        )
    )
    raw = Raw("test.fif", raw_mne)
    events, event_id = _apply_duplicate_class_rows(raw, "right", "Right hand")

    assert events is not None
    assert len(events) == 1
    assert event_id == {"Right hand": 1}
    assert list(raw_mne.annotations.description) == [
        "Right hand",
        "boundary",
        "artifact",
    ]
    np.testing.assert_allclose(raw_mne.annotations.onset, [1.0, 1.0, 1.0])
    np.testing.assert_allclose(raw_mne.annotations.duration, [0.0, 0.0, 0.2])


def test_timestamp_apply_keeps_annotation_changes_made_after_create_event():
    """GDF safety normalization between create/apply must not be overwritten."""
    raw_mne = _generate_mne_raw(duration=5)
    raw_mne.set_annotations(
        mne.Annotations(
            onset=[0.5],
            duration=[0.0],
            description=["Stimulus/S 1023"],
        )
    )
    raw = Raw("test.gdf", raw_mne)
    loader = EventLoader(raw)
    loader.label_list = [
        {"onset": 1.0, "duration": 0.25, "label": "left"},
    ]

    events, event_id = loader.create_event({"left": "Left hand"})
    assert mark_gdf_rejected_trials(raw) is True
    loader.apply()

    assert events is not None
    assert event_id == {"Left hand": 1}
    assert list(raw_mne.annotations.description) == [
        "BAD_rejected_trial",
        "Left hand",
    ]
    assert "Stimulus/S 1023" not in raw_mne.annotations.description


def test_timestamp_semantic_rows_create_safety_annotations_and_class_only_events():
    """Artifact/boundary rows reject epochs without entering the class map."""
    raw_mne = _generate_mne_raw(duration=5)
    raw_mne.set_meas_date(datetime(2024, 1, 2, tzinfo=UTC))
    acquisition = mne.Annotations(
        onset=[0.2, 3.0],
        duration=[0.1, 0.0],
        description=["BAD_existing", "system/start"],
        orig_time=raw_mne.info["meas_date"],
        ch_names=[("O1",), ()],
    )
    raw_mne.set_annotations(acquisition)
    acquisition_rows = annotation_rows(raw_mne.annotations)
    acquisition_orig_time = raw_mne.annotations.orig_time
    raw = Raw("semantic.fif", raw_mne)
    loader = EventLoader(raw)
    loader.label_list = [
        {
            "onset": 1.0,
            "duration": 0.0,
            "label": "left",
            "role": "stimulus",
            "use_as_class": True,
        },
        {
            "onset": 1.1,
            "duration": 0.2,
            "label": "ocular",
            "role": "artifact",
            "use_as_class": False,
        },
        {
            "onset": 2.0,
            "duration": 0.1,
            "label": "run_break",
            "role": "boundary",
            "use_as_class": False,
        },
        {
            "onset": 2.5,
            "duration": 0.0,
            "label": "button",
            "role": "response",
            "use_as_class": False,
        },
    ]

    events, event_id = loader.create_event({"left": "Left hand"})
    loader.apply()

    assert events is not None
    assert events[:, 0].tolist() == [100]
    assert event_id == {"Left hand": 1}
    descriptions = list(raw_mne.annotations.description)
    assert "BAD_artifact/ocular" in descriptions
    assert "BAD_boundary/run_break" in descriptions
    assert "response/button" in descriptions
    assert raw_mne.annotations.orig_time == acquisition_orig_time
    merged_rows = annotation_rows(raw_mne.annotations)
    assert all(row in merged_rows for row in acquisition_rows)

    epochs = mne.Epochs(
        raw_mne,
        events,
        event_id=event_id,
        tmin=0.0,
        tmax=0.4,
        baseline=None,
        preload=True,
        verbose=False,
    )

    assert len(epochs) == 0
    assert list(epochs.drop_log) == [("BAD_artifact/ocular",)]


@pytest.mark.parametrize("class_name", ["Bad trial", "BAD_left", "Edge boundary"])
def test_timestamp_class_names_excluded_by_mne_are_rejected_without_mutation(
    class_name,
):
    raw_mne = _generate_mne_raw(duration=3)
    raw_mne.set_annotations(mne.Annotations([0.25], [0.1], ["acquisition"]))
    before = annotation_rows(raw_mne.annotations)
    raw = Raw("excluded-class.fif", raw_mne)
    raw.set_event(np.array([[50, 0, 7]]), {"original": 7})
    loader = EventLoader(raw)
    loader.label_list = [
        {
            "onset": 1.0,
            "duration": 0.1,
            "label": "left",
            "role": "stimulus",
            "use_as_class": True,
        }
    ]

    with pytest.raises(ValueError, match="MNE excludes class description"):
        loader.create_event({"left": class_name})

    assert annotation_rows(raw_mne.annotations) == before
    events, event_id = raw.get_event_list()
    np.testing.assert_array_equal(events, np.array([[50, 0, 7]]))
    assert event_id == {"original": 7}


@pytest.mark.parametrize(
    "row",
    [
        {"onset": -0.01, "duration": 0.0, "label": "left"},
        {"onset": 3.0, "duration": 0.0, "label": "left"},
        {"onset": 2.9, "duration": 0.2, "label": "left"},
    ],
)
def test_timestamp_out_of_range_rows_are_rejected_without_partial_clipping(row):
    raw_mne = _generate_mne_raw(duration=3)
    raw_mne.set_annotations(mne.Annotations([0.25], [0.1], ["acquisition"]))
    before = annotation_rows(raw_mne.annotations)
    raw = Raw("bounds.fif", raw_mne)
    loader = EventLoader(raw)
    loader.label_list = [
        {"onset": 1.0, "duration": 0.0, "label": "left"},
        row,
    ]

    with pytest.raises(ValueError, match="outside the stored EEG range"):
        loader.create_event({"left": "Left hand"})

    assert annotation_rows(raw_mne.annotations) == before
    assert raw.raw_events is None
    assert raw.raw_event_id is None


def test_timestamp_exact_duplicates_dedupe_but_conflicting_class_placement_blocks():
    raw_mne = _generate_mne_raw(duration=3, first_samp=500)
    raw = Raw("dedupe.fif", raw_mne)
    events, event_id = _apply_duplicate_class_rows(raw, "left", "Left hand")

    assert events is not None
    assert events[:, 0].tolist() == [600]
    assert event_id == {"Left hand": 1}
    assert list(raw_mne.annotations.description) == ["Left hand"]

    conflicting = EventLoader(raw)
    conflicting.label_list = [
        {"onset": 2.0, "duration": 0.0, "label": "left"},
        {"onset": 2.0, "duration": 0.0, "label": "right"},
    ]
    with pytest.raises(ValueError, match="Ambiguous class placement"):
        conflicting.create_event({"left": "Left hand", "right": "Right hand"})


def test_event_loader_epochs_fallback_ok():
    """Test that Epochs data still allows artificial timestamps (indices)."""
    raw_mne = _generate_mne_raw()
    original = np.array([[10, 0, 1], [20, 0, 1]])
    event_id = {"A": 1}
    epochs_mne = mne.Epochs(
        raw_mne, original, event_id, tmin=0, tmax=0.1, baseline=None
    )

    raw_epochs = Raw("test.fif", epochs_mne)

    loader = EventLoader(raw_epochs)
    loader.label_list = [1, 2]
    mapping = {1: "A", 2: "B"}

    events, _ = loader.create_event(mapping)

    assert events is not None
    assert len(events) == 2
    # Since we provided matching count (2 labels, 2 events), it syncs with
    # existing events [10, 20]
    assert events[0, 0] == 10
    assert events[1, 0] == 20
