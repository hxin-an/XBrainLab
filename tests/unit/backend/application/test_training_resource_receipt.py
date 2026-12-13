"""Bounded freshness tests for training resource admission receipts."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from XBrainLab.backend.application import training_resource_receipt as receipt_module
from XBrainLab.backend.application.commands import TrainCommand
from XBrainLab.backend.application.resource_guard import (
    ResourceConfirmationRequiredError,
    ResourcePreflightResult,
)
from XBrainLab.backend.application.training_runtime import TrainingRuntimeContext


class _ExplodingBytesArray:
    """Virtual array that proves admission never materializes all bytes."""

    def __init__(
        self,
        *,
        size: int = 1_000_000_000,
        dtype: str = "int64",
    ) -> None:
        self.shape = (size,)
        self.size = size
        self.dtype = dtype
        self.nbytes = size * 8
        self.flat = self
        self.sample_reads = 0
        self.tobytes_calls = 0
        self._overrides: dict[int, Any] = {}
        self._resource_fingerprint_revision = 0

    def __getitem__(self, index: int) -> Any:
        self.sample_reads += 1
        return self._overrides.get(index, index % 7)

    def tobytes(self) -> bytes:
        self.tobytes_calls += 1
        raise AssertionError("training admission must not materialize array bytes")

    def mutate(self, index: int, value: Any, *, tracked: bool = False) -> None:
        self._overrides[index] = value
        if tracked:
            self._resource_fingerprint_revision += 1


class _EpochData:
    def __init__(self) -> None:
        self.data = _ExplodingBytesArray(dtype="float32")
        self.labels = _ExplodingBytesArray(dtype="int64")

    def get_data(self) -> _ExplodingBytesArray:
        return self.data

    def get_label_list(self) -> _ExplodingBytesArray:
        return self.labels


class _Dataset:
    def __init__(self) -> None:
        self.name = "dataset-7"
        self.epoch_data = _EpochData()
        self.train_mask = _ExplodingBytesArray(dtype="bool")
        self.val_mask = _ExplodingBytesArray(dtype="bool")
        self.test_mask = _ExplodingBytesArray(dtype="bool")
        self._resource_fingerprint_revision = 0

    def get_epoch_data(self) -> _EpochData:
        return self.epoch_data

    def get_name(self) -> str:
        return self.name


def _context() -> tuple[TrainingRuntimeContext, _Dataset]:
    dataset = _Dataset()
    return (
        TrainingRuntimeContext(
            datasets=(dataset,),
            training_option=SimpleNamespace(
                use_cpu=True,
                bs=8,
                epoch=2,
                lr=0.001,
                repeat_num=1,
                optim_params={},
                checkpoint_epoch=0,
                output_dir="./output",
                evaluation_option="last_epoch",
                get_device=lambda: "cpu",
                get_optim_name=lambda: "Adam",
            ),
            model_holder=SimpleNamespace(
                target_model=type("EEGNet", (), {}),
                model_params_map={"input_size": 256, "num_classes": 2},
                pretrained_weight_path=None,
            ),
        ),
        dataset,
    )


def _warning_preflight() -> ResourcePreflightResult:
    return ResourcePreflightResult(
        issues=(),
        warnings=("Training may use most available memory.",),
        diagnostics={"uses_cpu": True},
    )


def _fingerprint(context: TrainingRuntimeContext) -> str:
    annotated = receipt_module.TrainingResourceReceiptAuthority().annotate(
        TrainCommand(),
        context,
        _warning_preflight(),
    )
    return str(annotated.diagnostics["configuration_fingerprint"])


def test_training_fingerprint_never_materializes_array_bytes_and_is_bounded() -> None:
    context, dataset = _context()
    arrays = (
        dataset.epoch_data.data,
        dataset.epoch_data.labels,
        dataset.train_mask,
        dataset.val_mask,
        dataset.test_mask,
    )

    fingerprint = _fingerprint(context)

    assert len(fingerprint) == 64
    assert sum(array.tobytes_calls for array in arrays) == 0
    assert all(
        array.sample_reads <= receipt_module.ARRAY_FINGERPRINT_MAX_SAMPLES
        for array in arrays
    )


@pytest.mark.parametrize(
    "change",
    [
        "labels",
        "train_mask",
        "val_mask",
        "test_mask",
        "shape",
        "dtype",
        "size",
        "unsampled-revision",
        "dataset-revision",
    ],
)
def test_changed_training_scope_invalidates_fingerprint_and_warning_receipt(change):
    context, dataset = _context()
    before = _fingerprint(context)
    authority = receipt_module.TrainingResourceReceiptAuthority()
    initial = authority.annotate(TrainCommand(), context, _warning_preflight())
    with pytest.raises(ResourceConfirmationRequiredError) as issued:
        authority.authorize(TrainCommand(), initial)
    old_challenge = issued.value.diagnostics["resource_preflight"]

    labels = dataset.epoch_data.labels
    if change == "labels":
        labels.mutate(0, 99)
    elif change.endswith("_mask"):
        getattr(dataset, change).mutate(0, True)
    elif change == "unsampled-revision":
        dataset.train_mask.mutate(123_456_789, True, tracked=True)
    elif change == "dataset-revision":
        dataset._resource_fingerprint_revision += 1
    else:
        setattr(
            labels,
            change,
            {
                "shape": (labels.shape[0] + 1,),
                "dtype": "int32",
                "size": labels.size + 1,
            }[change],
        )
    assert _fingerprint(context) != before
    confirmed = TrainCommand(
        resource_preflight_confirmed=True,
        resource_preflight_token=old_challenge["confirmation_token"],
    )
    changed = authority.annotate(confirmed, context, _warning_preflight())

    with pytest.raises(ResourceConfirmationRequiredError) as refreshed:
        authority.authorize(confirmed, changed)

    new_challenge = refreshed.value.diagnostics["resource_preflight"]
    assert new_challenge["confirmation_token"] != old_challenge["confirmation_token"]
    assert new_challenge["scope_fingerprint"] != old_challenge["scope_fingerprint"]


def test_tokenless_training_confirmation_keeps_pending_challenge_but_cannot_run():
    context, _dataset = _context()
    authority = receipt_module.TrainingResourceReceiptAuthority()
    preflight = authority.annotate(TrainCommand(), context, _warning_preflight())
    with pytest.raises(ResourceConfirmationRequiredError) as initial:
        authority.authorize(TrainCommand(), preflight)
    token = initial.value.diagnostics["resource_preflight"]["confirmation_token"]

    with pytest.raises(ResourceConfirmationRequiredError) as tokenless:
        authority.authorize(TrainCommand(resource_preflight_confirmed=True), preflight)
    assert (
        tokenless.value.diagnostics["resource_preflight"]["confirmation_token"] == token
    )

    approved = TrainCommand(
        resource_preflight_confirmed=True,
        resource_preflight_token=token,
    )
    assert authority.authorize(approved, preflight) is True
    with pytest.raises(ResourceConfirmationRequiredError) as replayed:
        authority.authorize(approved, preflight)
    assert (
        replayed.value.diagnostics["resource_preflight"]["confirmation_token"] != token
    )
