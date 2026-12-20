"""Shared real Data Interpretation setup for integration tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import numpy as np

from scripts.validation.fetch_public_eeg_fixtures import resolve_public_fixture_dir
from tests.interpretation_choices import class_value_decisions
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    PreprocessCommand,
    PreprocessOperation,
    PreviewInterpretationCommand,
    QueryStateCommand,
    ReloadInterpretationRecipeCommand,
    SaveDatasetSplitCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.commands import Command
from XBrainLab.backend.application.results import CommandResult

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "data"
GRAZ_RECORDING = _FIXTURES / "A01T.gdf"
GRAZ_LABELS = _FIXTURES / "label" / "A01T.mat"


def execute_ok(
    service: ApplicationService, command: Command, *rest: Command
) -> CommandResult:
    """Run setup through real handlers and report the first unexpected failure."""
    for step in (command, *rest):
        result = service.execute(step)
        assert result.ok is True, result.message
    return result


def bandpass_for_training(service: ApplicationService) -> None:
    execute_ok(
        service,
        PreprocessCommand(
            operation=PreprocessOperation.BANDPASS, low_freq=4, high_freq=38
        ),
    )


def normalize_z_score(service: ApplicationService) -> None:
    execute_ok(
        service,
        PreprocessCommand(operation=PreprocessOperation.NORMALIZE, method="z-score"),
    )


def save_trial_split(service: ApplicationService) -> CommandResult:
    return execute_ok(
        service,
        SaveDatasetSplitCommand(
            test_ratio=0.2,
            val_ratio=0.2,
            split_strategy="trial",
            training_mode="individual",
        ),
    )


def preview_bids(
    service: ApplicationService, root: Path, choices: dict[str, Any]
) -> CommandResult:
    return execute_ok(
        service,
        ScanSourceCommand(str(root), source_hint="bids"),
        PreviewInterpretationCommand(choices=choices),
    )


def apply_reviewed(service: ApplicationService) -> CommandResult:
    return execute_ok(
        service,
        ValidateInterpretationCommand(),
        ApplyInterpretationCommand(confirmed=True),
    )


def assert_apply_rejected(service: ApplicationService) -> CommandResult:
    """A rejected first import must leave both recordings and public views empty."""
    applied = service.execute(ApplyInterpretationCommand(confirmed=True))
    assert applied.ok is False, applied.message
    assert not applied.changed_state.raw_changed
    assert not applied.changed_state.preprocessed_changed
    assert applied.state.raw.count == 0
    assert service.study.loaded_data_list == []
    assert service.study.preprocessed_data_list == []
    summary = execute_ok(service, QueryStateCommand(query="data_summary"))
    assert summary.diagnostics["count"] == 0
    return applied


def check_bids_recipe_roundtrip(
    root: Path,
    choices: dict[str, Any],
    recipe: Path,
    check: Callable[[ApplicationService, CommandResult], None],
) -> CommandResult:
    """Check the same observations on a real import and a fresh recipe replay."""

    def apply_and_check(service):
        validated = execute_ok(service, ValidateInterpretationCommand())
        assert not validated.state.interpretation.blocked_reasons
        applied = execute_ok(service, ApplyInterpretationCommand(confirmed=True))
        check(service, applied)

    with closing(ApplicationService()) as writer:
        preview = preview_bids(writer, root, choices)
        apply_and_check(writer)
        execute_ok(writer, SaveInterpretationRecipeCommand(str(recipe)))
    with closing(ApplicationService()) as replay:
        execute_ok(replay, ReloadInterpretationRecipeCommand(str(recipe)))
        apply_and_check(replay)
    return preview


def embedded_event_choices(classes: dict[str, str]) -> dict[str, Any]:
    return {
        "label_carrier": "embedded_events",
        "class_map": dict(classes),
        "internal_event_selection": {
            "label_event_codes": list(classes),
            "class_map": dict(classes),
        },
    }


def embedded_left_right_choices() -> dict[str, Any]:
    return embedded_event_choices({"left": "left", "right": "right"})


def recording_commands(paths: list[str], **choices: Any):
    """Scan the first file and review the exact selection supplied by the test."""
    return (
        ScanSourceCommand(source_path=paths[0], source_hint="file"),
        PreviewInterpretationCommand(choices={"selected_eeg_files": paths, **choices}),
        ValidateInterpretationCommand(),
        ApplyInterpretationCommand(confirmed=True),
    )


def import_graz_mat(
    service: ApplicationService,
    *,
    source_hint: str,
    target_event_codes: list[str],
    **placement: str,
) -> None:
    """Apply the A01T class labels at the scenario's chosen EEG events."""
    path, label = str(GRAZ_RECORDING), str(GRAZ_LABELS)
    classes = {"1": "left hand", "2": "right hand", "3": "feet", "4": "tongue"}
    carrier = {
        "label_field": "classlabel",
        "placement_method": "eeg_event",
        "target_event_codes": target_event_codes,
        "value_decisions": class_value_decisions(classes),
        **placement,
    }
    execute_ok(
        service,
        ScanSourceCommand(path, source_hint=source_hint, label_sources=[label]),
        PreviewInterpretationCommand(
            choices={
                "selected_eeg_files": [path],
                "label_carrier_choices": {label: carrier},
            }
        ),
    )
    apply_reviewed(service)


def import_recording_through_interpretation(
    service: ApplicationService,
    path: str | Path,
    *,
    class_map: dict[str, str] | None = None,
) -> CommandResult:
    """Import one real recording through the supported application workflow."""
    choices = (
        {"label_carrier": "embedded_events", "class_map": dict(class_map)}
        if class_map
        else {"skip_labels": True}
    )
    return execute_ok(
        service, *recording_commands([str(Path(path).resolve())], **choices)
    )


def write_brainvision_header(eeg: Path) -> None:
    eeg.write_text(
        "Brain Vision Data Exchange Header File Version 1.0\n"
        "[Common Infos]\nCodepage=UTF-8\n"
        f"DataFile={eeg.with_suffix('.eeg').name}\n"
        f"MarkerFile={eeg.with_suffix('.vmrk').name}\n"
        "DataFormat=BINARY\nDataOrientation=MULTIPLEXED\n"
        "NumberOfChannels=2\nSamplingInterval=10000\n"
        "[Binary Infos]\nBinaryFormat=IEEE_FLOAT_32\n"
        "[Channel Infos]\nCh1=C3,,1,µV\nCh2=C4,,1,µV\n",
        encoding="utf-8",
    )


def write_flash_bids(
    tmp_path: Path,
) -> tuple[Path, Path, Path]:
    root = tmp_path / "bids"
    eeg_dir = root / "sub-01" / "eeg"
    eeg_dir.mkdir(parents=True)
    (root / "dataset_description.json").write_text(
        json.dumps(
            {"Name": "timestamp label-field regression", "BIDSVersion": "1.10.0"}
        ),
        encoding="utf-8",
    )
    eeg = eeg_dir / "sub-01_task-cvep_eeg.vhdr"
    # A real tiny recording without a dependency on the optional pybv exporter.
    eeg.with_suffix(".eeg").write_bytes(np.zeros((1_000, 2), dtype="<f4").tobytes())
    write_brainvision_header(eeg)
    eeg.with_suffix(".vmrk").write_text(
        "Brain Vision Data Exchange Marker File, Version 1.0\n"
        "[Common Infos]\nCodepage=UTF-8\n"
        f"DataFile={eeg.with_suffix('.eeg').name}\n"
        "[Marker Infos]\n"
        "Mk1=Comment,0.0,101,1,0\nMk2=Comment,1.0,201,1,0\n"
        "Mk3=Comment,0.0,301,1,0\nMk4=Comment,1.0,401,1,0\n",
        encoding="utf-8",
    )
    events = eeg_dir / "sub-01_task-cvep_events.tsv"
    events.write_text(
        "onset\tduration\ttrial_type\tvalue\ttrial_id\n"
        "1.0\t0\t0.0\t1\t0\n"
        "2.0\t0\t1.0\t2\tn/a\n"
        "3.0\t0\t0.0\t1\t1\n"
        "4.0\t0\t1.0\t2\tn/a\n",
        encoding="utf-8",
    )
    events.with_suffix(".json").write_text(
        json.dumps(
            {
                "trial_id": {
                    "Description": "Source-owned target ID at a trial onset.",
                    "Levels": {"0": "Target 0", "1": "Target 1"},
                },
                "value": {"Description": "Generic binary flash code, not a class."},
            }
        ),
        encoding="utf-8",
    )
    (eeg_dir / "sub-01_task-cvep_channels.tsv").write_text(
        "name\ttype\tunits\tstatus\nC3\tEEG\tuV\tgood\nC4\tEEG\tuV\tgood\n",
        encoding="utf-8",
    )
    return root, eeg, events


def flash_trial_choices(eeg: Path, events: Path, **options) -> dict[str, Any]:
    """Use trial identity in place of the generic flash code."""
    options.setdefault("label_field", "trial_id")
    options.setdefault("placement_method", "time_field")
    options.setdefault("granularity", "trial")
    return interval_choices(
        eeg,
        events,
        class_value_decisions({"0": "Target 0", "1": "Target 1"}),
        **options,
    )


def inherited_flash_dataset(tmp_path: Path, *, multiple: bool = False):
    root, eeg, events = write_flash_bids(tmp_path)
    waveform = np.arange(2_000, dtype="<f4").reshape(1_000, 2) / 100
    eeg.with_suffix(".eeg").write_bytes(waveform.tobytes())
    recordings = [eeg]
    if multiple:
        second = eeg.with_name("sub-01_task-cvep_run-2_eeg.vhdr")
        for suffix in (".vhdr", ".vmrk"):
            second.with_suffix(suffix).write_text(
                eeg.with_suffix(suffix)
                .read_text(encoding="utf-8")
                .replace(eeg.stem, second.stem),
                encoding="utf-8",
            )
        second.with_suffix(".eeg").write_bytes(waveform.tobytes())
        recordings.append(second)
    inherited_events = root / "task-cvep_events.tsv"
    events.rename(inherited_events)
    events.with_suffix(".json").rename(inherited_events.with_suffix(".json"))
    eeg.with_name("sub-01_task-cvep_channels.tsv").unlink()
    channels = root / "task-cvep_channels.tsv"
    channels.write_text(
        "name\ttype\tunits\tstatus\nC3\tEEG\tuV\tgood\nC4\tEOG\tuV\tbad\n",
        encoding="utf-8",
    )
    choices = flash_trial_choices(eeg, inherited_events)
    choices["selected_eeg_files"] = [str(path) for path in recordings]
    return root, recordings, choices, waveform.T * 1e-6, channels


def flash_class_event_samples(service: ApplicationService) -> dict[str, list[int]]:
    events, event_id = service.study.loaded_data_list[0].get_event_list()
    return {
        name: events[events[:, 2] == code, 0].tolist()
        for name, code in event_id.items()
        if name in {"Target 0", "Target 1"}
    }


PUBLIC_DATA_DIR = resolve_public_fixture_dir()
MNE_BIDS_ROOT = PUBLIC_DATA_DIR / "mne-bids-tiny-eeg"
MNE_BIDS_EEG_DIR = MNE_BIDS_ROOT / "sub-01" / "ses-eeg" / "eeg"
MNE_BIDS_EEG = MNE_BIDS_EEG_DIR / "sub-01_ses-eeg_task-rest_eeg.vhdr"
MNE_BIDS_EVENTS = MNE_BIDS_EEG_DIR / "sub-01_ses-eeg_task-rest_events.tsv"
MNE_BIDS_CHANNELS = MNE_BIDS_EEG_DIR / "sub-01_ses-eeg_task-rest_channels.tsv"


def mne_bids_choices() -> dict[str, Any]:
    return interval_choices(
        MNE_BIDS_EEG,
        MNE_BIDS_EVENTS,
        value_decisions={
            "show_stimulus": {
                "role": "stimulus",
                "keep_event": True,
                "use_as_class": True,
                "class_name": "show_stimulus",
            },
            "start_experiment": {
                "role": "system",
                "keep_event": True,
                "use_as_class": True,
                "class_name": "start_experiment",
            },
        },
    )


def embedded_fif_commands(path: Path):
    """Import the selected motor imagery annotations through all four commands."""
    return recording_commands([str(path)], **embedded_left_right_choices())


def interval_choices(
    eeg: Path, events: Path, value_decisions=None, **options
) -> dict[str, Any]:
    """Leave values unresolved for label review unless decisions are supplied."""
    if value_decisions is not None:
        options["value_decisions"] = value_decisions
    return {
        "selected_eeg_files": [str(eeg)],
        "label_carrier_choices": {
            str(events): {
                "label_field": "trial_type",
                "anchor": "onset",
                "duration_field": "duration",
                "time_model": "seconds",
                "placement_method": "interval",
                **options,
            }
        },
    }
