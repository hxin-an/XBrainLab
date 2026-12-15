"""Small, fresh CPU or automatic-device training requests for backend workflows."""

from pathlib import Path
from typing import Any

import mne
import numpy as np
import torch

from scripts.validation.training_evidence_fixture import write_training_ready_raw_fif
from XBrainLab.backend.application import ConfigureTrainingCommand
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption


def one_epoch(output_dir: Path, **settings: Any) -> ConfigureTrainingCommand:
    return ConfigureTrainingCommand(
        epoch=1,
        batch_size=2,
        learning_rate=0.001,
        output_dir=str(output_dir),
        **settings,
    )


def make_synthetic_dataset(name: str = "tiny-synthetic"):
    """Create a real tiny Dataset with mutually exclusive split masks."""
    n_trials, n_channels, n_samples, n_classes = 12, 4, 168, 2
    rng = np.random.default_rng(0)
    X = rng.standard_normal((n_trials, n_channels, n_samples)).astype(np.float32)
    y = np.arange(n_trials, dtype=int) % n_classes
    events = np.column_stack(
        (np.arange(n_trials), np.zeros(n_trials, dtype=int), y),
    )
    info = mne.create_info(
        [f"EEG-{index}" for index in range(n_channels)],
        sfreq=128,
        ch_types="eeg",
    )
    mne_epochs = mne.EpochsArray(
        X,
        info,
        events=events,
        event_id={"class-0": 0, "class-1": 1},
        verbose=False,
    )
    epoch_data = Epochs([Raw(f"{name}-epo.fif", mne_epochs)])
    config = DataSplittingConfig(TrainingType.FULL, False, [], [])
    dataset = Dataset(epoch_data, config)
    dataset.set_name(name)
    dataset.train_mask[:8] = True
    dataset.val_mask[8:10] = True
    dataset.test_mask[10:] = True
    dataset.remaining_mask[:] = False

    masks = np.stack((dataset.train_mask, dataset.val_mask, dataset.test_mask))
    np.testing.assert_array_equal(masks.sum(axis=0), np.ones(n_trials))
    return dataset, n_classes, n_channels, n_samples


def tiny_training_option(
    *,
    output_dir: Path,
    epoch=1,
    repeat=1,
    evaluation=TrainingEvaluation.VAL_ACC,
    seed=None,
) -> TrainingOption:
    return TrainingOption(
        output_dir=str(output_dir),
        optim=torch.optim.Adam,
        optim_params={},
        use_cpu=True,
        gpu_idx=None,
        epoch=epoch,
        bs=2,
        lr=0.001,
        checkpoint_epoch=1,
        evaluation_option=evaluation,
        repeat_num=repeat,
        seed=seed,
    )


def write_synthetic_raw_fif(tmp_path: Path) -> Path:
    return write_training_ready_raw_fif(
        tmp_path / "synthetic_raw.fif",
        seed=42,
        duration=26,
        channels=("EEG0", "EEG1", "EEG2", "EEG3"),
    )


STANDARD_CHANNEL_NAMES = (
    "Fp1",
    "Fp2",
    "F7",
    "F3",
    "Fz",
    "F4",
    "F8",
    "T7",
    "C3",
    "Cz",
    "C4",
    "T8",
    "P7",
    "P3",
    "Pz",
    "P4",
    "P8",
    "O1",
    "Oz",
    "O2",
    "FC1",
    "FC2",
)


EXPECTED_SYNTHETIC_SPLIT_25_25_SUMMARY = {
    "count": 1,
    "train_count": 6,
    "val_count": 3,
    "test_count": 3,
    "audit": {
        "ok": True,
        "dataset_count": 1,
        "issues": [],
        "truncated_issue_count": 0,
    },
}
