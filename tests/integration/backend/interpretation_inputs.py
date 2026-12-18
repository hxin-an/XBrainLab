"""Shared fixtures for application service workflow."""

from __future__ import annotations

from pathlib import Path

import mne
import numpy as np

from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    PreprocessCommand,
    PreprocessOperation,
    PreviewInterpretationCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)


def _normalize() -> PreprocessCommand:
    return PreprocessCommand(operation=PreprocessOperation.NORMALIZE, method="z-score")


def _apply_synthetic_internal_event_interpretation(
    service: ApplicationService,
    fif_path: Path,
):
    """Review embedded event timing before a synthetic FIF success workflow."""
    scan_result = service.execute(ScanSourceCommand(source_path=str(fif_path)))
    preview_result = service.execute(
        PreviewInterpretationCommand(
            choices={
                "selected_eeg_files": [str(fif_path)],
                "internal_event_selection": {
                    "label_event_codes": ["left", "right"],
                    "class_map": {"left": "left", "right": "right"},
                },
                "label_carrier": "embedded_events",
                "event_roles": {"internal_events": "class cue"},
                "class_map": {"1": "left", "2": "right"},
            },
        )
    )
    validation_result = service.execute(ValidateInterpretationCommand())
    apply_result = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert scan_result.ok is True
    assert preview_result.ok is True
    assert validation_result.ok is True
    assert apply_result.ok is True
    assert apply_result.state.interpretation.epoch_handoff["supervised_ready"] is True
    return apply_result


def _write_bids_eeg_motor_imagery_fixture(tmp_path):
    bids_root = tmp_path / "bids_mi"
    eeg_dir = bids_root / "sub-01" / "ses-01" / "eeg"
    eeg_dir.mkdir(parents=True)
    (bids_root / "dataset_description.json").write_text(
        '{"Name":"Synthetic BIDS EEG motor imagery","BIDSVersion":"1.10.0"}',
        encoding="utf-8",
    )
    (bids_root / "participants.tsv").write_text(
        "participant_id\tsex\tage\nsub-01\tF\t21\n",
        encoding="utf-8",
    )

    sfreq = 128
    info = mne.create_info(
        ch_names=["C3", "C4", "Cz", "Pz"],
        sfreq=sfreq,
        ch_types="eeg",
    )
    data = np.random.default_rng(314).normal(size=(4, sfreq * 6))
    raw = mne.io.RawArray(data, info)
    eeg_path = eeg_dir / "sub-01_ses-01_task-mi_run-1_eeg.fif"
    raw.save(eeg_path, overwrite=True)

    events_path = eeg_dir / "sub-01_ses-01_task-mi_run-1_events.tsv"
    events_path.write_text(
        "onset\tduration\ttrial_type\tvalue\n"
        "0.50\t0.40\tleft\t769\n"
        "1.20\t0.40\tright\t770\n"
        "1.90\t0.40\tleft\t769\n"
        "2.60\t0.40\tright\t770\n"
        "3.30\t0.40\tleft\t769\n"
        "4.00\t0.40\tright\t770\n",
        encoding="utf-8",
    )
    events_path.with_suffix(".json").write_text(
        '{"trial_type":{"LongName":"Motor imagery class",'
        '"Levels":{"left":"Left hand","right":"Right hand"}},'
        '"value":{"Description":"Original event code"}}',
        encoding="utf-8",
    )
    channels_path = eeg_dir / "sub-01_ses-01_task-mi_run-1_channels.tsv"
    channels_path.write_text(
        "name\ttype\tunits\tstatus\n"
        "C3\tEEG\tuV\tgood\n"
        "C4\tEEG\tuV\tgood\n"
        "Cz\tEEG\tuV\tgood\n"
        "Pz\tEEG\tuV\tbad\n",
        encoding="utf-8",
    )
    return bids_root, eeg_path, events_path, channels_path
