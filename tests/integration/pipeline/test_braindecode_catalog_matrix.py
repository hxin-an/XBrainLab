"""Product-catalog construction and gradient matrix for Braindecode 1.6.1."""

from __future__ import annotations

import gc
import subprocess
import sys
from typing import Any

import mne
import pytest
import torch

from tests.integration.backend.training_inputs import STANDARD_CHANNEL_NAMES
from XBrainLab.backend.model_base.model_catalog import (
    BraindecodeProviderStatus,
    discover_braindecode_model_specs,
    get_model_spec,
)

_HEALTHY_PROVIDER = BraindecodeProviderStatus(
    available=True,
    installed_version="1.6.1",
    reason="",
    checked=True,
)

_STATIC_SELECTABLE_MODEL_IDS = tuple(
    spec.model_id
    for spec in discover_braindecode_model_specs(
        provider_status=_HEALTHY_PROVIDER,
    )
    if spec.available
)
_MACOS_FAMILY_REPRESENTATIVES = frozenset(
    {
        "braindecode.eegnet",
        "braindecode.eegconformer",
        "braindecode.fbcnet",
        "braindecode.biot",
        "braindecode.dgcnn",
        "braindecode.deepsleepnet",
    }
)


def _model_ids_for_platform(platform: str) -> tuple[str, ...]:
    if platform == "darwin":
        return tuple(
            model_id
            for model_id in _STATIC_SELECTABLE_MODEL_IDS
            if model_id in _MACOS_FAMILY_REPRESENTATIVES
        )
    return _STATIC_SELECTABLE_MODEL_IDS


_PLATFORM_MODEL_IDS = _model_ids_for_platform(sys.platform)


def _standard_chs_info(channels: int, sfreq: float) -> list[dict[str, Any]]:
    names = list(STANDARD_CHANNEL_NAMES[:channels])
    info = mne.create_info(names, sfreq=sfreq, ch_types="eeg")
    info.set_montage(mne.channels.make_standard_montage("standard_1020"))
    return [dict(channel) for channel in info["chs"]]


def _signal_context(model_id: str) -> dict[str, Any]:
    channels = 22
    samples = 256
    sfreq = 128.0
    chs_info: list[dict[str, Any]] | None = None

    if model_id == "braindecode.sleepstagerblanco2020":
        samples = 512
    elif model_id == "braindecode.attnsleep":
        channels = 1
        samples = 3_000
        sfreq = 100.0
    elif model_id == "braindecode.labram":
        from XBrainLab.backend.model_base.legacy_braindecode.models.labram import (
            LABRAM_CHANNEL_ORDER,
        )

        channels = len(LABRAM_CHANNEL_ORDER)
        samples = 400
        chs_info = [
            {"ch_name": name, "loc": [float("nan")] * 12}
            for name in LABRAM_CHANNEL_ORDER
        ]
    elif model_id == "braindecode.interpolatedlabram":
        samples = 400
    elif model_id == "braindecode.luna":
        samples = 280
    elif model_id == "braindecode.cbramod":
        samples = 400
    elif model_id == "braindecode.eegdino":
        channels = 19

    if chs_info is None:
        chs_info = _standard_chs_info(channels, sfreq)
    return {
        "n_classes": 4,
        "channels": channels,
        "samples": samples,
        "sfreq": sfreq,
        "chs_info": chs_info,
    }


def test_static_selectable_inventory_remains_complete() -> None:
    assert len(_STATIC_SELECTABLE_MODEL_IDS) == 54
    assert len(set(_STATIC_SELECTABLE_MODEL_IDS)) == 54


def test_windows_matrix_keeps_every_selectable_model() -> None:
    assert _model_ids_for_platform("win32") == _STATIC_SELECTABLE_MODEL_IDS


def test_macos_matrix_is_bounded_to_family_representatives() -> None:
    assert set(_model_ids_for_platform("darwin")) == _MACOS_FAMILY_REPRESENTATIVES


@pytest.mark.parametrize("model_id", _PLATFORM_MODEL_IDS)
def test_selectable_upstream_model_builds_and_supports_finite_gradient(
    model_id: str,
) -> None:
    context = _signal_context(model_id)
    spec = get_model_spec(
        model_id,
        provider_status=_HEALTHY_PROVIDER,
        signal_context=context,
    )
    assert spec.available, spec.unavailable_reason

    torch.manual_seed(1301)
    model = spec.factory(**context, **spec.default_parameters()).eval()
    inputs = torch.randn(
        1,
        context["channels"],
        context["samples"],
        generator=torch.Generator().manual_seed(1303),
    )
    output = model(inputs)

    assert isinstance(output, torch.Tensor)
    assert tuple(output.shape) == (1, 4)
    assert output.isfinite().all()

    output.float().square().mean().backward()
    gradients = [
        parameter.grad
        for parameter in model.parameters()
        if parameter.requires_grad and parameter.grad is not None
    ]
    assert gradients
    assert all(gradient.isfinite().all() for gradient in gradients)

    del output, inputs, model
    gc.collect()


def test_sleep_lstm_step_preserves_dropout_and_gradients() -> None:
    from XBrainLab.backend.model_base.model_catalog import _sleep_lstm_step

    layer = torch.nn.LSTM(
        8, 4, num_layers=2, dropout=0.5, bidirectional=True, batch_first=True
    )
    inputs = torch.randn(3, 1, 8, requires_grad=True)
    params = (inputs, *layer.parameters())
    for training in (False, True):
        layer.train(training)
        torch.manual_seed(421)
        expected, state = layer(inputs)
        reference = torch.autograd.grad(expected.sum(), params)
        torch.manual_seed(421)
        actual, actual_state = _sleep_lstm_step(layer, inputs)
        torch.testing.assert_close(actual_state, state)
        torch.testing.assert_close(actual, expected)
        for grad, target in zip(
            torch.autograd.grad(actual.sum(), params), reference, strict=True
        ):
            torch.testing.assert_close(grad, target)


def test_deepsleepnet_training_process_exits_cleanly() -> None:
    # The crash occurs during native teardown, after all tensor checks succeed.
    script = """
import sys
import torch
from XBrainLab.backend.model_base.model_catalog import get_model_spec

use_cuda = sys.platform == "win32" and torch.cuda.is_available()
device = "cuda" if use_cuda else "cpu"
spec = get_model_spec("braindecode.deepsleepnet")
model = spec.factory(n_classes=2, channels=4, samples=257, sfreq=128.0).to(device)
assert model.bilstm.dropout == 0.5
x = torch.randn(2, 4, 257, device=device)
features = torch.randn(2, 1, model.bilstm.input_size, device=device)
assert not torch.equal(model.bilstm(features)[0], model.bilstm(features)[0])
model.train()(x).square().mean().backward()
for param in model.bilstm.parameters():
    assert param.grad is not None and torch.isfinite(param.grad).all()
model.eval()
assert torch.equal(model.bilstm(features)[0], model.bilstm(features)[0])
saliency, = torch.autograd.grad(model(x.requires_grad_()).sum(), x)
assert torch.isfinite(saliency).all()
if device == "cuda":
    torch.cuda.synchronize()
print("backward complete", x.device.type, flush=True)
"""
    result = subprocess.run(  # noqa: S603 - current interpreter, fixed test code
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    use_cuda = sys.platform == "win32" and torch.cuda.is_available()
    expected = "cuda" if use_cuda else "cpu"
    assert f"backward complete {expected}" in result.stdout, result.stderr
    assert result.returncode == 0, (result.returncode, result.stderr)
