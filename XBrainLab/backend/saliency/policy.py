"""Shared saliency method policy for ApplicationService and UI surfaces."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from XBrainLab.backend.saliency.methods import (
    ADVANCED_SALIENCY_METHODS,
    ALL_SALIENCY_METHODS,
    RECOMMENDED_SALIENCY_METHODS,
    default_noise_parameters,
)

DEFAULT_ADVANCED_SALIENCY_PARAMS: dict[str, Any] = default_noise_parameters()
# This bounds request amplification independently of runtime telemetry. The
# shape- and device-aware resource admission applies the tighter effective cap.
MIN_SALIENCY_NT_SAMPLES = 1
MAX_SALIENCY_NT_SAMPLES = 1_024
MIN_SALIENCY_NT_SAMPLES_BATCH_SIZE = 1
MAX_SALIENCY_NT_SAMPLES_BATCH_SIZE = MAX_SALIENCY_NT_SAMPLES
_SALIENCY_NOISE_PARAM_NAMES = frozenset(DEFAULT_ADVANCED_SALIENCY_PARAMS)
_SALIENCY_TOP_LEVEL_NAMES = frozenset(
    {
        "method",
        "profile",
        "methods",
        *_SALIENCY_NOISE_PARAM_NAMES,
        *ADVANCED_SALIENCY_METHODS,
    }
)


def baseline_saliency_params() -> dict[str, object]:
    """Return the default fast saliency baseline profile."""
    return {
        "profile": "recommended",
        "methods": list(RECOMMENDED_SALIENCY_METHODS),
    }


def is_recommended_saliency_method(method_name: str) -> bool:
    """Return whether a method belongs to the recommended baseline profile."""
    return method_name in RECOMMENDED_SALIENCY_METHODS


def selected_saliency_methods_from_params(
    params: Mapping[str, object],
) -> set[str]:
    """Extract selected saliency methods from a configured payload."""
    raw_methods = params.get("_methods") or params.get("methods")
    if isinstance(raw_methods, str):
        return {raw_methods}
    if isinstance(raw_methods, (list, tuple, set)):
        return {str(item) for item in raw_methods}
    return {
        method
        for method in ADVANCED_SALIENCY_METHODS
        if isinstance(params.get(method), dict)
    }


def saliency_command_params_from_configured(
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Convert authoritative stored params back to the public command shape."""
    raw = dict(params)
    if "_methods" not in raw and "_profile" not in raw:
        return raw

    selected_methods = _validated_saliency_methods(raw.get("_methods"))
    command_params: dict[str, Any] = {"methods": selected_methods}
    profile = raw.get("_profile")
    if profile is not None:
        command_params["profile"] = profile
    for method in selected_methods:
        if method not in ADVANCED_SALIENCY_METHODS:
            continue
        method_params = raw.get(method)
        if isinstance(method_params, Mapping):
            command_params[method] = dict(method_params)
    return command_params


def normalize_saliency_params(
    method: str | None,
    params: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], str | None]:
    """Normalize agent/UI-friendly saliency args to evaluator-required keys."""
    raw = dict(params or {})
    _reject_unknown_names(raw, _SALIENCY_TOP_LEVEL_NAMES)

    embedded_method = raw.pop("method", None)
    if method is not None and embedded_method is not None and method != embedded_method:
        raise ValueError("Conflicting saliency methods were requested.")
    requested_method = _optional_method(embedded_method if embedded_method else method)
    if requested_method is not None and requested_method not in ALL_SALIENCY_METHODS:
        raise ValueError(f"Unsupported saliency method: {requested_method}")

    profile_value = raw.pop("profile", "")
    if profile_value is not None and not isinstance(profile_value, str):
        raise ValueError("Saliency profile must be a string.")
    profile = str(profile_value or "").strip().lower()
    if profile not in {"", "recommended", "advanced"}:
        raise ValueError(f"Unsupported saliency profile: {profile}")

    explicit_methods = _validated_saliency_methods(raw.pop("methods", None))
    # Validate nested settings in method order, before flat parameters or conflicts.
    normalized: dict[str, Any] = {}
    configured: list[str] = []
    for name in ADVANCED_SALIENCY_METHODS:
        normalized[name] = DEFAULT_ADVANCED_SALIENCY_PARAMS.copy()
        if name in raw:
            value = raw.pop(name)
            if not isinstance(value, Mapping):
                raise ValueError(f"Saliency parameters for {name} must be an object.")
            normalized[name].update(_validated_noise_params(value))
            configured.append(name)

    # All remaining keys are flat noise settings. They override nested values.
    flat_params = _validated_noise_params(raw)
    selected_methods = select_saliency_methods(
        requested_method=requested_method,
        profile=profile,
        explicit_methods=explicit_methods,
        configured_method_keys=configured,
    )
    if (
        (requested_method is not None and requested_method not in selected_methods)
        or (
            profile == "recommended"
            and tuple(selected_methods) != RECOMMENDED_SALIENCY_METHODS
        )
        or (
            profile == "advanced"
            and any(name not in ADVANCED_SALIENCY_METHODS for name in selected_methods)
        )
    ):
        raise ValueError("Saliency method/profile conflict.")
    if flat_params:
        if (
            len(selected_methods) != 1
            or selected_methods[0] not in ADVANCED_SALIENCY_METHODS
        ):
            if requested_method in RECOMMENDED_SALIENCY_METHODS:
                raise ValueError(
                    f"{requested_method} does not accept noise parameters."
                )
            raise ValueError(
                "Noise parameters require exactly one advanced saliency method."
            )
        normalized[selected_methods[0]].update(flat_params)

    unselected = set(configured).difference(selected_methods)
    if unselected:
        name = min(unselected)
        raise ValueError(
            f"Saliency parameters were provided for unselected method {name}."
        )

    normalized["_methods"] = selected_methods
    if profile:
        normalized["_profile"] = profile
    return normalized, requested_method


def _optional_method(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Saliency method must be a string.")
    return value.strip() or None


def _validated_saliency_methods(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        raise ValueError("Saliency methods must be a string or list of strings.")

    methods: list[str] = []
    for item in items:
        method = _optional_method(item)
        if method is None or method not in ALL_SALIENCY_METHODS:
            raise ValueError(f"Unsupported saliency method: {method or item}")
        if method not in methods:
            methods.append(method)
    if not methods:
        raise ValueError("Select at least one saliency method.")
    return methods


def _reject_unknown_names(params: Mapping[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(params).difference(allowed))
    if unknown:
        raise ValueError(f"Unsupported saliency parameter: {unknown[0]}")


def _validated_noise_params(params: Mapping[str, Any]) -> dict[str, Any]:
    _reject_unknown_names(params, _SALIENCY_NOISE_PARAM_NAMES)
    validated: dict[str, Any] = {}
    for key, value in params.items():
        if key == "stdevs":
            if (
                type(value) not in {int, float}
                or not math.isfinite(float(value))
                or value < 0
            ):
                raise ValueError("stdevs must be a finite non-negative number.")
            validated[key] = float(value)
            continue
        if key == "nt_samples":
            if type(value) is not int or value < MIN_SALIENCY_NT_SAMPLES:
                raise ValueError("nt_samples must be a positive integer.")
            if value > MAX_SALIENCY_NT_SAMPLES:
                raise ValueError(
                    f"nt_samples must not exceed {MAX_SALIENCY_NT_SAMPLES}."
                )
        elif key == "nt_samples_batch_size" and value is not None:
            if type(value) is not int or value < MIN_SALIENCY_NT_SAMPLES_BATCH_SIZE:
                raise ValueError(
                    "nt_samples_batch_size must be a positive integer or null."
                )
            if value > MAX_SALIENCY_NT_SAMPLES_BATCH_SIZE:
                raise ValueError(
                    "nt_samples_batch_size must not exceed "
                    f"{MAX_SALIENCY_NT_SAMPLES_BATCH_SIZE}."
                )
        validated[key] = value
    return validated


def select_saliency_methods(
    *,
    requested_method: str | None,
    profile: str,
    explicit_methods: list[str],
    configured_method_keys: list[str],
) -> list[str]:
    """Resolve the final saliency method set for a command payload."""
    if explicit_methods:
        return explicit_methods
    if profile == "recommended":
        return list(RECOMMENDED_SALIENCY_METHODS)
    if profile == "advanced":
        return configured_method_keys or list(ADVANCED_SALIENCY_METHODS)
    if requested_method in ALL_SALIENCY_METHODS:
        return [requested_method]
    return configured_method_keys or list(ALL_SALIENCY_METHODS)
