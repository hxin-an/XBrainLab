"""Backend package for XBrainLab."""

from importlib import import_module
from typing import Any


def _load_export(name: str, package: str, modules: dict[str, str]) -> Any:
    """Resolve a public package name without loading the numerical stack at startup."""
    module = modules.get(name)
    if module is None:
        raise AttributeError(f"module {package!r} has no attribute {name!r}")
    return getattr(import_module(module, package), name)
