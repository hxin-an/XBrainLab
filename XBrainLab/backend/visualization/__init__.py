"""EEG saliency and training metric plots."""

from XBrainLab.backend.saliency.methods import (
    all_saliency_methods,
    recommended_saliency_methods,
    supported_saliency_methods,
)

from .plot_type import VisualizerType

__all__ = [
    "VisualizerType",
    "all_saliency_methods",
    "recommended_saliency_methods",
    "supported_saliency_methods",
]
