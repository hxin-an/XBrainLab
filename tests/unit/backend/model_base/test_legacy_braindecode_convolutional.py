from __future__ import annotations

import pytest

from .model_parity import (
    assert_finite_backward,
    assert_parity,
    four_channel_kwargs,
    inputs_for,
)

_CONVOLUTIONAL_MODELS: dict[tuple[str, str], dict[str, object]] = {
    ("eeginception_mi", "EEGInceptionMI"): {
        "sfreq": 128.0,
        "n_convs": 2,
        "n_filters": 4,
    },
    ("eegitnet", "EEGITNet"): {
        "n_filters_time": 2,
        "kernel_length": 16,
        "pool_kernel": 4,
        "tcn_in_channel": 14,
        "tcn_kernel_size": 4,
        "tcn_padding": 3,
    },
    ("eegtcnet", "EEGTCNet"): {
        "filter_1": 4,
        "depth_multiplier": 1,
        "filters": 4,
        "depth": 1,
        "kern_length": 32,
        "kernel_size": 4,
    },
    ("eegsimpleconv", "EEGSimpleConv"): {
        "sfreq": 128.0,
        "feature_maps": 8,
        "n_convs": 1,
        "resampling_freq": 64,
        "kernel_size": 4,
    },
    ("sparcnet", "SPARCNet"): {
        "block_layers": 2,
        "growth_rate": 4,
        "bottleneck_size": 4,
    },
    ("contrawr", "ContraWR"): {
        "sfreq": 128.0,
        "emb_size": 16,
        "res_channels": [4, 8],
        "steps": 8,
    },
    ("tsinception", "TSception"): {
        "sfreq": 128.0,
        "number_filter_temp": 3,
        "number_filter_spat": 2,
        "hidden_size": 8,
        "pool_size": 4,
    },
    ("syncnet", "SyncNet"): {"num_filters": 1, "filter_width": 20, "pool_size": 20},
    ("sinc_shallow", "SincShallowNet"): {
        "sfreq": 128.0,
        "num_time_filters": 4,
        "time_filter_len": 17,
        "depth_multiplier": 1,
        "pool_size": 16,
        "pool_stride": 8,
    },
    ("sstdpn", "SSTDPN"): {
        "sfreq": 128.0,
        "n_spectral_filters_temporal": 3,
        "n_fused_filters": 8,
        "temporal_conv_kernel_size": 15,
        "mvp_kernel_sizes": [2, 4],
        "spt_attn_global_context_kernel": 64,
    },
}


@pytest.mark.parametrize(("module_name", "class_name"), tuple(_CONVOLUTIONAL_MODELS))
def test_local_convolutional_strictly_loads_upstream_state_and_matches_output(
    module_name: str,
    class_name: str,
) -> None:
    assert_parity(
        module_name,
        class_name,
        four_channel_kwargs(_CONVOLUTIONAL_MODELS[module_name, class_name]),
        inputs_for(103, 2, 4, 256),
        seed=101,
    )


@pytest.mark.parametrize(
    ("module_name", "class_name"),
    (
        ("eeginception_mi", "EEGInceptionMI"),
        ("contrawr", "ContraWR"),
        ("sstdpn", "SSTDPN"),
    ),
)
def test_local_convolutional_representatives_support_finite_backward(
    module_name: str,
    class_name: str,
) -> None:
    assert_finite_backward(
        module_name,
        class_name,
        four_channel_kwargs(_CONVOLUTIONAL_MODELS[module_name, class_name]),
        inputs_for(107, 2, 4, 256),
    )
