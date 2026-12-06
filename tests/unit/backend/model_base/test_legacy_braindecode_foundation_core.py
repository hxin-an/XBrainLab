from __future__ import annotations

import importlib
from pathlib import Path

import pytest
import torch

from .model_parity import (
    assert_finite_backward,
    assert_same_output,
    copy_upstream_weights,
    resolve_model_class,
)

_FOUNDATION_CORE_MODELS = (
    ("eegpt", "EEGPT", False),
    ("eegpt", "InterpolatedEEGPT", True),
    ("biot", "BIOT", False),
    ("biot", "InterpolatedBIOT", True),
    ("bendr", "BENDR", False),
    ("bendr", "InterpolatedBENDR", True),
)


def _base_kwargs(class_name: str) -> tuple[dict[str, object], int, int]:
    if class_name.endswith("EEGPT"):
        return (
            {
                "n_outputs": 3,
                "n_times": 256,
                "patch_size": 32,
                "patch_stride": 16,
                "embed_num": 2,
                "embed_dim": 32,
                "depth": 1,
                "num_heads": 4,
                "mlp_ratio": 2,
                "n_chans_target": 19,
            },
            19 if class_name.startswith("Interpolated") else 4,
            256,
        )
    if class_name.endswith("BIOT"):
        return (
            {
                "n_outputs": 3,
                "n_times": 256,
                "sfreq": 128.0,
                "embed_dim": 32,
                "num_heads": 4,
                "num_layers": 1,
                "hop_length": 32,
                "max_seq_len": 128,
                "drop_prob": 0.0,
                "att_drop_prob": 0.0,
                "att_layer_drop_prob": 0.0,
            },
            18 if class_name.startswith("Interpolated") else 4,
            256,
        )
    if class_name.endswith("BENDR"):
        return (
            {
                "n_outputs": 3,
                "n_times": 512,
                "encoder_h": 32,
                "contextualizer_hidden": 64,
                "drop_prob": 0.0,
                "layer_drop": 0.0,
                "transformer_layers": 1,
                "transformer_heads": 4,
                "position_encoder_length": 9,
                "enc_width": (3, 2, 2),
                "enc_downsample": (2, 2, 2),
            },
            20 if class_name.startswith("Interpolated") else 4,
            512,
        )
    raise AssertionError(f"Unknown model case: {class_name}")


@pytest.mark.parametrize(
    ("module_name", "class_name", "interpolated"), _FOUNDATION_CORE_MODELS
)
def test_local_foundation_core_strictly_loads_upstream_state_and_matches_output(
    module_name: str,
    class_name: str,
    interpolated: bool,
) -> None:
    upstream_class = resolve_model_class(module_name, class_name, bundled=False)
    legacy_class = resolve_model_class(module_name, class_name, bundled=True)
    kwargs, n_chans, n_times = _base_kwargs(class_name)
    if interpolated:
        kwargs["chs_info"] = upstream_class._TARGET_CHS_INFO
        n_chans = len(upstream_class._TARGET_CHS_INFO)
    else:
        kwargs["n_chans"] = n_chans

    torch.manual_seed(211)
    upstream = upstream_class(**kwargs).eval()
    legacy = legacy_class(**kwargs).eval()

    copy_upstream_weights(upstream, legacy)

    inputs = torch.randn(
        2,
        n_chans,
        n_times,
        generator=torch.Generator().manual_seed(223),
    )
    assert_same_output(upstream, legacy, inputs)


@pytest.mark.parametrize(
    ("module_name", "class_name"),
    (("eegpt", "EEGPT"), ("biot", "BIOT"), ("bendr", "BENDR")),
)
def test_local_foundation_core_supports_finite_backward(
    module_name: str,
    class_name: str,
) -> None:
    model_class = resolve_model_class(module_name, class_name, bundled=True)
    kwargs, n_chans, n_times = _base_kwargs(class_name)
    kwargs["n_chans"] = n_chans
    model = model_class(**kwargs).train()
    inputs = torch.randn(
        2,
        n_chans,
        n_times,
        generator=torch.Generator().manual_seed(227),
    )

    assert_finite_backward(model, inputs)


def test_local_foundation_core_has_no_remote_loader_surface() -> None:
    for module_name in ("eegpt", "biot", "bendr"):
        source = Path(
            importlib.import_module(
                f"XBrainLab.backend.model_base.legacy_braindecode.models.{module_name}"
            ).__file__
        ).read_text(encoding="utf-8")
        for forbidden_surface in (
            "Hugging Face Hub",
            "_hub_mixin_config",
            "from_pretrained",
            "hf_hub_download",
            "huggingface_hub",
            "requests.get",
        ):
            assert forbidden_surface not in source
