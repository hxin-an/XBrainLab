from __future__ import annotations

# pyright: reportArgumentType=false
import importlib

import pytest
import torch
from torch import nn

from XBrainLab.backend.model_base.legacy_braindecode.models import reve

from .model_parity import (
    assert_finite_backward,
    assert_offline,
    assert_parity,
)


class _OfflinePositionBank(nn.Module):
    """Replace the upstream download seam while comparing model math."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__()


def _model_case() -> tuple[dict[str, object], torch.Tensor, torch.Tensor]:
    generator = torch.Generator().manual_seed(443)
    return (
        {
            "n_outputs": 3,
            "n_chans": 4,
            "n_times": 64,
            "sfreq": 128.0,
            "embed_dim": 16,
            "depth": 1,
            "heads": 2,
            "head_dim": 8,
            "mlp_dim_ratio": 2.0,
            "use_geglu": True,
            "freqs": 2,
            "patch_size": 16,
            "patch_overlap": 0,
            "attention_pooling": True,
        },
        torch.randn(2, 4, 64, generator=generator),
        torch.rand(2, 4, 3, generator=generator),
    )


def test_local_reve_strictly_loads_upstream_state_and_matches_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        importlib.import_module("braindecode.models.reve"),
        "RevePositionBank",
        _OfflinePositionBank,
    )
    kwargs, inputs, positions = _model_case()
    assert_parity("reve", "REVE", kwargs, inputs, seed=439, pos=positions)


def test_local_reve_supports_finite_backward() -> None:
    kwargs, inputs, positions = _model_case()
    assert_finite_backward("reve", "REVE", kwargs, inputs, pos=positions)


def test_local_reve_channel_name_lookup_fails_closed_without_local_positions() -> None:
    kwargs, _, _ = _model_case()
    kwargs["chs_info"] = [{"ch_name": "C3"}, {"ch_name": "C4"}]
    kwargs["n_chans"] = 2

    with pytest.raises(RuntimeError, match="explicit channel positions"):
        reve.REVE(**kwargs)


def test_local_reve_has_no_remote_or_cache_loader_surface() -> None:
    assert_offline(
        "reve",
        "requests",
        "os.makedirs",
        "json.load",
        "json.dump",
        "download",
        "FourierEmb",
    )
