"""Focused contracts for saliency resource admission."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import torch

from tests.unit.backend.resource_fixtures import stub_system_ram
from XBrainLab.backend.application import saliency_resource
from XBrainLab.backend.saliency.policy import (
    baseline_saliency_params,
    normalize_saliency_params,
)
from XBrainLab.backend.training.model_holder import ModelHolder

from .analysis_data import analysis_dataset


def _model(**_):
    return torch.nn.Linear(10, 100, bias=False)


def _option(*, batch_size: int = 4, repeat_count: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        bs=batch_size,
        repeat_num=repeat_count,
        use_cpu=True,
        gpu_idx=None,
    )


def test_estimate_uses_shape_batch_methods_and_noise_partition() -> None:
    dataset = analysis_dataset((32, 8, 128), test_count=16)
    automatic_params, _method = normalize_saliency_params(
        "SmoothGrad",
        {"nt_samples": 16},
    )
    partitioned_params, _method = normalize_saliency_params(
        "SmoothGrad",
        {"nt_samples": 16, "nt_samples_batch_size": 2},
    )

    automatic = saliency_resource.estimate_saliency_resources(
        [dataset],
        _option(batch_size=8, repeat_count=2),
        ModelHolder(_model, {}),
        automatic_params,
    )
    partitioned = saliency_resource.estimate_saliency_resources(
        [dataset],
        _option(batch_size=8, repeat_count=2),
        ModelHolder(_model, {}),
        partitioned_params,
    )

    assert automatic["model_parameter_bytes"] == 4000
    assert automatic["datasets"][0]["epoch_shape"] == [32, 8, 128]
    assert automatic["datasets"][0]["evaluation_batch_size"] == 8
    assert automatic["selected_methods"] == ["SmoothGrad"]
    assert automatic["peak_noise_partition"] == 16
    assert partitioned["peak_noise_partition"] == 2
    assert automatic["expanded_batch_bytes"] == (
        partitioned["expanded_batch_bytes"] * 8
    )
    assert automatic["retained_attribution_bytes"] == 16 * 8 * 128 * 4 * 2


@pytest.mark.parametrize("risk", ["safe", "warning", "unknown"])
def test_recommended_preflight_tracks_available_memory(monkeypatch, risk):
    dataset = (
        analysis_dataset((8, 2, 16), test_count=4)
        if risk == "unknown"
        else analysis_dataset((32, 8, 128), test_count=8)
    )
    params, _ = normalize_saliency_params(None, baseline_saliency_params())
    args = ([dataset], _option(), ModelHolder(_model, {}), params)
    available = None
    if risk == "safe":
        available = 2 * 1024**3
    elif risk == "warning":
        estimate = saliency_resource.estimate_saliency_resources(*args)
        available = estimate["estimated_ram_working_set_bytes"] * 10 // 7
    stub_system_ram(
        monkeypatch, available=available, total=available * 2 if available else None
    )
    result = saliency_resource.check_saliency_resource_preflight(*args)
    assert not result.blocking
    assert result.requires_confirmation is (risk != "safe")
    assert result.risk_level.value == risk
    assert result.diagnostics["selected_methods"] == ["Gradient", "Gradient * Input"]
    assert result.diagnostics["peak_noise_partition"] == 1
    if risk == "unknown":
        assert "available RAM" in result.message
        assert result.diagnostics["ram_risk_level"] == "unknown"


def test_preflight_uses_the_same_epochs_for_model_and_batch_shape(monkeypatch):
    dataset = analysis_dataset((8, 2, 16), test_count=4)
    replacement = analysis_dataset((8, 6, 64), test_count=4)
    reads = iter((dataset.epoch_data, replacement.epoch_data))
    monkeypatch.setattr(dataset, "get_epoch_data", lambda: next(reads))
    estimate = saliency_resource.estimate_saliency_resources(
        [dataset], _option(), ModelHolder(_model, {}), baseline_saliency_params()
    )
    assert estimate["datasets"][0]["epoch_shape"] == [8, 2, 16]
    assert estimate["datasets"][0]["evaluation_input_bytes"] == 4 * 2 * 16 * 4


def test_preflight_fails_closed_when_epoch_shape_is_unavailable() -> None:
    dataset = analysis_dataset((8, 2, 16), test_count=4)
    dataset.epoch_data.data = object()
    params, _method = normalize_saliency_params(None, baseline_saliency_params())

    result = saliency_resource.check_saliency_resource_preflight(
        [dataset],
        _option(),
        ModelHolder(_model, {}),
        params,
    )

    assert result.blocking
    assert "epoch shape" in result.message
    assert result.diagnostics["reason"] == "resource_context_unavailable"


def test_resource_estimate_uses_retained_records_from_one_pass() -> None:
    dataset = analysis_dataset((16, 8, 128), test_count=4)
    empty = analysis_dataset((16, 8, 128), test_count=4)
    dataset.val_mask[4:10] = [True] * 6

    def holder(source, splits):
        records = iter(
            SimpleNamespace(model=_model(), split=split, is_finished=lambda: True)
            for split in splits
        )
        return SimpleNamespace(
            dataset=source,
            get_plans=lambda: records,
            option=_option(),
            model_holder=ModelHolder(_model, {}),
            get_saliency_evaluation_split=lambda record: record.split,
        )

    estimate = saliency_resource.estimate_saliency_resources(
        [dataset, empty],
        _option(repeat_count=9),
        None,
        baseline_saliency_params(),
        training_plan_holders=(
            holder(dataset, ["test", "validation"]),
            holder(empty, []),
        ),
    )
    assert estimate["retained_attribution_bytes"] == 2 * 6 * 8 * 128 * 4 * 2
