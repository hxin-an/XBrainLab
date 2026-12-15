"""Validate training metadata before it reaches a live record or criterion."""

from __future__ import annotations

from math import isclose, isfinite
from typing import Any

from ..option import (
    ClassWeightMode,
    class_map_fingerprint,
    is_canonical_class_map_fingerprint,
    normalize_class_weight_mode,
    normalize_custom_class_weights,
)
from .artifact_store import ArtifactStoreError, UnsupportedArtifactError

_MODEL_IDENTITY_FIELDS = {"model_id", "provider", "source_revision"}
_CLASS_WEIGHTING_FIELDS = {"requested", "resolved"}
_CLASS_WEIGHTING_REQUEST_FIELDS = {
    "mode",
    "custom_class_weights",
    "class_map_fingerprint",
}
_CLASS_WEIGHTING_RESOLUTION_FIELDS = {
    "class_names",
    "class_order",
    "class_counts",
    "weights",
}


def _disabled_early_stopping() -> dict[str, object]:
    return {
        "enabled": False,
        "patience": 3,
        "min_delta": 0.0,
        "stopped_early": False,
        "best_value": None,
        "best_epoch": None,
        "consecutive_non_improvements": 0,
        "stop_epoch": None,
    }


def _normalize_early_stopping(value: object) -> dict[str, object]:
    if type(value) is not dict or value.keys() != _disabled_early_stopping().keys():
        raise ArtifactStoreError("Training early-stopping metadata is malformed.")
    enabled = value["enabled"]
    patience = value["patience"]
    min_delta = value["min_delta"]
    stopped = value["stopped_early"]
    best_value = value["best_value"]
    best_epoch = value["best_epoch"]
    count = value["consecutive_non_improvements"]
    stop_epoch = value["stop_epoch"]
    if (
        type(enabled) is not bool
        or type(patience) is not int
        or patience <= 0
        or isinstance(min_delta, bool)
        or not isinstance(min_delta, (int, float))
        or not isfinite(float(min_delta))
        or float(min_delta) < 0
        or type(stopped) is not bool
        or (
            best_value is not None
            and (
                isinstance(best_value, bool)
                or not isinstance(best_value, (int, float))
                or not isfinite(float(best_value))
            )
        )
        or (best_epoch is not None and (type(best_epoch) is not int or best_epoch <= 0))
        or type(count) is not int
        or count < 0
        or (stop_epoch is not None and (type(stop_epoch) is not int or stop_epoch <= 0))
    ):
        raise ArtifactStoreError("Training early-stopping metadata is malformed.")
    if not enabled and (
        stopped
        or best_value is not None
        or best_epoch is not None
        or count != 0
        or stop_epoch is not None
    ):
        raise ArtifactStoreError("Training early-stopping metadata is malformed.")
    if enabled and (
        (best_value is None) != (best_epoch is None)
        or (stopped and (stop_epoch is None or best_epoch is None or count < patience))
        or (not stopped and stop_epoch is not None)
    ):
        raise ArtifactStoreError("Training early-stopping metadata is malformed.")
    return {
        "enabled": enabled,
        "patience": patience,
        "min_delta": float(min_delta),
        "stopped_early": stopped,
        "best_value": None if best_value is None else float(best_value),
        "best_epoch": best_epoch,
        "consecutive_non_improvements": count,
        "stop_epoch": stop_epoch,
    }


def _off_class_weighting() -> dict[str, object]:
    """Return the explicit migration target for historical unweighted records."""
    return {
        "requested": {
            "mode": ClassWeightMode.OFF.value,
            "custom_class_weights": {},
            "class_map_fingerprint": None,
        },
        "resolved": {
            "class_names": [],
            "class_order": [],
            "class_counts": [],
            "weights": [],
        },
    }


def _normalize_v2_class_weighting(value: object) -> dict[str, object]:
    """Validate the complete v2 persistence contract without fallback defaults."""
    if type(value) is not dict or set(value) != _CLASS_WEIGHTING_FIELDS:
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    requested = value["requested"]
    resolved = value["resolved"]
    if (
        type(requested) is not dict
        or set(requested) != _CLASS_WEIGHTING_REQUEST_FIELDS
        or type(resolved) is not dict
        or set(resolved) != _CLASS_WEIGHTING_RESOLUTION_FIELDS
    ):
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    try:
        mode = normalize_class_weight_mode(requested["mode"])
        raw_custom = requested["custom_class_weights"]
        custom = (
            normalize_custom_class_weights(raw_custom)
            if mode is ClassWeightMode.CUSTOM
            else {}
        )
    except ValueError as exc:
        raise ArtifactStoreError(
            "Training class-weighting metadata is malformed."
        ) from exc
    if custom != raw_custom:
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    fingerprint = requested["class_map_fingerprint"]
    if fingerprint is not None and not is_canonical_class_map_fingerprint(fingerprint):
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")

    _validate_resolution(resolved, mode, fingerprint, custom)
    return {
        "requested": {**requested, "mode": mode.value, "custom_class_weights": custom},
        "resolved": {
            **resolved,
            "weights": [float(weight) for weight in resolved["weights"]],
        },
    }


def _validate_resolution(
    resolved: dict[str, Any],
    mode: ClassWeightMode,
    fingerprint: object,
    custom: dict[str, float],
) -> None:
    """Check persisted counts, order and weights against the reviewed class map."""
    class_names = resolved["class_names"]
    class_order = resolved["class_order"]
    class_counts = resolved["class_counts"]
    weights = resolved["weights"]
    if not all(
        isinstance(items, list)
        for items in (class_names, class_order, class_counts, weights)
    ):
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    if not (len(class_names) == len(class_order) == len(class_counts) == len(weights)):
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    if any(
        not isinstance(name, str) or not name or name != name.strip()
        for name in class_names
    ) or len(set(class_names)) != len(class_names):
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    if (
        any(type(index) is not int for index in class_order)
        or class_order != sorted(class_order)
        or len(set(class_order)) != len(class_order)
        or any(type(count) is not int or count <= 0 for count in class_counts)
        or any(
            isinstance(weight, bool)
            or not isinstance(weight, (int, float))
            or not isfinite(float(weight))
            or float(weight) <= 0
            for weight in weights
        )
    ):
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    if class_names:
        if fingerprint != class_map_fingerprint(
            dict(zip(class_order, class_names, strict=True))
        ):
            raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    elif mode is not ClassWeightMode.OFF or fingerprint is not None:
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")

    if mode is ClassWeightMode.OFF:
        if any(weight != 1.0 for weight in weights):
            raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    elif mode is ClassWeightMode.BALANCED:
        total = sum(class_counts)
        expected_weights = [
            total / (len(class_order) * count) for count in class_counts
        ]
        if any(
            not isclose(weight, expected, rel_tol=1e-12, abs_tol=0.0)
            for weight, expected in zip(weights, expected_weights, strict=True)
        ):
            raise ArtifactStoreError("Training class-weighting metadata is malformed.")
    elif set(custom) != set(class_names) or weights != [
        custom[name] for name in class_names
    ]:
        raise ArtifactStoreError("Training class-weighting metadata is malformed.")


def _normalize_model_identity(value: object) -> dict[str, str] | None:
    if value is None:
        return None
    if type(value) is not dict or set(value) != _MODEL_IDENTITY_FIELDS:
        raise ArtifactStoreError("Training model identity is malformed.")
    normalized: dict[str, str] = {}
    for field in sorted(_MODEL_IDENTITY_FIELDS):
        item = value[field]
        if not isinstance(item, str) or not item.strip():
            raise ArtifactStoreError("Training model identity is malformed.")
        normalized[field] = item.strip()
    return normalized


def _validate_loaded_model_identity(
    loaded: dict[str, str] | None,
    current: dict[str, str] | None,
) -> None:
    if current is not None and loaded is None:
        raise UnsupportedArtifactError(
            "Training artifact has no model provider identity. Start a new training "
            "run instead of assigning it to the configured model."
        )
    if loaded is not None and current is not None and loaded != current:
        raise UnsupportedArtifactError(
            "Training artifact model identity does not match the configured model. "
            "Start a new training run."
        )


def decode_training_options(
    data: dict[str, object], version: int
) -> tuple[dict[str, object], dict[str, object]]:
    """Only versions predating a feature can omit its persisted settings."""
    if version == 1:
        if "class_weighting" in data:
            raise UnsupportedArtifactError(
                "v1 training artifact contains class-weighting metadata; "
                "unsafe schema downgrade is not supported."
            )
        weighting = _off_class_weighting()
    else:
        weighting = _normalize_v2_class_weighting(data.get("class_weighting"))
    stopping = (
        _disabled_early_stopping()
        if version < 3
        else _normalize_early_stopping(data.get("early_stopping"))
    )
    return weighting, stopping
