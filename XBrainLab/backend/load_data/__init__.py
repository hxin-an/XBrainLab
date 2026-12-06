"""EEG source discovery, interpretation and file readers."""

from typing import Any

from XBrainLab.backend import _load_export

_EXPORT_MODULES = {
    "EventLoader": ".event_loader",
    "Raw": "..dataset.recording",
    "RawDataLoader": ".data_loader",
}
__all__ = list(_EXPORT_MODULES)  # pyright: ignore[reportUnsupportedDunderAll]


def __getattr__(name: str) -> Any:
    return _load_export(name, __name__, _EXPORT_MODULES)
