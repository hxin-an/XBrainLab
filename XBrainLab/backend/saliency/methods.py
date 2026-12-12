"""Lightweight canonical names and record stores for saliency methods."""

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


def has_saliency_data(value: Any) -> bool:
    """Check a record store or its trial axis without testing ndarray truthiness."""
    try:
        return len(value) > 0
    except TypeError:
        # Missing stores and scalar placeholders have no class or trial axis.
        return False
