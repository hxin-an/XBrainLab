"""Reviewed stimulus/class choices used by EEG workflow tests."""

import json
from pathlib import Path


def class_value_decisions(
    class_names: dict[str, str],
) -> dict[str, dict[str, object]]:
    return {
        raw_value: {
            "role": "stimulus",
            "keep_event": True,
            "use_as_class": True,
            "class_name": class_name,
        }
        for raw_value, class_name in class_names.items()
    }


def embedded_run_choices(filename: str, classes: dict[str, str]) -> dict:
    """Carry the same reviewed classes at all three levels of a single run."""
    return {
        "label_carrier": "embedded_events",
        "class_map": classes,
        "internal_event_selection": {
            "label_event_codes": list(classes),
            "class_map": classes,
        },
        "run_event_mappings": {filename: classes},
    }


def mixed_bids_recording(tmp_path: Path, *, channels: str) -> tuple[Path, Path, Path]:
    """Write a real FIF and mixed BIDS events with the requested channel schema."""
    import mne
    import numpy as np

    root = tmp_path / "bids"
    eeg_dir = root / "sub-01" / "eeg"
    eeg_dir.mkdir(parents=True)
    (root / "dataset_description.json").write_text(
        json.dumps({"Name": "mixed", "BIDSVersion": "1.9.0"}),
        encoding="utf-8",
    )
    eeg = eeg_dir / "sub-01_task-mi_eeg.fif"
    raw = mne.io.RawArray(
        np.zeros((2, 1000)),
        mne.create_info(["C3", "C4"], sfreq=100.0, ch_types="eeg"),
        verbose=False,
    )
    raw.save(eeg, overwrite=True, verbose=False)
    events = eeg_dir / "sub-01_task-mi_events.tsv"
    events.write_text(
        "onset\tduration\ttrial_type\tvalue\n"
        "0.5\t0\tleft\t1\n"
        "1.5\t0\tright\t2\n"
        "2.5\t0\tbutton_press\t3\n"
        "3.5\t0.2\tbad_segment\t4\n"
        "4.5\t0\tboundary\t5\n",
        encoding="utf-8",
    )
    (eeg_dir / "sub-01_task-mi_events.json").write_text(
        json.dumps(
            {
                "trial_type": {
                    "Levels": {
                        "left": "Left hand",
                        "right": "Right hand",
                        "button_press": "Button press",
                        "bad_segment": "Bad segment",
                        "boundary": "Boundary",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (eeg_dir / "sub-01_task-mi_channels.tsv").write_text(
        channels,
        encoding="utf-8",
    )
    return root, eeg.resolve(), events.resolve()


def event_value_choice(
    role: str,
    use_as_class: bool,
    class_name: str = "",
    *,
    keep_event: bool = True,
) -> dict[str, object]:
    choice: dict[str, object] = {
        "role": role,
        "keep_event": keep_event,
        "use_as_class": use_as_class,
    }
    if class_name:
        choice["class_name"] = class_name
    return choice
