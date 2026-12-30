"""Runtime type and numeric checks shared by backend and presentation."""

from __future__ import annotations

from math import isfinite
from typing import Any


def bounded_sample_indices(element_count: int, *, limit: int) -> tuple[int, ...]:
    """Select evenly spaced sentinel positions without reading the full input."""
    sample_count = min(max(int(limit), 0), element_count)
    if sample_count <= 0:
        return ()
    if sample_count == 1:
        return (0,)
    last_index = element_count - 1
    return tuple(
        (sample_index * last_index) // (sample_count - 1)
        for sample_index in range(sample_count)
    )


def finite_float_or_none(value: Any) -> float | None:
    """Parse numeric metadata without treating a flag as a measurement."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _get_type_name(type_class: type) -> str:
    """Return a module-qualified type name for validation errors."""
    return f"{type_class.__module__}.{type_class.__name__}"


def _expected_types(accepted: tuple[type, ...]) -> str:
    return " or ".join(_get_type_name(item) for item in accepted)


def validate_type(
    instance: object,
    type_class: type | tuple[type, ...],
    message_name: str,
) -> None:
    """Raise TypeError unless the instance matches one of the accepted types."""
    if not isinstance(type_class, (list, tuple)):
        type_class = (type_class,)
    if not isinstance(instance, type_class):
        raise TypeError(
            f"{message_name} must be an instance of {_expected_types(type_class)}, "
            f"got {type(instance)} instead.",
        )


def validate_list_type(
    instance_list: list,
    type_class: type | tuple[type, ...],
    message_name: str,
) -> None:
    """Require a list and validate every item against the accepted types."""
    validate_type(instance_list, list, message_name)
    for instance in instance_list:
        validate_type(instance, type_class, f"Items of {message_name}")


def validate_issubclass(
    class_name: type,
    type_class: type | tuple[type, ...],
    message_name: str,
) -> None:
    """Raise TypeError unless the class derives from an accepted type."""
    if not isinstance(type_class, (list, tuple)):
        type_class = (type_class,)
    if not issubclass(class_name, type_class):
        raise TypeError(
            f"{message_name} must be a subclass of {_expected_types(type_class)}, "
            f"got {_get_type_name(class_name)} instead.",
        )
