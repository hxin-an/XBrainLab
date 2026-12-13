"""Shared real Data Interpretation setup for integration tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    PreprocessCommand,
    PreprocessOperation,
    PreviewInterpretationCommand,
    SaveDatasetSplitCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.commands import Command
from XBrainLab.backend.application.results import CommandResult

GRAZ_2A_CLASS_MAP = {
    "769": "left hand",
    "770": "right hand",
    "771": "feet",
    "772": "tongue",
}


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


def import_recording_through_interpretation(
    service: ApplicationService,
    path: str | Path,
    *,
    class_map: dict[str, str] | None = None,
) -> CommandResult:
    """Import one real recording through the supported application workflow."""
    source_path = str(Path(path).resolve())
    choices: dict[str, Any] = {"selected_eeg_files": [source_path]}
    if class_map:
        choices.update(
            {
                "label_carrier": "embedded_events",
                "class_map": dict(class_map),
            }
        )
    else:
        choices["skip_labels"] = True

    commands = (
        ScanSourceCommand(source_path=source_path, source_hint="file"),
        PreviewInterpretationCommand(choices=choices),
        ValidateInterpretationCommand(),
        ApplyInterpretationCommand(confirmed=True),
    )
    return execute_ok(service, *commands)
