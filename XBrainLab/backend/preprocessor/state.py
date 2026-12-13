"""Study-owned preprocessing operations shared by product and UI adapters."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    owned_work_checkpoint,
    owned_work_commit_boundary,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.backend.utils.runtime_diagnostics import collect_runtime_diagnostics

if TYPE_CHECKING:
    from .base import PreprocessBase


class PreprocessStep(NamedTuple):
    """An ordered operation on the current private batch of EEG recordings."""

    stage: str
    processor: type[PreprocessBase]
    args: tuple[Any, ...]
    options: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class PreparedPreprocessData:
    """Detached preprocessing result bound to one source-list identity."""

    source_identity: tuple[int, ...]
    data: tuple[Any, ...]
    lock_dataset: bool = False

    def __post_init__(self) -> None:
        if not self.source_identity:
            raise ValueError("Prepared preprocessing requires source EEG data.")
        if len(self.source_identity) != len(self.data):
            raise ValueError("Prepared preprocessing changed the recording count.")


class PreprocessStudyPort(Protocol):
    """Study state and mutations required by preprocessing operations."""

    @property
    def preprocessed_data_list(self) -> list[Any]: ...

    def set_preprocessed_data_list(
        self,
        preprocessed_data_list: list[Any],
        force_update: bool = False,
    ) -> None: ...

    def reset_preprocess(self, force_update: bool = False) -> None: ...
    def lock_dataset(self) -> None: ...
    def set_channels(
        self,
        chs: list[str],
        positions: list[tuple],
    ) -> None: ...


class PreprocessStateReadPort(Protocol):
    """Preprocess state reads used by application command and snapshot services."""

    def get_preprocessed_data_list(self) -> list[Any]: ...
    def get_runtime_diagnostics(self) -> dict[str, Any]: ...
    def is_epoched(self) -> bool: ...
    def get_channel_names(self) -> list[str]: ...


class PreprocessProductPort(PreprocessStateReadPort, Protocol):
    """Prepare captured sources and commit through the Study-owned service."""

    def apply_montage(
        self,
        mapped_channels: list[str],
        mapped_positions: list[tuple[float, float, float]],
    ) -> bool: ...

    @staticmethod
    def prepare(
        source_data: Sequence[Any],
        first: PreprocessStep,
        *following: PreprocessStep,
        lock_dataset: bool = False,
    ) -> PreparedPreprocessData: ...
    def commit_prepared(self, prepared: PreparedPreprocessData) -> bool: ...


class PreprocessStateService(Observable):
    """Own preprocess state transitions without resolving a UI controller."""

    def __init__(self, study: PreprocessStudyPort) -> None:
        super().__init__()
        self.study = study

    def get_preprocessed_data_list(self) -> list[Any]:
        return self.study.preprocessed_data_list

    def reset_preprocess(self) -> None:
        self.study.reset_preprocess(force_update=True)
        self.publish_preprocess_changed()

    def is_epoched(self) -> bool:
        data_list = self.study.preprocessed_data_list
        if data_list:
            return not bool(data_list[0].is_raw())
        return False

    def get_channel_names(self) -> list[str]:
        if self.study.preprocessed_data_list:
            return list(self.study.preprocessed_data_list[0].get_mne().ch_names)
        return []

    def get_runtime_diagnostics(self) -> dict[str, Any]:
        return collect_runtime_diagnostics(self.study.preprocessed_data_list)

    @staticmethod
    def prepare(
        source_data: Sequence[Any],
        first: PreprocessStep,
        *following: PreprocessStep,
        lock_dataset: bool = False,
    ) -> PreparedPreprocessData:
        """Run one recipe on a private copy. Only commit can publish it."""
        rows = list(source_data)
        if not rows:
            raise ValueError("No data to preprocess.")
        source_identity = tuple(map(id, rows))
        try:
            for index, step in enumerate((first, *following)):
                owned_work_checkpoint(step.stage, completed=0, total=len(rows))
                processor = (
                    step.processor(rows, _reuse_detached=True)
                    if index
                    else step.processor(rows)
                )
                rows = processor.data_preprocess(*step.args, **(step.options or {}))
        except OwnedOperationCancelledError:
            raise
        except Exception as exc:
            logger.error("Preprocessing failed: %s", exc)
            raise
        return PreparedPreprocessData(source_identity, tuple(rows), lock_dataset)

    def apply_montage(
        self,
        mapped_channels: list[str],
        mapped_positions: list[tuple[float, float, float]],
    ) -> bool:
        self.study.set_channels(mapped_channels, mapped_positions)
        self.publish_preprocess_changed()
        return True

    def publish_preprocess_changed(self) -> bool:
        return self.notify("preprocess_changed")

    def commit_prepared(self, prepared: PreparedPreprocessData) -> bool:
        """Publish one prepared payload after final cancellation admission."""
        if not isinstance(prepared, PreparedPreprocessData):
            raise TypeError("prepared must be PreparedPreprocessData")
        current = self.study.preprocessed_data_list
        if tuple(map(id, current)) != prepared.source_identity:
            raise RuntimeError(
                "Preprocessed EEG state changed before prepared data could commit."
            )
        owned_work_commit_boundary(
            "Publishing preprocessed EEG data",
            completed=len(prepared.data),
            total=len(prepared.data),
        )
        self.study.set_preprocessed_data_list(
            list(prepared.data),
            force_update=True,
        )
        if prepared.lock_dataset:
            self.study.lock_dataset()
        self.publish_preprocess_changed()
        return True


__all__ = [
    "PreparedPreprocessData",
    "PreprocessProductPort",
    "PreprocessStateReadPort",
    "PreprocessStateService",
    "PreprocessStep",
    "PreprocessStudyPort",
]
