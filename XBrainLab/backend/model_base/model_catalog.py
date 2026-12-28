"""Curated EEG model catalog shared by UI and command clients.

Braindecode is imported only when a selected model is instantiated. Keeping the
catalog metadata lightweight prevents the Dataset and Training panels from paying
the model-library import cost during application startup.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import importlib.util
import inspect
import math
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from threading import RLock
from types import MethodType, ModuleType
from typing import Any

import torch

from XBrainLab.backend.model_base.braindecode_catalog import (
    BRAINCDECODE_CATALOG_ENTRIES,
    BRAINCDECODE_SOURCE_REVISION,
    BraindecodeCatalogEntry,
)
from XBrainLab.backend.model_requirements import braindecode_minimum_samples

BRAINDECODE_MODEL_IDS = (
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
DEFAULT_MODEL_ID = "braindecode.eegnet"

ModelFactory = Callable[..., Any]
_BRAINCDECODE_MATPLOTLIB_STYLE_LOCK = RLock()
LEGACY_BRAINCDECODE_PROVIDER = "legacy-braindecode"
LEGACY_BRAINCDECODE_SOURCE_REVISION = (
    f"{BRAINCDECODE_SOURCE_REVISION}+xbrainlab-reviewed"
)
_POSITION_REQUIRED_MODELS = frozenset(
    {
        "DGCNN",
        "InterpolatedBENDR",
        "InterpolatedBIOT",
        "InterpolatedEEGPT",
        "InterpolatedLaBraM",
        "SignalJEPA_Contextual",
    }
)
_LABRAM_CHANNEL_ORDER_SHA256 = (
    "4b10c66b7efa84bc3f4d30a6807db4e"  # pragma: allowlist secret
    "1eedb2ef348866a04fb3fcf0274264c70"  # pragma: allowlist secret
)


@dataclass(frozen=True, slots=True)
class ModelParameter:
    """One curated, user-editable model parameter."""

    key: str
    label: str
    default: Any
    tooltip: str


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """Stable product identity and construction contract for one EEG model."""

    model_id: str
    display_name: str
    source: str
    factory: ModelFactory
    parameters: tuple[ModelParameter, ...] = ()
    provider: str = "xbrainlab"
    source_revision: str = "xbrainlab"
    family: str = "Local"
    task: str = "classification"
    aliases: tuple[str, ...] = ()
    license_id: str = "XBrainLab"
    required_inputs: tuple[str, ...] = ()
    available: bool = True
    unavailable_reason: str = ""
    legacy_copy_allowed: bool = False
    legacy_unavailable_reason: str = ""

    def default_parameters(self) -> dict[str, Any]:
        return {parameter.key: parameter.default for parameter in self.parameters}


@dataclass(frozen=True, slots=True)
class BraindecodeProviderStatus:
    """Availability of the one pinned upstream Braindecode provider."""

    available: bool
    installed_version: str | None
    reason: str
    checked: bool


_DROPOUT_HALF = ModelParameter("drop_prob", "Dropout", 0.5, "Dropout probability.")
_DEPTH_MULTIPLIER = ModelParameter(
    "depth_multiplier",
    "Depth multiplier",
    2,
    "Depthwise convolution multiplier.",
)

_BRAINCDECODE_PARAMETERS: dict[str, tuple[ModelParameter, ...]] = {
    "EEGNet": (
        ModelParameter("F1", "Temporal filters", 8, "Number of temporal filters."),
        ModelParameter(
            "D", "Depth multiplier", 2, "Spatial filters per temporal filter."
        ),
        ModelParameter(
            "F2",
            "Pointwise filters",
            None,
            "Pointwise filters; None derives F1 x D.",
        ),
        ModelParameter(
            "kernel_length",
            "Temporal kernel",
            64,
            "Temporal kernel length in samples.",
        ),
        ModelParameter("drop_prob", "Dropout", 0.25, "Dropout probability."),
    ),
    "ShallowFBCSPNet": (
        ModelParameter(
            "n_filters_time", "Temporal filters", 40, "Number of temporal filters."
        ),
        ModelParameter(
            "filter_time_length",
            "Temporal kernel",
            25,
            "Temporal kernel length in samples.",
        ),
        ModelParameter(
            "n_filters_spat", "Spatial filters", 40, "Number of spatial filters."
        ),
        ModelParameter(
            "pool_time_length", "Pooling window", 75, "Pooling window in samples."
        ),
        ModelParameter(
            "pool_time_stride", "Pooling stride", 15, "Pooling stride in samples."
        ),
        _DROPOUT_HALF,
    ),
    "Deep4Net": (
        ModelParameter(
            "n_filters_time", "Temporal filters", 25, "First temporal-filter count."
        ),
        ModelParameter(
            "filter_time_length",
            "Temporal kernel",
            10,
            "First temporal kernel in samples.",
        ),
        ModelParameter(
            "n_filters_spat", "Spatial filters", 25, "First spatial-filter count."
        ),
        _DROPOUT_HALF,
    ),
    "EEGConformer": (
        ModelParameter(
            "n_filters_time",
            "Temporal filters",
            40,
            "Convolutional temporal-filter count.",
        ),
        ModelParameter(
            "num_layers",
            "Transformer layers",
            6,
            "Number of transformer encoder layers.",
        ),
        ModelParameter(
            "num_heads", "Attention heads", 10, "Number of attention heads."
        ),
        ModelParameter(
            "drop_prob", "Dropout", 0.5, "Convolutional dropout probability."
        ),
        ModelParameter(
            "att_drop_prob",
            "Attention dropout",
            0.5,
            "Attention dropout probability.",
        ),
    ),
    "ATCNet": (
        ModelParameter(
            "conv_block_n_filters",
            "Convolution filters",
            16,
            "Convolution-block filter count.",
        ),
        ModelParameter(
            "n_windows",
            "Attention windows",
            5,
            "Number of temporal attention windows.",
        ),
        ModelParameter("num_heads", "Attention heads", 2, "Number of attention heads."),
        ModelParameter(
            "tcn_depth", "TCN depth", 2, "Temporal-convolution network depth."
        ),
        ModelParameter(
            "conv_block_dropout",
            "Convolution dropout",
            0.3,
            "Convolution-block dropout probability.",
        ),
        ModelParameter("tcn_drop_prob", "TCN dropout", 0.3, "TCN dropout probability."),
    ),
    "EEGInceptionERP": (
        ModelParameter(
            "n_filters", "Inception filters", 8, "Filters per inception branch."
        ),
        _DEPTH_MULTIPLIER,
        _DROPOUT_HALF,
    ),
    "SCCNet": (
        ModelParameter(
            "n_spatial_filters",
            "Spatial filters",
            22,
            "First spatial-filter count.",
        ),
        ModelParameter(
            "n_spatial_filters_smooth",
            "Smoothed spatial filters",
            20,
            "Spatio-temporal filter count.",
        ),
        _DROPOUT_HALF,
    ),
    "EEGNeX": (
        ModelParameter(
            "filter_1", "First filters", 8, "First convolution filter count."
        ),
        ModelParameter(
            "filter_2", "Second filters", 32, "Second convolution filter count."
        ),
        _DEPTH_MULTIPLIER,
        _DROPOUT_HALF,
    ),
    "EEGITNet": (
        ModelParameter(
            "n_filters_time", "Temporal filters", 2, "Temporal filter count."
        ),
        ModelParameter(
            "kernel_length",
            "Temporal kernel",
            16,
            "Temporal kernel length in samples.",
        ),
        ModelParameter(
            "pool_kernel", "Pooling window", 4, "Pooling window in samples."
        ),
        ModelParameter(
            "tcn_in_channel",
            "TCN channels",
            14,
            "Input channels for the TCN block.",
        ),
        ModelParameter("drop_prob", "Dropout", 0.4, "Dropout probability."),
    ),
    "CTNet": (
        ModelParameter("num_heads", "Attention heads", 4, "Number of attention heads."),
        ModelParameter(
            "embed_dim", "Embedding size", 40, "Transformer embedding dimension."
        ),
        ModelParameter(
            "num_layers", "Transformer layers", 6, "Number of transformer layers."
        ),
        ModelParameter(
            "kernel_size",
            "Temporal kernel",
            64,
            "Temporal kernel length in samples.",
        ),
        _DEPTH_MULTIPLIER,
        ModelParameter("cnn_drop_prob", "CNN dropout", 0.3, "CNN dropout probability."),
        ModelParameter(
            "final_drop_prob",
            "Final dropout",
            0.5,
            "Classifier dropout probability.",
        ),
    ),
}

_REQUIRED_LOCAL_ARGUMENTS = {"self", "n_classes", "channels", "samples", "sfreq"}
_LOCAL_DISPLAY_NAMES = {
    "EEGNet": "EEGNet (XBrainLab)",
    "ShallowConvNet": "ShallowConvNet (XBrainLab)",
    "SCCNet": "SCCNet (XBrainLab)",
}
_PARAMETER_LABELS = {
    "f1": "Temporal filters",
    "f2": "Pointwise filters",
    "d": "Depth multiplier",
    "pool_1": "First pooling size",
    "pool_2": "Second pooling size",
    "ns": "Spatial filters",
    "pool_len": "Pooling window",
    "pool_stride": "Pooling stride",
}


@contextmanager
def _upstream_style_scope() -> Iterator[None]:
    # Provider imports and constructors can change global Seaborn/Matplotlib
    # settings. Restore the product plot style even on import failure.
    matplotlib = importlib.import_module("matplotlib")
    with _BRAINCDECODE_MATPLOTLIB_STYLE_LOCK, matplotlib.rc_context():
        yield


def braindecode_provider_status() -> BraindecodeProviderStatus:
    """Run the provider import preflight and return a fail-closed status."""
    installation_status = _braindecode_installation_status()
    if not installation_status.available:
        return installation_status
    try:
        with _upstream_style_scope():
            importlib.import_module("braindecode.models.eegnet")
    except Exception as exc:
        return BraindecodeProviderStatus(
            available=False,
            installed_version=installation_status.installed_version,
            reason=(
                "The pinned Braindecode provider could not be loaded "
                f"({type(exc).__name__})."
            ),
            checked=True,
        )
    return BraindecodeProviderStatus(
        available=True,
        installed_version=installation_status.installed_version,
        reason="",
        checked=True,
    )


def _braindecode_installation_status() -> BraindecodeProviderStatus:
    """Inspect package identity without importing the heavyweight provider."""
    try:
        installed_version = (
            importlib.metadata.version("braindecode")
            if importlib.util.find_spec("braindecode") is not None
            else None
        )
    except importlib.metadata.PackageNotFoundError:
        installed_version = None
    if installed_version is None:
        return BraindecodeProviderStatus(
            available=False,
            installed_version=None,
            reason=f"{BRAINCDECODE_SOURCE_REVISION} is not installed.",
            checked=True,
        )
    expected_version = BRAINCDECODE_SOURCE_REVISION.partition("==")[2]
    if installed_version != expected_version:
        return BraindecodeProviderStatus(
            available=False,
            installed_version=installed_version,
            reason=(
                f"{BRAINCDECODE_SOURCE_REVISION} is required; "
                f"found braindecode=={installed_version}."
            ),
            checked=True,
        )
    return BraindecodeProviderStatus(
        available=True,
        installed_version=installed_version,
        reason="Braindecode provider readiness has not been checked.",
        checked=False,
    )


def discover_model_specs(
    local_model_module: ModuleType,
    *,
    include_braindecode: bool = True,
    provider_status: BraindecodeProviderStatus | None = None,
    signal_context: Mapping[str, Any] | None = None,
) -> tuple[ModelSpec, ...]:
    """Return the provider-aware training catalog and local models.

    A checked healthy provider projects the complete upstream inventory.  A
    checked unavailable provider projects only the separately identified local
    recovery implementations.  An unchecked provider remains fail-closed and
    never causes an implicit recovery projection.
    """
    local_models = inspect.getmembers(local_model_module, inspect.isclass)
    upstream: tuple[ModelSpec, ...] = ()
    if include_braindecode and any(
        name in _LOCAL_DISPLAY_NAMES for name, _ in local_models
    ):
        if provider_status is None:
            # The dialog shows only the curated subset until preflight completes.
            status = _braindecode_installation_status()
            entries = {entry.model_id: entry for entry in BRAINCDECODE_CATALOG_ENTRIES}
            upstream = tuple(
                _braindecode_model_spec(
                    entries[key], status, signal_context=signal_context
                )
                for key in BRAINDECODE_MODEL_IDS
            )
        elif provider_status.checked and not provider_status.available:
            upstream = discover_legacy_braindecode_model_specs(
                signal_context=signal_context
            )
        else:
            upstream = discover_braindecode_model_specs(
                provider_status=provider_status, signal_context=signal_context
            )
    return upstream + tuple(
        _local_model_spec(name, model) for name, model in local_models
    )


def discover_braindecode_model_specs(
    *,
    provider_status: BraindecodeProviderStatus | None = None,
    signal_context: Mapping[str, Any] | None = None,
) -> tuple[ModelSpec, ...]:
    """Return the complete pinned upstream catalog, including unavailable entries."""
    status = provider_status or _braindecode_installation_status()
    return tuple(
        _braindecode_model_spec(entry, status, signal_context=signal_context)
        for entry in BRAINCDECODE_CATALOG_ENTRIES
    )


def discover_legacy_braindecode_model_specs(
    *,
    signal_context: Mapping[str, Any] | None = None,
) -> tuple[ModelSpec, ...]:
    """Return reviewed local recovery contracts with distinct stable IDs."""
    return tuple(
        _braindecode_model_spec(entry, None, signal_context=signal_context)
        for entry in BRAINCDECODE_CATALOG_ENTRIES
        if entry.legacy_copy_allowed
    )


def get_model_spec(
    model_name: str,
    *,
    provider_status: BraindecodeProviderStatus | None = None,
    signal_context: Mapping[str, Any] | None = None,
    model_params: Mapping[str, Any] | None = None,
) -> ModelSpec:
    """Resolve a stable id, display label, or compatible legacy model name."""
    model_base = importlib.import_module("XBrainLab.backend.model_base")
    normalized = str(model_name).strip().casefold()
    # Bare historical names select the local implementation even when an
    # upstream architecture has the same name.
    for spec in discover_model_specs(model_base, include_braindecode=False):
        if any(
            normalized == value.casefold()
            for value in (spec.model_id, spec.display_name, *spec.aliases)
        ):
            return spec
    for entry in BRAINCDECODE_CATALOG_ENTRIES:
        if normalized == f"legacy.{entry.model_id}" and entry.legacy_copy_allowed:
            return _braindecode_model_spec(
                entry, None, signal_context=signal_context, model_params=model_params
            )
        if normalized in (
            entry.model_id,
            entry.class_name.casefold(),
            entry.display_name.casefold(),
        ):
            status = provider_status or braindecode_provider_status()
            if status.checked and not status.available:
                break
            return _braindecode_model_spec(
                entry, status, signal_context=signal_context, model_params=model_params
            )
    raise ValueError(f"Unknown model architecture: {model_name}")


def _braindecode_model_spec(
    entry: BraindecodeCatalogEntry,
    provider_status: BraindecodeProviderStatus | None,
    *,
    signal_context: Mapping[str, Any] | None = None,
    model_params: Mapping[str, Any] | None = None,
) -> ModelSpec:
    """Bind pinned metadata to the selected upstream or local recovery provider."""
    aliases: tuple[str, ...]
    if provider_status is None:
        provider = LEGACY_BRAINCDECODE_PROVIDER
        model_id = f"legacy.braindecode.{entry.class_name.casefold()}"
        display_name = f"{entry.class_name} (Local recovery)"
        revision = LEGACY_BRAINCDECODE_SOURCE_REVISION
        aliases = ()
        provider_reason = entry.legacy_unavailable_reason
    else:
        provider = "braindecode"
        model_id = entry.model_id
        display_name = entry.display_name
        revision = BRAINCDECODE_SOURCE_REVISION
        aliases = (entry.class_name,)
        provider_reason = ""
        if not provider_status.checked:
            provider_reason = (
                provider_status.reason
                or "Braindecode provider readiness has not been checked."
            )
        elif not provider_status.available:
            provider_reason = (
                provider_status.reason or "Braindecode provider is unavailable."
            )

    dataset_reason = (
        _dataset_unavailable_reason(
            entry.class_name, signal_context, model_params or {}
        )
        if entry.available and not provider_reason
        else ""
    )
    return ModelSpec(
        model_id=model_id,
        display_name=display_name,
        source=provider,
        factory=_braindecode_factory(entry, legacy=provider_status is None),
        parameters=_BRAINCDECODE_PARAMETERS.get(entry.class_name, ()),
        provider=provider,
        source_revision=revision,
        family=entry.family,
        task=entry.task,
        aliases=aliases,
        license_id=entry.license_id,
        required_inputs=entry.required_inputs,
        available=entry.available and not provider_reason and not dataset_reason,
        unavailable_reason=" ".join(
            filter(None, (entry.unavailable_reason, provider_reason, dataset_reason))
        ),
        legacy_copy_allowed=entry.legacy_copy_allowed,
        legacy_unavailable_reason=entry.legacy_unavailable_reason,
    )


def _braindecode_factory(
    entry: BraindecodeCatalogEntry, *, legacy: bool
) -> ModelFactory:
    module_name = entry.module_name
    if legacy:
        module_name = module_name.replace(
            "braindecode.models",
            "XBrainLab.backend.model_base.legacy_braindecode.models",
            1,
        )

    def build_model(**kwargs: Any) -> Any:
        with nullcontext() if legacy else _upstream_style_scope():
            models = importlib.import_module(module_name)
            model_class = getattr(models, entry.class_name)
            required = _adapt_braindecode_inputs(entry, kwargs)
            model = model_class(**required, **kwargs)
            if entry.class_name == "DeepSleepNet" and sys.platform == "win32":
                model.bilstm.forward = MethodType(_sleep_lstm_forward, model.bilstm)
            return model

    prefix = "LegacyBraindecode" if legacy else "Braindecode"
    build_model.__name__ = f"{prefix}{entry.class_name}"
    build_model.__xbrainlab_accepts_signal_context__ = True  # type: ignore[attr-defined]
    build_model.__xbrainlab_required_signal_context_inputs__ = entry.required_inputs  # type: ignore[attr-defined]
    return build_model


def _sleep_lstm_forward(layer: torch.nn.LSTM, inputs: torch.Tensor, hx=None):
    # torch 2.11/cu130 on Windows can abort at process exit after cuDNN
    # recurrent dropout. Keep all other models and CPU execution untouched.
    if not inputs.is_cuda:
        return torch.nn.LSTM.forward(layer, inputs, hx)
    return _sleep_lstm_step(layer, inputs, hx)


def _sleep_lstm_step(layer: torch.nn.LSTM, inputs: torch.Tensor, hx=None):
    """Run DeepSleepNet's one-step bidirectional sequence with its own weights."""
    # Braindecode 1.6.1 adds a singleton sequence axis to each epoch. Both
    # directions therefore see exactly the same input at each stacked layer.
    (x,) = inputs.unbind(dim=1)
    zero = x.new_zeros(x.size(0), layer.hidden_size)
    hidden, cells = [], []
    for index, weights in enumerate(layer.all_weights):
        state = (zero, zero) if hx is None else (hx[0][index], hx[1][index])
        h, c = torch.ops.aten.lstm_cell(x, state, *weights)
        hidden.append(h)
        cells.append(c)
        if index % 2 == 1:
            x = torch.cat(hidden[-2:], dim=1)  # pyright: ignore[reportPrivateImportUsage]
            if index + 1 < 2 * layer.num_layers:
                x = torch.nn.functional.dropout(x, layer.dropout, layer.training)
    return x.unsqueeze(1), (torch.stack(hidden), torch.stack(cells))


def _adapt_braindecode_inputs(
    entry: BraindecodeCatalogEntry,
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    standard_values = {
        "n_outputs": kwargs.pop("n_classes"),
        "n_chans": kwargs.pop("channels"),
        "n_times": kwargs.pop("samples"),
        "sfreq": kwargs.pop("sfreq"),
        "chs_info": kwargs.pop("chs_info", None),
    }
    missing = [
        name for name in entry.required_inputs if standard_values.get(name) is None
    ]
    if missing:
        raise ValueError(
            f"{entry.class_name} requires signal context: {', '.join(missing)}."
        )
    required = {name: standard_values[name] for name in entry.required_inputs}
    if entry.class_name == "AttnSleep" and float(standard_values["sfreq"]) == 125.0:
        required["d_model"] = 100
    if entry.class_name == "STEEGFormer":
        # Upstream resolves ``chs_info`` through a network-fetched vocabulary.
        # XBrainLab trains from scratch, so use a deterministic local slot for
        # each reviewed input channel and never trigger that hidden download.
        required["chan_pos_idx"] = list(range(int(standard_values["n_chans"])))
    return required


def _dataset_unavailable_reason(
    class_name: str,
    signal_context: Mapping[str, Any] | None,
    model_params: Mapping[str, Any],
) -> str:
    """Return a deterministic dataset compatibility reason without model imports."""
    if signal_context is None:
        return ""
    channels = _positive_int(signal_context.get("channels"))
    samples = _positive_int(signal_context.get("samples"))
    sfreq = _positive_float(signal_context.get("sfreq"))
    chs_info = signal_context.get("chs_info")

    if class_name in _POSITION_REQUIRED_MODELS and not _has_finite_positions(
        chs_info,
        channels,
    ):
        return (
            "This model requires reviewed, finite electrode positions for every "
            "selected channel."
        )
    minimum = braindecode_minimum_samples(class_name, sfreq, model_params)
    if minimum is not None and (samples is None or samples < minimum):
        return f"{class_name} requires epochs with at least {minimum} samples."
    if class_name == "SleepStagerBlanco2020" and (channels is None or channels % 2):
        return (
            "SleepStagerBlanco2020 requires an even number of EEG channels "
            "with its default grouped convolutions."
        )
    if class_name == "AttnSleep" and not (
        channels == 1
        and (
            (sfreq == 100.0 and samples == 3_000)
            or (sfreq == 125.0 and samples == 3_750)
        )
    ):
        return (
            "AttnSleep requires a single-channel 30-second epoch at 100 Hz "
            "(3,000 samples) or 125 Hz (3,750 samples)."
        )
    if class_name == "Labram" and not _matches_labram_channel_order(chs_info, channels):
        return (
            "Labram requires its canonical 128-channel order. Use "
            "InterpolatedLaBraM with a reviewed montage for other layouts."
        )
    divisor = {
        "Labram": 200,
        "InterpolatedLaBraM": 200,
        "LUNA": 40,
        "CBraMod": 200,
    }.get(class_name)
    if divisor and (samples is None or samples % divisor):
        return f"{class_name} requires an epoch length divisible by {divisor} samples."
    if class_name == "EEGDINO" and (channels is None or channels > 19):
        return "EEGDINO currently supports at most 19 channels."
    return ""


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _positive_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


def _has_finite_positions(chs_info: object, channels: int | None) -> bool:
    if not isinstance(chs_info, (list, tuple)) or channels is None:
        return False
    if len(chs_info) != channels:
        return False
    positions: list[tuple[float, float, float]] = []
    for channel in chs_info:
        if not isinstance(channel, Mapping):
            return False
        location = channel.get("loc")
        try:
            position = tuple(float(value) for value in location[:3])  # type: ignore[index]
        except (TypeError, ValueError):
            return False
        if len(position) != 3 or not all(math.isfinite(value) for value in position):
            return False
        positions.append(position)
    if not positions or all(all(value == 0.0 for value in item) for item in positions):
        return False
    return len(positions) == 1 or len(set(positions)) > 1


def _matches_labram_channel_order(
    chs_info: object,
    channels: int | None,
) -> bool:
    if channels != 128 or not isinstance(chs_info, (list, tuple)):
        return False
    if len(chs_info) != channels:
        return False
    names: list[str] = []
    for channel in chs_info:
        if not isinstance(channel, Mapping):
            return False
        name = channel.get("ch_name")
        if not isinstance(name, str) or not name.strip():
            return False
        names.append(name.strip().upper())
    digest = hashlib.sha256("\0".join(names).encode("utf-8")).hexdigest()
    return digest == _LABRAM_CHANNEL_ORDER_SHA256


def _local_model_spec(class_name: str, model_class: type) -> ModelSpec:
    parameters: list[ModelParameter] = []
    for name, parameter in inspect.signature(model_class).parameters.items():
        if name in _REQUIRED_LOCAL_ARGUMENTS:
            continue
        default = (
            None if parameter.default is inspect.Parameter.empty else parameter.default
        )
        label = _PARAMETER_LABELS.get(name, name)
        parameters.append(
            ModelParameter(
                key=name,
                label=label,
                default=default,
                tooltip=f"Model constructor parameter: {name}",
            ),
        )
    display_name = _LOCAL_DISPLAY_NAMES.get(class_name, class_name)
    return ModelSpec(
        model_id=f"xbrainlab.{class_name.casefold()}",
        display_name=display_name,
        source="xbrainlab",
        factory=model_class,
        parameters=tuple(parameters),
        aliases=(class_name,),
        required_inputs=("n_classes", "channels", "samples", "sfreq"),
        legacy_copy_allowed=True,
    )
