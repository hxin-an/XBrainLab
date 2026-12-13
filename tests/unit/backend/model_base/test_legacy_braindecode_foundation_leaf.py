from __future__ import annotations

import numpy as np
import pytest
import torch

from .model_parity import (
    assert_finite_backward,
    assert_offline,
    assert_parity,
)

_FOUNDATION_LEAF_MODELS = (
    ("cbramod", "CBraMod"),
    ("codebrain", "CodeBrain"),
    ("dgcnn", "DGCNN"),
    ("eegdino", "EEGDINO"),
)


def _model_case(class_name: str) -> tuple[dict[str, object], torch.Tensor]:
    generator = torch.Generator().manual_seed(311)
    if class_name == "CBraMod":
        return (
            {
                "n_outputs": 3,
                "n_chans": 4,
                "n_times": 200,
                "patch_size": 200,
                "dim_feedforward": 64,
                "n_layer": 1,
                "nhead": 4,
                "emb_dim": 32,
                "drop_prob": 0.0,
            },
            torch.randn(2, 4, 200, generator=generator),
        )
    if class_name == "CodeBrain":
        return (
            {
                "n_outputs": 3,
                "n_chans": 4,
                "n_times": 128,
                "patch_size": 32,
                "res_channels": 16,
                "skip_channels": 16,
                "out_channels": 16,
                "num_res_layers": 1,
                "drop_prob": 0.0,
                "s4_lmax": 32,
                "s4_d_state": 8,
                "conv_out_chans": 10,
                "conv_groups": 5,
                "proj_kernel_size": 9,
                "proj_padding": 4,
                "proj_refine_kernel": 3,
                "pos_kernel": (3, 3),
                "spectral_dropout": 0.0,
                "mlp_hidden_multiplier": 2,
                "swa_window_size": 1,
                "codebook_size_t": 16,
                "codebook_size_f": 16,
            },
            torch.randn(2, 4, 128, generator=generator),
        )
    if class_name == "DGCNN":
        chs_info = [
            {
                "ch_name": f"C{index}",
                "loc": np.r_[
                    np.array([np.cos(index), np.sin(index), index / 10]),
                    np.zeros(9),
                ],
            }
            for index in range(4)
        ]
        return (
            {
                "n_outputs": 3,
                "chs_info": chs_info,
                "n_times": 16,
                "n_filters": 8,
                "cheb_order": 2,
                "n_neighbors": 2,
                "mlp_dims": (16,),
                "drop_prob": 0.0,
            },
            torch.randn(2, 4, 16, generator=generator),
        )
    if class_name == "EEGDINO":
        return (
            {
                "n_outputs": 3,
                "n_chans": 4,
                "n_times": 128,
                "patch_size": 32,
                "n_layer": 1,
                "nhead": 4,
                "dim_feedforward": 64,
                "n_channel_embeddings": 4,
                "n_global_tokens": 1,
                "global_token_layer": 1,
                "drop_prob": 0.0,
            },
            torch.randn(2, 4, 128, generator=generator),
        )
    raise AssertionError(f"Unknown model case: {class_name}")


@pytest.mark.parametrize(("module_name", "class_name"), _FOUNDATION_LEAF_MODELS)
def test_local_foundation_leaf_strictly_loads_upstream_state_and_matches_output(
    module_name: str,
    class_name: str,
) -> None:
    assert_parity(module_name, class_name, *_model_case(class_name), seed=307)


@pytest.mark.parametrize(("module_name", "class_name"), _FOUNDATION_LEAF_MODELS)
def test_local_foundation_leaf_supports_finite_backward(
    module_name: str,
    class_name: str,
) -> None:
    assert_finite_backward(module_name, class_name, *_model_case(class_name))


def test_local_foundation_leaf_has_no_remote_loader_surface() -> None:
    for name, _ in _FOUNDATION_LEAF_MODELS:
        assert_offline(name)
