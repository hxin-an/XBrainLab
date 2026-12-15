"""Fresh one-epoch CPU inputs for the real TrainingOption constructor."""

from typing import Any

import torch

from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption


def cpu_option_args(output_dir: str, *, bs: int) -> dict[str, Any]:
    return {
        "output_dir": output_dir,
        "optim": torch.optim.Adam,
        "optim_params": {},
        "use_cpu": True,
        "gpu_idx": None,
        "epoch": 1,
        "bs": bs,
        "lr": 0.001,
        "checkpoint_epoch": 0,
        "evaluation_option": TrainingEvaluation.LAST_EPOCH,
        "repeat_num": 1,
    }


def receipt_training_option() -> TrainingOption:
    """Use the same actual CPU configuration when issuing and checking receipts."""
    options = cpu_option_args("./output", bs=8)
    options.update(epoch=2, seed=7)
    return TrainingOption(**options)
