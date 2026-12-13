from __future__ import annotations

# pyright: reportArgumentType=false
import numpy as np
import pytest
import torch

from .model_parity import (
    assert_finite_backward,
    assert_offline,
    assert_parity,
)

_SIGNAL_JEPA_MODELS = (
    ("signal_jepa", "SignalJEPA"),
    ("signal_jepa", "InterpolatedSignalJEPA"),
    ("signal_jepa", "SignalJEPA_Contextual"),
    ("signal_jepa", "SignalJEPA_PostLocal"),
    ("signal_jepa", "SignalJEPA_PreLocal"),
)


def _channel_info() -> list[dict[str, object]]:
    return [
        {
            "ch_name": f"C{index}",
            "loc": np.r_[
                np.array([index / 10.0, (index + 1) / 10.0, (index + 2) / 10.0]),
                np.zeros(9),
            ],
        }
        for index in range(4)
    ]


def _signal_jepa_case(class_name: str) -> tuple[dict[str, object], torch.Tensor]:
    generator = torch.Generator().manual_seed(431)
    inputs = torch.randn(2, 4, 64, generator=generator)
    shared: dict[str, object] = {
        "n_chans": 4,
        "n_times": 64,
        "sfreq": 128.0,
        "feature_encoder__conv_layers_spec": ((8, 4, 2), (16, 4, 2)),
        "drop_prob": 0.0,
    }
    if class_name in {
        "SignalJEPA",
        "InterpolatedSignalJEPA",
        "SignalJEPA_Contextual",
    }:
        shared.update(
            {
                "chs_info": _channel_info(),
                "pos_encoder__spat_dim": 6,
                "pos_encoder__time_dim": 10,
                "pos_encoder__sfreq_features": 1.0,
                "transformer__d_model": 16,
                "transformer__num_encoder_layers": 1,
                "transformer__num_decoder_layers": 1,
                "transformer__nhead": 4,
                "channel_embedding": "scratch",
            }
        )
    if class_name not in {"SignalJEPA", "InterpolatedSignalJEPA"}:
        shared.update({"n_outputs": 3, "n_spat_filters": 2})
    return shared, inputs


def _luna_case() -> tuple[dict[str, object], torch.Tensor]:
    return (
        {
            "n_outputs": 3,
            "n_chans": 4,
            "n_times": 80,
            "sfreq": 128.0,
            "chs_info": _channel_info(),
            "patch_size": 40,
            "num_queries": 2,
            "embed_dim": 16,
            "depth": 1,
            "num_heads": 2,
            "mlp_ratio": 2.0,
            "drop_path": 0.0,
            "drop_prob_chan": 0.0,
            "attn_drop": 0.0,
        },
        torch.randn(2, 4, 80, generator=torch.Generator().manual_seed(433)),
    )


@pytest.mark.parametrize(("module_name", "class_name"), _SIGNAL_JEPA_MODELS)
def test_local_signal_jepa_strictly_loads_upstream_state_and_matches_output(
    module_name: str,
    class_name: str,
) -> None:
    assert_parity(module_name, class_name, *_signal_jepa_case(class_name), seed=421)


def test_local_luna_strictly_loads_upstream_state_and_matches_output() -> None:
    assert_parity("luna", "LUNA", *_luna_case(), seed=423)


@pytest.mark.parametrize(
    ("module_name", "class_name"),
    (("signal_jepa", "SignalJEPA"), ("luna", "LUNA")),
)
def test_local_signal_jepa_luna_supports_finite_backward(
    module_name: str,
    class_name: str,
) -> None:
    case = _signal_jepa_case(class_name) if class_name == "SignalJEPA" else _luna_case()
    assert_finite_backward(module_name, class_name, *case)


def test_local_signal_jepa_luna_has_no_remote_loader_surface() -> None:
    for name in ("signal_jepa", "luna"):
        assert_offline(name)
