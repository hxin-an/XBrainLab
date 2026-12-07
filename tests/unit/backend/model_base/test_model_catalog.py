from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import matplotlib
import pytest
import torch

from XBrainLab.backend import model_base
from XBrainLab.backend.model_base import model_catalog
from XBrainLab.backend.model_base.model_catalog import (
    BRAINCDECODE_SOURCE_REVISION,
    BRAINDECODE_MODEL_IDS,
    DEFAULT_MODEL_ID,
    LEGACY_BRAINCDECODE_SOURCE_REVISION,
    BraindecodeProviderStatus,
    braindecode_provider_status,
    discover_braindecode_model_specs,
    discover_legacy_braindecode_model_specs,
    discover_model_specs,
    get_model_spec,
)

_BASELINE_FORWARD_MODEL_IDS = (
    "braindecode.eegnet",
    "braindecode.shallowfbcspnet",
    "braindecode.deep4net",
    "braindecode.eegconformer",
    "braindecode.atcnet",
    "braindecode.eeginceptionerp",
    "braindecode.sccnet",
    "braindecode.eegnex",
    "braindecode.eegitnet",
    "braindecode.ctnet",
)


def _healthy_provider() -> BraindecodeProviderStatus:
    return BraindecodeProviderStatus(
        available=True,
        installed_version="1.6.1",
        reason="",
        checked=True,
    )


def _missing_provider() -> BraindecodeProviderStatus:
    return BraindecodeProviderStatus(
        available=False,
        installed_version=None,
        reason="braindecode==1.6.1 is not installed.",
        checked=True,
    )


def _signal_context(
    *,
    channels: int = 22,
    samples: int = 256,
    sfreq: float = 128.0,
    finite_positions: bool = True,
    channel_names: list[str] | None = None,
) -> dict[str, Any]:
    names = channel_names or [f"EEG {index:03d}" for index in range(channels)]
    return {
        "n_classes": 4,
        "channels": channels,
        "samples": samples,
        "sfreq": sfreq,
        "chs_info": [
            {
                "ch_name": name,
                "loc": [
                    *(
                        [0.01 + index * 0.001, 0.02, 0.03]
                        if finite_positions
                        else [float("nan")] * 3
                    ),
                    0.0,
                    0.0,
                    0.0,
                ],
            }
            for index, name in enumerate(names)
        ],
    }


def test_catalog_exposes_complete_upstream_and_xbrainlab_models() -> None:
    specs = discover_model_specs(model_base, provider_status=_healthy_provider())

    assert [spec.model_id for spec in specs[:61]] == [
        spec.model_id
        for spec in discover_braindecode_model_specs(
            provider_status=_healthy_provider()
        )
    ]
    assert set(BRAINDECODE_MODEL_IDS).issubset({spec.model_id for spec in specs[:61]})
    assert DEFAULT_MODEL_ID == "braindecode.eegnet"
    assert {spec.display_name for spec in specs} >= {
        "EEGNet (Braindecode)",
        "ShallowFBCSPNet (Braindecode)",
        "Deep4Net (Braindecode)",
        "EEGConformer (Braindecode)",
        "ATCNet (Braindecode)",
        "EEGInceptionERP (Braindecode)",
        "SCCNet (Braindecode)",
        "EEGNeX (Braindecode)",
        "EEGITNet (Braindecode)",
        "CTNet (Braindecode)",
        "EEGNet (XBrainLab)",
        "ShallowConvNet (XBrainLab)",
        "SCCNet (XBrainLab)",
    }
    assert all(
        spec.source_revision == BRAINCDECODE_SOURCE_REVISION for spec in specs[:61]
    )
    assert all(spec.provider == "braindecode" for spec in specs[:61])


@pytest.mark.parametrize("name", ["xbrainlab.eegnet", "EEGNet", "EEGNet (XBrainLab)"])
def test_local_model_resolution_is_independent_of_upstream_import(name, monkeypatch):
    def broken_provider():
        raise AssertionError("The local EEGNet must work without loading Braindecode")

    monkeypatch.setattr(model_catalog, "braindecode_provider_status", broken_provider)
    assert model_catalog.get_model_spec(name).model_id == "xbrainlab.eegnet"


def test_missing_upstream_projects_distinct_legacy_recovery_ids() -> None:
    specs = discover_model_specs(model_base, provider_status=_missing_provider())
    legacy_specs = [spec for spec in specs if spec.provider == "legacy-braindecode"]

    assert len(legacy_specs) == 57
    assert all(spec.model_id.startswith("legacy.braindecode.") for spec in legacy_specs)
    assert all(
        spec.source_revision == LEGACY_BRAINCDECODE_SOURCE_REVISION
        for spec in legacy_specs
    )
    assert not any(spec.model_id.startswith("braindecode.") for spec in specs)
    assert not any(spec.aliases == ("EEGMiner",) for spec in legacy_specs)


def test_healthy_upstream_hides_legacy_recovery_catalog() -> None:
    specs = discover_model_specs(model_base, provider_status=_healthy_provider())

    assert not any(spec.model_id.startswith("legacy.braindecode.") for spec in specs)


def test_explicit_legacy_id_remains_resolvable_while_upstream_is_healthy() -> None:
    spec = get_model_spec(
        "legacy.braindecode.eegnet",
        provider_status=_healthy_provider(),
    )

    assert spec.model_id == "legacy.braindecode.eegnet"
    assert spec.provider == "legacy-braindecode"


def test_unavailable_provider_does_not_resolve_bare_name_to_legacy() -> None:
    with pytest.raises(ValueError, match="Unknown model architecture"):
        get_model_spec("ATCNet", provider_status=_missing_provider())


def test_unavailable_provider_preserves_historical_local_bare_name() -> None:
    spec = get_model_spec("EEGNet", provider_status=_missing_provider())

    assert spec.model_id == "xbrainlab.eegnet"


def test_legacy_catalog_contains_only_reviewed_permissive_source() -> None:
    specs = discover_legacy_braindecode_model_specs()

    assert len(specs) == 57
    assert all(spec.legacy_copy_allowed for spec in specs)
    assert all(spec.aliases == () for spec in specs)


def test_complete_braindecode_inventory_has_61_pinned_contracts() -> None:
    specs = discover_braindecode_model_specs()

    assert len(specs) == 61
    assert len({spec.model_id for spec in specs}) == 61
    assert all(spec.model_id.startswith("braindecode.") for spec in specs)
    assert all(spec.source_revision == BRAINCDECODE_SOURCE_REVISION for spec in specs)
    assert all(spec.provider == "braindecode" for spec in specs)


def test_complete_inventory_matches_upstream_constructor_contract() -> None:
    from braindecode.models.util import models_mandatory_parameters

    specs = discover_braindecode_model_specs()
    actual = [(spec.aliases[0], spec.required_inputs) for spec in specs]
    expected = [
        (class_name, tuple(required_inputs))
        for class_name, required_inputs, _example_kwargs in models_mandatory_parameters
    ]

    assert actual == expected


def test_verified_permissive_source_is_eligible_for_legacy_copy() -> None:
    specs = {spec.model_id: spec for spec in discover_braindecode_model_specs()}

    eegnet = specs["braindecode.eegnet"]
    assert eegnet.license_id == "BSD-3-Clause"
    assert eegnet.legacy_copy_allowed is True
    assert eegnet.legacy_unavailable_reason == ""


def test_catalog_surfaces_restricted_and_non_classification_models_as_unavailable() -> (
    None
):
    specs = {spec.model_id: spec for spec in discover_braindecode_model_specs()}

    restricted = specs["braindecode.eegminer"]
    assert restricted.available is False
    assert restricted.license_id == "CC-BY-NC-4.0"
    assert "license" in restricted.unavailable_reason.casefold()

    representation = specs["braindecode.signaljepa"]
    assert representation.available is False
    assert representation.task == "representation"
    assert "classification" in representation.unavailable_reason.casefold()


def test_braindecode_provider_status_requires_exact_pinned_version(monkeypatch) -> None:
    monkeypatch.setattr(
        model_catalog.importlib.util, "find_spec", lambda _name: object()
    )
    monkeypatch.setattr(
        model_catalog.importlib.metadata, "version", lambda _name: "1.6.2"
    )

    status = braindecode_provider_status()

    assert status.available is False
    assert status.installed_version == "1.6.2"
    assert BRAINCDECODE_SOURCE_REVISION in status.reason


def test_braindecode_provider_status_rejects_import_failure(monkeypatch) -> None:
    monkeypatch.setattr(
        model_catalog.importlib.util, "find_spec", lambda _name: object()
    )
    monkeypatch.setattr(
        model_catalog.importlib.metadata, "version", lambda _name: "1.6.1"
    )

    def fail_import(_name: str):
        raise ImportError("missing transitive dependency")

    monkeypatch.setattr(model_catalog.importlib, "import_module", fail_import)

    status = braindecode_provider_status()

    assert status.available is False
    assert status.installed_version == "1.6.1"
    assert "ImportError" in status.reason


def test_braindecode_provider_preflight_contains_matplotlib_style_changes(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        model_catalog.importlib.util, "find_spec", lambda _name: object()
    )
    monkeypatch.setattr(
        model_catalog.importlib.metadata, "version", lambda _name: "1.6.1"
    )
    original_import_module = model_catalog.importlib.import_module
    original_font_size = matplotlib.rcParams["font.size"]

    def import_module(name: str):
        if name == "braindecode.models.eegnet":
            matplotlib.rcParams["font.size"] = float(original_font_size) + 7.0
            return SimpleNamespace(EEGNet=object())
        return original_import_module(name)

    monkeypatch.setattr(model_catalog.importlib, "import_module", import_module)

    status = braindecode_provider_status()

    assert status.available is True
    assert matplotlib.rcParams["font.size"] == original_font_size


def test_broken_provider_disables_visible_upstream_projection(monkeypatch) -> None:
    monkeypatch.setattr(
        model_catalog.importlib.util, "find_spec", lambda _name: object()
    )
    monkeypatch.setattr(
        model_catalog.importlib.metadata, "version", lambda _name: "1.6.1"
    )

    def fail_import(_name: str):
        raise ImportError("missing transitive dependency")

    monkeypatch.setattr(model_catalog.importlib, "import_module", fail_import)

    status = braindecode_provider_status()
    specs = discover_braindecode_model_specs(provider_status=status)

    assert specs
    assert all(spec.available is False for spec in specs)
    assert all(
        "provider could not be loaded" in spec.unavailable_reason for spec in specs
    )


def test_checked_provider_enables_only_eligible_projection() -> None:
    specs = discover_braindecode_model_specs(
        provider_status=BraindecodeProviderStatus(
            available=True,
            installed_version="1.6.1",
            reason="",
            checked=True,
        )
    )

    assert next(
        spec for spec in specs if spec.model_id == "braindecode.eegnet"
    ).available
    assert not next(
        spec for spec in specs if spec.model_id == "braindecode.eegminer"
    ).available


def test_unchecked_provider_cannot_enable_projection_without_reason() -> None:
    specs = discover_braindecode_model_specs(
        provider_status=BraindecodeProviderStatus(
            available=True,
            installed_version="1.6.1",
            reason="",
            checked=False,
        )
    )

    eegnet = next(spec for spec in specs if spec.model_id == "braindecode.eegnet")
    assert eegnet.available is False
    assert "not been checked" in eegnet.unavailable_reason


def test_catalog_import_does_not_eagerly_import_braindecode_models() -> None:
    process = subprocess.run(  # noqa: S603 - current interpreter, fixed test code
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import XBrainLab.backend.model_base.model_catalog; "
                "assert 'braindecode.models' not in sys.modules"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert process.returncode == 0, process.stderr


def test_catalog_discovery_does_not_import_braindecode_models_barrel() -> None:
    process = subprocess.run(  # noqa: S603 - current interpreter, fixed test code
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from XBrainLab.backend import model_base; "
                "from XBrainLab.backend.model_base.model_catalog import "
                "discover_model_specs; "
                "discover_model_specs(model_base); "
                "assert 'braindecode.models' not in sys.modules"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert process.returncode == 0, process.stderr


@pytest.mark.parametrize(
    ("model_id", "signal_context", "reason"),
    [
        (
            "braindecode.interpolatedeegpt",
            _signal_context(finite_positions=False),
            "electrode positions",
        ),
        (
            "braindecode.dgcnn",
            _signal_context(finite_positions=False),
            "electrode positions",
        ),
        (
            "braindecode.signaljepa_contextual",
            _signal_context(finite_positions=False),
            "electrode positions",
        ),
        (
            "braindecode.sleepstagerblanco2020",
            _signal_context(samples=449),
            "450 samples",
        ),
        (
            "braindecode.attnsleep",
            _signal_context(channels=2, samples=3_000, sfreq=100.0),
            "single-channel",
        ),
        (
            "braindecode.labram",
            _signal_context(channels=128, samples=400),
            "canonical 128-channel order",
        ),
        (
            "braindecode.interpolatedlabram",
            _signal_context(samples=256),
            "divisible by 200",
        ),
        (
            "braindecode.luna",
            _signal_context(samples=256),
            "divisible by 40",
        ),
        (
            "braindecode.cbramod",
            _signal_context(samples=256),
            "divisible by 200",
        ),
        (
            "braindecode.eegdino",
            _signal_context(channels=22),
            "at most 19 channels",
        ),
    ],
)
def test_dataset_context_disables_incompatible_model_before_construction(
    model_id: str,
    signal_context: dict[str, Any],
    reason: str,
) -> None:
    specs = {
        spec.model_id: spec
        for spec in discover_braindecode_model_specs(
            provider_status=_healthy_provider(),
            signal_context=signal_context,
        )
    }

    assert specs[model_id].available is False
    assert reason in specs[model_id].unavailable_reason


def test_dataset_context_keeps_compatible_specialized_models_available() -> None:
    from XBrainLab.backend.model_base.legacy_braindecode.models.labram import (
        LABRAM_CHANNEL_ORDER,
    )

    cases = {
        "braindecode.interpolatedeegpt": _signal_context(),
        "braindecode.dgcnn": _signal_context(),
        "braindecode.signaljepa_contextual": _signal_context(),
        "braindecode.sleepstagerblanco2020": _signal_context(samples=450),
        "braindecode.attnsleep": _signal_context(
            channels=1,
            samples=3_000,
            sfreq=100.0,
        ),
        "braindecode.labram": _signal_context(
            channels=128,
            samples=400,
            channel_names=list(LABRAM_CHANNEL_ORDER),
        ),
        "braindecode.interpolatedlabram": _signal_context(samples=400),
        "braindecode.luna": _signal_context(samples=280),
        "braindecode.cbramod": _signal_context(samples=400),
        "braindecode.eegdino": _signal_context(channels=19),
    }

    for model_id, signal_context in cases.items():
        spec = get_model_spec(
            model_id,
            provider_status=_healthy_provider(),
            signal_context=signal_context,
        )
        assert spec.available, (model_id, spec.unavailable_reason)


def test_legacy_recovery_uses_the_same_dataset_compatibility_projection() -> None:
    specs = {
        spec.model_id: spec
        for spec in discover_legacy_braindecode_model_specs(
            signal_context=_signal_context(samples=256),
        )
    }

    blocked = specs["legacy.braindecode.cbramod"]
    assert blocked.available is False
    assert "divisible by 200" in blocked.unavailable_reason


def test_attnsleep_adapter_uses_documented_125_hz_embedding_size(monkeypatch) -> None:
    spec = get_model_spec(
        "braindecode.attnsleep",
        provider_status=_healthy_provider(),
        signal_context=_signal_context(channels=1, samples=3_750, sfreq=125.0),
    )
    original_import_module = model_catalog.importlib.import_module

    def import_module(name: str):
        if name == "braindecode.models.attn_sleep":
            return SimpleNamespace(AttnSleep=lambda **kwargs: kwargs)
        return original_import_module(name)

    monkeypatch.setattr(model_catalog.importlib, "import_module", import_module)

    built = spec.factory(
        n_classes=5,
        channels=1,
        samples=3_750,
        sfreq=125.0,
        chs_info=_signal_context(
            channels=1,
            samples=3_750,
            sfreq=125.0,
        )["chs_info"],
    )

    assert built["d_model"] == 100


def test_dataset_projection_does_not_import_braindecode_models_barrel() -> None:
    process = subprocess.run(  # noqa: S603 - current interpreter, fixed test code
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from XBrainLab.backend.model_base.model_catalog import "
                "BraindecodeProviderStatus, discover_braindecode_model_specs; "
                "discover_braindecode_model_specs("
                "provider_status=BraindecodeProviderStatus("
                "available=True, installed_version='1.6.1', reason='', checked=True), "
                "signal_context={'channels': 22, 'samples': 256, 'sfreq': 128.0, "
                "'chs_info': []}); "
                "assert 'braindecode.models' not in sys.modules"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert process.returncode == 0, process.stderr


def test_braindecode_factory_contains_third_party_matplotlib_style_changes(
    monkeypatch,
) -> None:
    spec = get_model_spec("braindecode.eegnet")
    original_import_module = model_catalog.importlib.import_module
    original_font_size = matplotlib.rcParams["font.size"]

    def import_module(name: str):
        if name == "braindecode.models.eegnet":
            matplotlib.rcParams["font.size"] = float(original_font_size) + 7.0
            return SimpleNamespace(EEGNet=lambda **kwargs: kwargs)
        return original_import_module(name)

    monkeypatch.setattr(model_catalog.importlib, "import_module", import_module)

    built = spec.factory(
        n_classes=2,
        channels=4,
        samples=128,
        sfreq=128.0,
        chs_info=[{"ch_name": "C3"}],
    )

    assert built["n_outputs"] == 2
    assert "chs_info" not in built
    assert matplotlib.rcParams["font.size"] == original_font_size


def test_factory_passes_only_declared_signal_context(monkeypatch) -> None:
    spec = get_model_spec(
        "braindecode.interpolatedeegpt",
        provider_status=_healthy_provider(),
    )
    original_import_module = model_catalog.importlib.import_module

    def import_module(name: str):
        if name == "braindecode.models.eegpt":
            return SimpleNamespace(InterpolatedEEGPT=lambda **kwargs: kwargs)
        return original_import_module(name)

    monkeypatch.setattr(model_catalog.importlib, "import_module", import_module)
    chs_info = [{"ch_name": "C3"}, {"ch_name": "C4"}]

    built = spec.factory(
        n_classes=2,
        channels=2,
        samples=128,
        sfreq=128.0,
        chs_info=chs_info,
    )

    assert built == {"n_outputs": 2, "n_times": 128, "chs_info": chs_info}


def test_factory_passes_local_steegformer_channel_mapping(monkeypatch) -> None:
    spec = get_model_spec(
        "braindecode.steegformer",
        provider_status=_healthy_provider(),
    )
    original_import_module = model_catalog.importlib.import_module

    def import_module(name: str):
        if name == "braindecode.models.steegformer":
            return SimpleNamespace(STEEGFormer=lambda **kwargs: kwargs)
        return original_import_module(name)

    monkeypatch.setattr(model_catalog.importlib, "import_module", import_module)
    chs_info = [{"ch_name": "C3"}, {"ch_name": "C4"}]

    built = spec.factory(
        n_classes=2,
        channels=2,
        samples=128,
        sfreq=128.0,
        chs_info=chs_info,
    )

    assert built == {
        "n_chans": 2,
        "n_outputs": 2,
        "n_times": 128,
        "chan_pos_idx": [0, 1],
    }


@pytest.mark.parametrize("model_id", _BASELINE_FORWARD_MODEL_IDS)
def test_curated_braindecode_model_builds_for_standard_eeg_input(model_id: str) -> None:
    spec = get_model_spec(model_id)
    model = spec.factory(
        n_classes=4,
        channels=22,
        samples=301,
        sfreq=250.0,
        **spec.default_parameters(),
    )

    with torch.no_grad():
        output = model(torch.randn(2, 22, 301))

    assert tuple(output.shape) == (2, 4)


def test_required_dimensions_are_not_exposed_as_editable_parameters() -> None:
    spec = get_model_spec("braindecode.eegnet")

    assert {parameter.key for parameter in spec.parameters}.isdisjoint(
        {"n_outputs", "n_chans", "n_times", "sfreq"},
    )
    assert spec.default_parameters()["F1"] == 8
