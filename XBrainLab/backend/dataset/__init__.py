"""EEG recording, epoch, and partitioned dataset representations."""

from typing import Any

from XBrainLab.backend import _load_export

_EXPORT_MODULES = {
    "DataSplitter": "..splitting.config",
    "DataSplittingConfig": "..splitting.config",
    "Dataset": ".dataset",
    "DatasetGenerator": "..splitting.allocation",
    "EpochWindowProvenance": ".epochs",
    "Epochs": ".epochs",
    "SplitAuditIssue": "..splitting.audit",
    "SplitAuditResult": "..splitting.audit",
    "SplitByType": "..splitting.options",
    "SplitUnit": "..splitting.options",
    "TrainingType": "..splitting.options",
    "ValSplitByType": "..splitting.options",
    "audit_dataset_splits": "..splitting.audit",
}
__all__ = list(_EXPORT_MODULES)  # pyright: ignore[reportUnsupportedDunderAll]


def __getattr__(name: str) -> Any:
    return _load_export(name, __name__, _EXPORT_MODULES)
