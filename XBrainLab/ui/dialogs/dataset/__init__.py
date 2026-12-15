# pyright: reportUnsupportedDunderAll=false
"""Dataset dialog components for EEG data management.

Dialog modules are intentionally lazy. Dataset panel startup imports this
package for compatibility in a few call sites, but the full Data Import wizard,
split dialogs, and label tools should load only when the user opens them.
"""

from __future__ import annotations

from typing import Any

from XBrainLab import _load_export

_EXPORT_MODULES = {
    "ChannelSelectionDialog": ".channel_selection_dialog",
    "DataInterpretationPreviewDialog": ".data_interpretation_preview_dialog",
    "DataSplittingDialog": ".data_splitting_dialog",
}

__all__ = list(_EXPORT_MODULES)


def __getattr__(name: str) -> Any:
    value = _load_export(name, __name__, _EXPORT_MODULES)
    globals()[name] = value
    return value
