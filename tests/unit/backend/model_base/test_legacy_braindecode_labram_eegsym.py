from __future__ import annotations

import pytest
import torch

from .model_parity import (
    assert_finite_backward,
    assert_offline,
    assert_parity,
    resolve_model_class,
)

_LABRAM_EEGSYM_MODELS = (
    ("labram", "Labram", False),
    ("labram", "InterpolatedLaBraM", True),
    ("eegsym", "EEGSym", False),
)


def _model_case(
    class_name: str,
    upstream_class: type,
) -> tuple[dict[str, object], torch.Tensor]:
    generator = torch.Generator().manual_seed(419)
    if class_name in {"Labram", "InterpolatedLaBraM"}:
        kwargs: dict[str, object] = {
            "n_times": 200,
            "n_outputs": 3,
            "patch_size": 200,
            "embed_dim": 32,
            "conv_out_channels": 4,
            "num_layers": 1,
            "num_heads": 4,
            "mlp_ratio": 2.0,
            "drop_prob": 0.0,
            "attn_drop_prob": 0.0,
            "drop_path_prob": 0.0,
        }
        if class_name == "InterpolatedLaBraM":
            kwargs["chs_info"] = upstream_class._TARGET_CHS_INFO
            n_chans = len(upstream_class._TARGET_CHS_INFO)
        else:
            n_chans = 128
            kwargs["n_chans"] = n_chans
        return kwargs, torch.randn(2, n_chans, 200, generator=generator)
    if class_name == "EEGSym":
        names = ["C3", "C4", "F3", "F4", "CZ", "FZ"]
        return (
            {
                "chs_info": [{"ch_name": name} for name in names],
                "n_outputs": 3,
                "n_times": 256,
                "sfreq": 128.0,
                "filters_per_branch": 8,
                "scales_time": (64, 32, 16),
                "drop_prob": 0.0,
                "spatial_resnet_repetitions": 1,
                "left_right_chs": [("C3", "C4"), ("F3", "F4")],
                "middle_chs": ["CZ", "FZ"],
            },
            torch.randn(2, 6, 256, generator=generator),
        )
    raise AssertionError(f"Unknown model case: {class_name}")


@pytest.mark.parametrize(
    ("module_name", "class_name", "interpolated"), _LABRAM_EEGSYM_MODELS
)
def test_local_labram_eegsym_strictly_loads_upstream_state_and_matches_output(
    module_name: str,
    class_name: str,
    interpolated: bool,
) -> None:
    del interpolated
    upstream_class = resolve_model_class(module_name, class_name, bundled=False)
    assert_parity(
        module_name, class_name, *_model_case(class_name, upstream_class), seed=401
    )


@pytest.mark.parametrize(
    ("module_name", "class_name"), (("labram", "Labram"), ("eegsym", "EEGSym"))
)
def test_local_labram_eegsym_supports_finite_backward(
    module_name: str, class_name: str
) -> None:
    upstream_class = resolve_model_class(module_name, class_name, bundled=False)
    assert_finite_backward(
        module_name, class_name, *_model_case(class_name, upstream_class)
    )


def test_local_labram_eegsym_has_no_remote_loader_surface() -> None:
    for name in ("labram", "eegsym"):
        assert_offline(name)
