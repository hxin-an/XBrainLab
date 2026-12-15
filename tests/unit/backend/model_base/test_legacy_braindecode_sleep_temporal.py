from __future__ import annotations

from copy import deepcopy

import pytest

from .model_parity import (
    assert_finite_backward,
    assert_parity,
    inputs_for,
)

_SLEEP_STAGER_INPUTS = {"n_chans": 4, "n_outputs": 3, "n_times": 3000, "sfreq": 100.0}
_SLEEP_TEMPORAL_MODELS = {
    ("tcn", "BDTCN"): (
        {"n_chans": 4, "n_outputs": 3, "n_blocks": 2, "n_filters": 8},
        (2, 4, 512),
    ),
    ("deepsleepnet", "DeepSleepNet"): (
        {
            "n_chans": 2,
            "n_outputs": 3,
            "n_times": 1000,
            "bilstm_hidden_size": 8,
            "bilstm_num_layers": 1,
            "small_n_filters_1": 4,
            "small_n_filters_2": 8,
            "large_n_filters_1": 4,
            "large_n_filters_2": 8,
        },
        (2, 2, 1000),
    ),
    ("sleep_stager_blanco_2020", "SleepStagerBlanco2020"): (
        _SLEEP_STAGER_INPUTS | {"n_conv_chans": 4},
        (2, 4, 3000),
    ),
    ("sleep_stager_chambon_2018", "SleepStagerChambon2018"): (
        _SLEEP_STAGER_INPUTS | {"n_conv_chs": 4},
        (2, 4, 3000),
    ),
    ("attn_sleep", "AttnSleep"): (
        {
            "n_outputs": 3,
            "n_times": 3000,
            "sfreq": 100.0,
            "chs_info": [{"ch_name": "C1", "kind": "eeg"}],
            "n_tce": 1,
        },
        (2, 1, 3000),
    ),
    ("tidnet", "TIDNet"): (
        {
            "n_chans": 4,
            "n_outputs": 3,
            "n_times": 512,
            "s_growth": 8,
            "t_filters": 8,
            "temp_layers": 1,
            "spat_layers": 1,
            "pooling": 8,
        },
        (2, 4, 512),
    ),
    ("usleep", "USleep"): (
        {
            "n_chans": 2,
            "n_outputs": 3,
            "n_times": 3000,
            "sfreq": 100.0,
            "depth": 5,
            "n_time_filters": 3,
            "complexity_factor": 0.5,
        },
        (2, 2, 3000),
    ),
}


@pytest.mark.parametrize(("module_name", "class_name"), tuple(_SLEEP_TEMPORAL_MODELS))
def test_local_sleep_temporal_strictly_loads_upstream_state_and_matches_output(
    module_name: str,
    class_name: str,
) -> None:
    kwargs, shape = deepcopy(_SLEEP_TEMPORAL_MODELS[module_name, class_name])
    assert_parity(module_name, class_name, kwargs, inputs_for(73, *shape), seed=71)


@pytest.mark.parametrize(
    ("module_name", "class_name"),
    (("tcn", "BDTCN"), ("deepsleepnet", "DeepSleepNet")),
)
def test_local_sleep_temporal_representatives_support_finite_backward(
    module_name: str,
    class_name: str,
) -> None:
    kwargs, shape = deepcopy(_SLEEP_TEMPORAL_MODELS[module_name, class_name])
    assert_finite_backward(
        module_name, class_name, kwargs, inputs_for(79, *shape), all_parameters=True
    )
