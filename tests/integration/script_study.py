"""Shared real recording inputs and command checks for Python workflow tests."""

from contextlib import closing, contextmanager
from pathlib import Path

import mne
import numpy as np
import pytest

from tests.interpretation_choices import class_value_decisions
from XBrainLab import Session
from XBrainLab.backend.application.commands import (
    ApplyMontageCommand,
    CreateEpochCommand,
    SaveDatasetSplitCommand,
    SaveInterpretationRecipeCommand,
)
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.scripting.execution import build_script_session


def backend(session):
    return get_application_service(session.study)


@contextmanager
def analysis(script=None):
    """Close both fresh and reconstructed sessions, including failed assertions."""
    with closing(
        Session() if script is None else build_script_session(script)
    ) as session:
        yield session, backend(session)


def execute(service, command):
    result = service.execute(command)
    assert result.ok, result.message
    return result


def export(service):
    source, blocker = service.get_python_script_preview()
    assert blocker == "", blocker
    return source


def apply_script(live, staged, generation, *, confirmed: object = False):
    live.apply_python_script_study(
        staged.study, expected_publication_generation=generation, confirmed=confirmed
    )


def fail_transfer(monkeypatch, live, staged, generation):
    """Fail verification after swapping studies and leave both available for retry."""

    def fail():
        raise RuntimeError("forced transfer failure")

    with monkeypatch.context() as patch:
        patch.setattr(live, "_verify_script_replacement", fail)
        with pytest.raises(RuntimeError, match="forced transfer failure"):
            apply_script(live, staged, generation)


def save_recipe(eeg, path):
    with analysis() as (session, service):
        session.import_data(eeg, choices={"skip_labels": True}, confirmed=True)
        execute(service, SaveInterpretationRecipeCommand(str(path)))


def manual_montage():
    return ApplyMontageCommand(
        channels=["C3", "Cz", "C4"],
        positions=[(-0.07, 0, 0), (0, 0.07, 0), (0.07, 0, 0)],
    )


def import_motor(session, path, *, select_events=False):
    choices = {
        "label_carrier": "embedded_events",
        "event_roles": {"internal_events": "class cue"},
        "class_map": {"1": "left", "2": "right"},
    }
    if select_events:
        choices["internal_event_selection"] = {
            "label_event_codes": ["left", "right"],
            "class_map": {"left": "left", "right": "right"},
        }
    session.import_data(path, choices=choices, confirmed=True)


def split_trials(session, **options):
    session.split_data(
        training_mode="full_data",
        test_by="trial",
        test_ratio=0.25,
        validation_by="trial",
        validation_ratio=0.25,
        **options,
    )


def train_eegnet(session, output, **options):
    session.train(
        model="EEGNet (XBrainLab)",
        epochs=1,
        batch_size=2,
        learning_rate=0.001,
        device="cpu",
        output_dir=output,
        **options,
    )


def write_eeg(path: Path) -> None:
    signal = np.sin(np.arange(2000) / 33)[None, :] * 1e-6
    mne.io.RawArray(
        np.vstack([signal, signal * 2, signal * 3]),
        mne.create_info(["C3", "Cz", "C4"], 200.0, ch_types="eeg"),
        verbose=False,
    ).save(path, verbose=False)


def bids_interval_choices(eeg, events, classes):
    return {
        "selected_eeg_files": [str(eeg)],
        "label_carrier_choices": {
            str(events): {
                "label_field": "trial_type",
                "anchor": "onset",
                "duration_field": "duration",
                "time_model": "seconds",
                "placement_method": "interval",
                "value_decisions": class_value_decisions(classes),
            }
        },
    }


def bids_layout_files(tmp_path):
    root = tmp_path / "bids"
    eeg = root / "sub-01" / "eeg"
    eeg.mkdir(parents=True)
    source = eeg / "sub-01_task-rest_eeg.fif"
    write_eeg(source)
    (root / "dataset_description.json").write_text(
        '{"Name":"montage","BIDSVersion":"1.9.0"}'
    )
    (eeg / "sub-01_electrodes.tsv").write_text(
        "name\tx\ty\tz\nC3\t-0.07\t0.0\t0.05\nC4\t0.07\t0.0\t0.05\nCz\t0.0\t0.06\t0.09\n"
    )
    (eeg / "sub-01_coordsystem.json").write_text(
        '{"EEGCoordinateSystem":"CapTrak","EEGCoordinateUnits":"m"}'
    )
    return root, source


def ready_for_training(session: Session, root: Path) -> None:
    from tests.integration.pipeline.test_application_service_fif_visualization_smoke import (
        _write_command_spine_fif,
    )

    source = root / "motor_raw.fif"
    _write_command_spine_fif(source)
    session.import_data(
        source,
        choices={
            "label_carrier": "embedded_events",
            "internal_event_selection": {
                "label_event_codes": ["left", "right"],
                "class_map": {"left": "left", "right": "right"},
            },
        },
        confirmed=True,
    )
    service = backend(session)
    for command in (
        CreateEpochCommand(t_min=0.0, t_max=1.3, event_ids=["left", "right"]),
        SaveDatasetSplitCommand(test_ratio=0.25, val_ratio=0.25),
    ):
        execute(service, command)
