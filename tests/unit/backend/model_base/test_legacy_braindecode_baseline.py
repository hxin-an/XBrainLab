from __future__ import annotations

import subprocess
import sys

import pytest

from .model_parity import (
    assert_finite_backward,
    assert_parity,
    inputs_for,
)

_BASELINE_MODELS = (
    ("eegnet", "EEGNet"),
    ("deep4", "Deep4Net"),
    ("shallow_fbcsp", "ShallowFBCSPNet"),
    ("sccnet", "SCCNet"),
    ("eeginception_erp", "EEGInceptionERP"),
    ("eegnex", "EEGNeX"),
)


def _model_kwargs(class_name: str) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "n_chans": 22,
        "n_outputs": 4,
        "n_times": 301,
        "sfreq": 160.0,
    }
    if class_name == "SCCNet":
        kwargs["input_window_seconds"] = 301 / 160
    return kwargs


def test_local_baseline_import_does_not_load_installed_braindecode() -> None:
    process = subprocess.run(  # noqa: S603 - current interpreter, fixed test code
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from XBrainLab.backend.model_base.legacy_braindecode.models.eegnet "
                "import EEGNet; "
                "assert EEGNet; "
                "assert not any(name == 'braindecode' or "
                "name.startswith('braindecode.') for name in sys.modules); "
                "prefix = 'XBrainLab.backend.model_base.legacy_braindecode.models.'; "
                "assert not any(prefix + name in sys.modules "
                "for name in ('labram', 'reve', 'signal_jepa'))"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert process.returncode == 0, process.stderr


@pytest.mark.parametrize(("module_name", "class_name"), _BASELINE_MODELS)
def test_local_baseline_strictly_loads_upstream_state_and_matches_output(
    module_name: str,
    class_name: str,
) -> None:
    assert_parity(
        module_name,
        class_name,
        _model_kwargs(class_name),
        inputs_for(41, 2, 22, 301),
        seed=23,
    )


@pytest.mark.parametrize(
    ("module_name", "class_name"), (("eegnet", "EEGNet"), ("eegnex", "EEGNeX"))
)
def test_local_baseline_representatives_support_finite_backward(
    module_name: str,
    class_name: str,
) -> None:
    assert_finite_backward(
        module_name,
        class_name,
        _model_kwargs(class_name),
        inputs_for(53, 2, 22, 301),
        all_parameters=True,
    )
