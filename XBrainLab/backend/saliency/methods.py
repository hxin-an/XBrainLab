"""Lightweight canonical names and record stores for saliency methods."""

from typing import Final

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
