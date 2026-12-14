"""Independent summary examples for publication, layout and walkthrough tests."""

EXPECTED_SUMMARY_LABELS = (
    "Type",
    "EEG files",
    "Subjects",
    "Sessions",
    "Epochs",
    "Events",
    "Channels",
    "Sample rate",
    "Epoch start",
    "Epoch length",
    "High pass",
    "Low pass",
    "Classes",
)


def detached_summary_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "subject": "S01",
        "session": "session-01",
        "epochs_length": 120,
        "is_raw": False,
        "event": {"labels": ["left", "right"], "count": 120},
        "n_channels": 64,
        "sampling_frequency": 250.0,
        "epoch_duration_samples": 250,
        "tmin": -0.2,
        "highpass": 0.5,
        "lowpass": 40.0,
    }
    row.update(overrides)
    return row


def raw_summary_row():
    return {
        "filepath": "/data/sub-01.edf",
        "filename": "sub-01.edf",
        "subject": "01",
        "session": "baseline",
        "n_channels": 22,
        "sampling_frequency": 250.0,
        "epochs_length": 0,
        "is_raw": True,
        "event": {"count": 48, "labels": ["left", "right"]},
        "highpass": 1.0,
        "lowpass": 40.0,
    }
