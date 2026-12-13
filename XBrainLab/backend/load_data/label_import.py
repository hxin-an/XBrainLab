"""Label import service for applying external labels to loaded EEG data files."""

import re
from collections.abc import Collection, Mapping, Sequence
from copy import copy
from typing import Any, TypeAlias

from numpy.typing import NDArray

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.event_semantics import mark_gdf_rejected_trials
from XBrainLab.backend.exceptions import (
    AtomicLabelApplyError,
    AtomicLabelRollbackFailure,
    AtomicLabelStateUnknownError,
)
from XBrainLab.backend.utils.logger import logger

from .event_loader import EventLoader

LabelPayload: TypeAlias = Sequence[Any] | NDArray[Any]
LabelOperation: TypeAlias = tuple[
    Any,
    LabelPayload,
    Mapping[Any, str],
    Collection[str] | None,
]
TimestampLabelOperation: TypeAlias = tuple[Raw, LabelPayload, dict[Any, str]]


class LabelImportService:
    """Service for handling label import operations.

    Encapsulates logic for mapping label files to data files, filtering
    and synchronizing events, and applying labels to ``Raw`` objects.
    Supports checked batch mapping and atomic label application.
    """

    def apply_labels_batch_checked(self, operations: list[LabelOperation]) -> int:
        """Apply a fully paired sequence batch with per-recording decisions."""
        if any(self._is_timestamp_labels(labels) for _, labels, _, _ in operations):
            raise AtomicLabelApplyError(
                operation_name="label batch",
                phase="preparation",
                cause=ValueError(
                    "A label batch cannot mix timestamp and sequence placement modes."
                ),
            )
        return self._apply_label_operations_atomically(
            operations, operation_name="sequence label batch"
        )

    @staticmethod
    def _is_timestamp_labels(labels: LabelPayload) -> bool:
        try:
            return len(labels) > 0 and isinstance(labels[0], dict)
        except (KeyError, TypeError):
            return False

    def apply_timestamp_labels_atomically(
        self,
        operations: Sequence[TimestampLabelOperation],
        *,
        operation_name: str = "reviewed timestamp label batch",
    ) -> int:
        """Stage every timestamp target, then commit through one strict path."""
        if not operations:
            return 0
        unsupported = [
            type(target).__name__
            for target, _labels, _mapping in operations
            if not isinstance(target, Raw)
        ]
        if unsupported:
            target_types = ", ".join(sorted(set(unsupported)))
            raise TypeError(
                "Atomic timestamp label application requires Raw targets; "
                f"received: {target_types}."
            )
        prepared: list[LabelOperation] = [
            (target, labels, mapping, None) for target, labels, mapping in operations
        ]
        return self._apply_label_operations_atomically(
            prepared,
            operation_name=operation_name,
        )

    @staticmethod
    def _copy_label_target(target: Any) -> Any:
        working = target.copy()
        if working is target or working.get_mne() is target.get_mne():
            raise RuntimeError("Label target copy retained the original data.")
        return working

    def _apply_label_operations_atomically(
        self,
        operations: list[LabelOperation],
        *,
        operation_name: str,
    ) -> int:
        snapshots = None
        staged = []
        try:
            for target, labels, mapping, selected in operations:
                working = self._copy_label_target(target)
                self.apply_labels_to_single_file(working, labels, mapping, selected)
                staged.append((target, working))

            # Commit only swaps references. Retain the original wrappers' state
            # before the first swap, even when several operations share a target.
            snapshots = [(target, copy(target)) for target, _ in staged]
            for target, working in staged:
                self._replace_raw_label_state(target, working)
        except Exception as exc:
            phase = "commit" if snapshots is not None else "preparation"
            if snapshots is not None:
                failures = self._rollback_label_states(snapshots)
                if failures:
                    raise AtomicLabelStateUnknownError(
                        operation_name=operation_name,
                        commit_error=exc,
                        rollback_failures=failures,
                    ) from exc
            logger.error(
                "Atomic %s %s failed: %s", operation_name, phase, exc, exc_info=True
            )
            raise AtomicLabelApplyError(
                operation_name=operation_name, phase=phase, cause=exc
            ) from exc
        return len(operations)

    def _rollback_label_states(
        self,
        snapshots: list[tuple[Any, Any]],
    ) -> list[AtomicLabelRollbackFailure]:
        failures: list[AtomicLabelRollbackFailure] = []
        for target, snapshot in snapshots:
            try:
                self._replace_raw_label_state(target, snapshot)
            except Exception as rollback_error:
                failure = AtomicLabelRollbackFailure(
                    target_path=self._label_target_path(target),
                    exception_type=type(rollback_error).__name__,
                    message=str(rollback_error),
                )
                failures.append(failure)
                logger.error(
                    "Failed to restore atomic label state for %s: %s",
                    failure.target_path,
                    rollback_error,
                    exc_info=True,
                )
        return failures

    @staticmethod
    def _label_target_path(target: Any) -> str:
        getter = getattr(target, "get_filepath", None)
        if callable(getter):
            try:
                return str(getter())
            except Exception:
                return f"<{type(target).__name__}>"
        return f"<{type(target).__name__}>"

    @staticmethod
    def _replace_raw_label_state(target: Any, source: Any) -> None:
        # The staged MNE already contains the intended events. A normal set_mne
        # would transfer the target's previous labels back into these epochs.
        target.set_mne_and_wipe_events(source.get_mne())
        target.raw_events = (
            source.raw_events.copy() if source.raw_events is not None else None
        )
        target.raw_event_id = (
            source.raw_event_id.copy() if source.raw_event_id is not None else None
        )
        target.set_labels_imported(source.is_labels_imported())

    def apply_labels_to_single_file(
        self,
        data: Any,
        labels: LabelPayload,
        mapping: Mapping[Any, str],
        selected_event_names: Collection[str] | None = None,
    ):
        """Apply labels to a single data object.

        Detects whether labels are in Timestamp Mode (list of dicts) or
        Sequence Mode (list of ints) and delegates accordingly.

        Args:
            data: Raw data object to apply labels to.
            labels: Labels to apply (ints for Sequence, dicts for Timestamp).
            mapping: Mapping from numeric label code to human-readable name.
            selected_event_names: Optional set of event names to filter by
                when creating events in Sequence Mode.

        """
        logger.info(
            f"Applying labels to {data.get_filename()}. Label count: {len(labels)}",
        )

        is_timestamp_mode = self._is_timestamp_labels(labels)

        selected_ids = None
        if not is_timestamp_mode and data.is_raw():
            # Row counts cannot distinguish trial starts, cues, and responses.
            # Raw sequence labels therefore require the reviewed target scope.
            selected_ids = self._resolve_raw_sequence_event_ids(
                data,
                selected_event_names,
            )
            logger.info(
                "Filtered IDs for %s: %s (from selected names: %s)",
                data.get_filename(),
                selected_ids,
                selected_event_names,
            )

        loader = EventLoader(data)
        loader.label_list = list(labels)
        if is_timestamp_mode:
            loader.create_event(mapping)
        else:
            loader.create_event(mapping, selected_event_ids=selected_ids)

        mark_gdf_rejected_trials(data)
        loader.apply()
        data.set_labels_imported(True)
        logger.info("Successfully applied labels to %s", data.get_filename())

    @staticmethod
    def _resolve_raw_sequence_event_ids(
        data: Any,
        selected_event_names: Collection[str] | None,
    ) -> list[int]:
        if not selected_event_names:
            raise ValueError(
                "Sequence labels require an explicit target EEG event set."
            )
        _events, event_id_map = data.get_event_list()
        if not event_id_map:
            raise ValueError(
                "Sequence label target EEG events cannot be resolved because "
                "the recording has no event-code mapping."
            )
        display_by_target: dict[str, str] = {}
        for display_value in sorted(
            {
                " ".join(str(item).strip().split())
                for item in selected_event_names
                if str(item).strip()
            },
            key=lambda value: (value.casefold(), value),
        ):
            display_by_target.setdefault(display_value.casefold(), display_value)
        normalized_targets = list(display_by_target)
        matches_by_target: dict[str, set[int]] = {
            target: set() for target in normalized_targets
        }
        for name, event_id in event_id_map.items():
            aliases = _event_selection_aliases(name, event_id)
            for target in normalized_targets:
                if target in aliases:
                    matches_by_target[target].add(event_id)

        missing = [
            target for target, event_ids in matches_by_target.items() if not event_ids
        ]
        if missing:
            raise ValueError(
                "Selected target EEG events were not found in the recording: "
                f"{', '.join(display_by_target[target] for target in missing)}."
            )
        ambiguous = [
            target
            for target, event_ids in matches_by_target.items()
            if len(event_ids) > 1
        ]
        if ambiguous:
            raise ValueError(
                "Selected target EEG events are ambiguous in the recording: "
                f"{', '.join(display_by_target[target] for target in ambiguous)}."
            )
        return sorted(
            {next(iter(event_ids)) for event_ids in matches_by_target.values()}
        )


def _event_selection_aliases(name: str, event_id: int) -> set[str]:
    text = " ".join(str(name or "").strip().split())
    aliases = {text.casefold(), str(event_id).casefold()}
    if not text:
        return aliases
    normalized = text.casefold()
    if normalized.startswith(
        (
            "stimulus/s",
            "response/r",
            "event/e",
            "annotation/",
            "trigger/",
        )
    ):
        match = re.search(r"\b\d+\b", text)
        if match:
            aliases.add(str(int(match.group(0))).casefold())
    return aliases
