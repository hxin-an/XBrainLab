from datetime import UTC, datetime

import mne
import numpy as np
import pytest

from tests.eeg_annotations import annotation_rows
from tests.unit.backend.load_data.interpretation_fixtures import timestamp_row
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


@pytest.mark.parametrize(
    ("count", "labels", "selected", "message"),
    [
        (0, [1, 2, 3], None, "Raw data has no events for sequence alignment"),
        (2, [1], None, "Label count does not match"),
        (2, [1, 2, 3], None, "Label count does not match"),
        (1, [], None, "Loaded labels are empty"),
        (2, [1, 2], [999], "No EEG events matched the selected event filter"),
    ],
    ids=["no-events", "too-few", "too-many", "empty", "filtered-out"],
)
def test_sequence_rejection_preserves_input_events(count, labels, selected, message):
    raw = _sequence_recording(count)
    loader = EventLoader(raw)
    loader.label_list = labels
    if not count:
        assert not raw.has_event()
    with pytest.raises(ValueError, match=message):
        loader.create_event({1: "A", 2: "B", 3: "C"}, selected_event_ids=selected)
    if count:
        events, ids = raw.get_event_list()
        np.testing.assert_array_equal(events, [[10, 0, 1], [20, 0, 1]][:count])
        assert ids == {"A": 1}
    else:
        assert not raw.has_event()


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


@pytest.mark.parametrize("existing", [False, True], ids=["empty-fif", "annotated-gdf"])
def test_timestamp_labels_use_reviewed_class_names_and_preserve_existing_rows(existing):
    before = (
        [
            (0.05, 0.0, "old_class"),
            (0.5, 0.1, "BAD_rejected_trial"),
            (1.0, 0.0, "boundary"),
            (1.5, 0.0, "system/recording_start"),
            (2.0, 0.0, "New Segment/"),
            (2.5, 0.2, "artifact"),
            (3.0, 0.0, "Stimulus/S 32766"),
        ]
        if existing
        else []
    )
    recording = _generate_mne_raw(duration=5)
    if before:
        recording.set_annotations(mne.Annotations(*zip(*before, strict=True)))
    loader = EventLoader(Raw("test.gdf" if existing else "test.fif", recording))
    duration = 0.2 if existing else 0.5
    loader.label_list = [
        {"onset": 0.1, "duration": duration, "label": "left"},
        {"onset": 1.1, "duration": duration, "label": "right"},
    ]
    events, event_id = loader.create_event({"left": "Left hand", "right": "Right hand"})
    assert events is not None
    assert events.tolist() == [[10, 0, 1], [110, 0, 2]]
    assert event_id == {"Left hand": 1, "Right hand": 2}
    loader.apply()
    expected = sorted(
        [*before, (0.1, duration, "Left hand"), (1.1, duration, "Right hand")]
    )
    assert annotation_rows(recording.annotations) == [
        (onset, duration, name, ()) for onset, duration, name in expected
    ]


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


@pytest.mark.parametrize("existing", [False, True], ids=["offset", "equal-onset"])
def test_duplicate_timestamp_rows_collapse_before_conflicting_edits(existing):
    if existing:
        recording = _generate_mne_raw(duration=5)
        recording.set_annotations(
            mne.Annotations(
                [1.0] * 3, [0.0, 0.0, 0.2], ["boundary", "boundary", "artifact"]
            )
        )
        label, name = "right", "Right hand"
        expected = [
            (1.0, 0.0, name, ()),
            (1.0, 0.0, "boundary", ()),
            (1.0, 0.2, "artifact", ()),
        ]
    else:
        recording = _generate_mne_raw(duration=3, first_samp=500)
        label, name = "left", "Left hand"
        expected = [(6.0, 0.0, name, ())]
    raw = Raw("test.fif", recording)
    loader = EventLoader(raw)
    loader.label_list = [
        {"onset": 1.0, "duration": 0.0, "label": label} for _ in range(2)
    ]
    events, event_id = loader.create_event({label: name})
    loader.apply()
    assert events is not None
    assert events.tolist() == [[100 if existing else 600, 0, 1]]
    assert event_id == {name: 1}
    assert annotation_rows(recording.annotations) == expected

    conflicting = EventLoader(raw)
    conflicting.label_list = [
        {"onset": 2.0, "duration": 0.0, "label": "left"},
        {"onset": 2.0, "duration": 0.0, "label": "right"},
    ]
    with pytest.raises(ValueError, match="Ambiguous class placement"):
        conflicting.create_event({"left": "Left hand", "right": "Right hand"})
    assert annotation_rows(recording.annotations) == expected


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
        timestamp_row(1.0, 0.0, "left", "stimulus", use_as_class=True),
        timestamp_row(1.1, 0.2, "ocular", "artifact"),
        timestamp_row(2.0, 0.1, "run_break", "boundary"),
        timestamp_row(2.5, 0.0, "button", "response"),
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
        timestamp_row(1.0, 0.1, "left", "stimulus", use_as_class=True),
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
