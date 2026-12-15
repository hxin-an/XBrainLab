"""Lightweight canonical names and record stores for saliency methods."""

from numbers import Integral
from typing import Any, Final

SALIENCY_METHOD_STORE_NAMES: Final[dict[str, str]] = {
    "Gradient": "gradient",
    "Gradient * Input": "gradient_input",
    "SmoothGrad": "smoothgrad",
    "SmoothGrad_Squared": "smoothgrad_sq",
    "VarGrad": "vargrad",
}

RECOMMENDED_SALIENCY_METHODS = ("Gradient", "Gradient * Input")
ADVANCED_SALIENCY_METHODS = ("SmoothGrad", "SmoothGrad_Squared", "VarGrad")
ALL_SALIENCY_METHODS = tuple(SALIENCY_METHOD_STORE_NAMES)


def default_noise_parameters() -> dict[str, object]:
    """Return a fresh copy so command settings cannot mutate artifact defaults."""
    return {"nt_samples": 5, "nt_samples_batch_size": None, "stdevs": 1.0}


def has_saliency_data(value: Any) -> bool:
    """Check a record store or its trial axis without testing ndarray truthiness."""
    try:
        return len(value) > 0
    except TypeError:
        # Missing stores and scalar placeholders have no class or trial axis.
        return False


def saliency_class_token(value: object) -> tuple[str, object]:
    """Match integer codes and their JSON keys without conflating 01 with 1."""
    if isinstance(value, (str, Integral)) and not isinstance(value, bool):
        return ("label", str(value).strip())
    return ("typed", (type(value), repr(value)))
