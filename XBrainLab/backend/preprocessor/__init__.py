"""Load EEG processors on first use so reading Study state stays lightweight."""

from typing import Any

from XBrainLab.backend import _load_export

_EXPORT_MODULES = {
    "ChannelSelection": ".channel_selection",
    "Filtering": ".filtering",
    "Normalize": ".normalize",
    "PreprocessBase": ".base",
    "Rereference": ".rereference",
    "Resample": ".resample",
    "TimeEpoch": ".time_epoch",
    "WindowEpoch": ".window_epoch",
}
__all__ = list(_EXPORT_MODULES)  # pyright: ignore[reportUnsupportedDunderAll]


def __getattr__(name: str) -> Any:
    return _load_export(name, __name__, _EXPORT_MODULES)
