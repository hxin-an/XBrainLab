"""Training configuration, run execution, and persisted artifacts."""

from typing import Any

from XBrainLab.backend import _load_export

_EXPORT_MODULES = {
    "ModelHolder": ".model_holder",
    "Trainer": ".trainer",
    "TrainingEvaluation": ".option",
    "TrainingOption": ".option",
    "TrainingPlanHolder": ".training_plan",
    "parse_device_name": ".option",
    "parse_optim_name": ".option",
}
__all__ = list(_EXPORT_MODULES)  # pyright: ignore[reportUnsupportedDunderAll]


def __getattr__(name: str) -> Any:
    return _load_export(name, __name__, _EXPORT_MODULES)
