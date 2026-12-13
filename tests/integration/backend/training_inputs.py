"""Small, fresh CPU or automatic-device training requests for backend workflows."""

from pathlib import Path
from typing import Any

from XBrainLab.backend.application import ConfigureTrainingCommand


def one_epoch(output_dir: Path, **settings: Any) -> ConfigureTrainingCommand:
    return ConfigureTrainingCommand(
        epoch=1,
        batch_size=2,
        learning_rate=0.001,
        output_dir=str(output_dir),
        **settings,
    )
