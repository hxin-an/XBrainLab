"""XBrainLab: An EEG brain-computer interface analysis platform.

This package provides the core modules for EEG data loading, preprocessing,
model training, evaluation, and visualization through a PyQt6-based GUI.
"""

from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .backend.study import Study
    from .session import Session

FALLBACK_VERSION = "0.8.0"

try:
    __version__ = version("xbrainlab")
except PackageNotFoundError:
    __version__ = FALLBACK_VERSION

__all__ = ["Session", "Study", "__version__"]


def _load_export(name: str, package: str, modules: dict[str, str]) -> Any:
    """Resolve a public package name from its defining module on first access."""
    module = modules.get(name)
    if module is None:
        raise AttributeError(f"module {package!r} has no attribute {name!r}")
    return getattr(import_module(module, package), name)


def __getattr__(name: str) -> Any:
    return _load_export(
        name, __name__, {"Session": ".session", "Study": ".backend.study"}
    )
