"""CPU training inputs shared by plan and persisted-record tests."""

from typing import Any

import mne
import numpy as np
import pytest
import torch

from tests.unit.backend.training.option_inputs import cpu_option_args
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.saliency.provenance import (
    SaliencyArtifactContext,
    SaliencyProducerIdentity,
)
from XBrainLab.backend.splitting.allocation import DatasetGenerator
from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import (
    SplitByType,
    SplitUnit,
    TrainingType,
    ValSplitByType,
)
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.record import EvalRecord

CLASS_NUM = 4
REPEAT = 5
BS = 2


def prediction_record(labels, outputs, *, split="unknown") -> EvalRecord:
    """New predictions with independent, empty stores for all attribution methods."""
    return EvalRecord(labels, outputs, {}, {}, {}, {}, {}, evaluation_split=split)


class FakeCudaTensor(torch.Tensor):
    """CPU-backed tensor that exercises CUDA transfer logic without a GPU."""

    transferred_bytes: list[int] | None = None

    @staticmethod
    def __new__(cls, value: torch.Tensor) -> "FakeCudaTensor":
        return torch.Tensor._make_subclass(  # pyright: ignore[reportPrivateUsage]
            cls,
            value,
            value.requires_grad,
        )

    @property
    def device(self) -> torch.device:
        return torch.device("cuda")

    def to(self, *args: Any, **kwargs: Any) -> torch.Tensor:
        device = kwargs.get("device", args[0] if args else None)
        if device is not None and torch.device(device).type == "cpu":
            if self.transferred_bytes is not None:
                self.transferred_bytes.append(self.numel() * self.element_size())
            return self.as_subclass(torch.Tensor)
        return super().to(*args, **kwargs)


class FakeModel(torch.nn.Module):
    def __init__(self, **kwargs):
        super().__init__()
        self.fc = torch.nn.Linear(CLASS_NUM, CLASS_NUM)

    def forward(self, x):
        x = self.fc(x)
        x = x.squeeze(1)
        return x


@pytest.fixture(scope="module")
def epoch_template():
    labels = np.arange(CLASS_NUM).repeat(REPEAT)
    trials = np.arange(len(labels))
    events = np.column_stack((trials, np.zeros_like(labels), labels))
    data = np.zeros((len(labels), 1, CLASS_NUM))
    data[trials, 0, labels] = labels
    info = mne.create_info(["C1"], sfreq=1, ch_types="eeg")
    event_id = {f"C{i + 1}": i for i in range(CLASS_NUM)}
    epochs = mne.EpochsArray(data, info, events=events, tmin=0, event_id=event_id)
    recordings = []
    for subject in ("01", "02", "03"):
        raw = Raw(f"test/sub-{subject}_ses-01.fif", epochs.copy())
        raw.set_subject_name(subject)
        raw.set_session_name("01")
        recordings.append(raw)
    return Epochs(recordings)


@pytest.fixture
def epochs(epoch_template):
    return epoch_template.copy()


@pytest.fixture
def dataset(epochs):
    test_split_list = [DataSplitter(SplitByType.SUBJECT, "1", SplitUnit.NUMBER, True)]
    val_split_list = [DataSplitter(ValSplitByType.SUBJECT, "1", SplitUnit.NUMBER, True)]
    config = DataSplittingConfig(
        TrainingType.FULL, False, val_split_list, test_split_list
    )
    generator = DatasetGenerator(epochs, config)
    return generator.generate()[0]


@pytest.fixture
def model_holder():
    return ModelHolder(FakeModel, {}, None)


@pytest.fixture
def training_option(tmp_path):
    args = cpu_option_args(str(tmp_path / "training-output"), bs=BS)
    args.update(
        epoch=10,
        lr=0.01,
        checkpoint_epoch=2,
        evaluation_option=TrainingEvaluation.VAL_LOSS,
        repeat_num=5,
    )
    return TrainingOption(**args)


def two_class_saliency_record(*, context, split="unknown") -> EvalRecord:
    saliency = {
        0: np.ones((1, 2, 51), dtype=np.float32),
        1: np.ones((1, 2, 51), dtype=np.float32) * 2,
    }
    return EvalRecord(
        np.array([0, 1]),
        np.array([[0.9, 0.1], [0.1, 0.9]]),
        saliency,
        {},
        {},
        {},
        {},
        evaluation_split=split,
        saliency_context=context,
    )


def saliency_context(
    *, class_map: tuple[tuple[int, str], ...], model: str = "model-1"
) -> SaliencyArtifactContext:
    producer = SaliencyProducerIdentity.from_components(
        dataset={"identity": "dataset"},
        split={"identity": "test"},
        run={"identity": "run-1"},
        model={"identity": model},
    )
    return SaliencyArtifactContext(
        class_map=class_map,
        channel_names=("C3", "C4"),
        sampling_frequency_hz=100.0,
        epoch_start_seconds=0.0,
        epoch_end_seconds=0.01,
        epoch_sample_count=2,
        montage_fingerprint=None,
        epoch_data_fingerprint=producer.dataset_fingerprint,
        producer_identity=producer,
    )
