"""Apply helpers for reviewed Data Interpretation candidates."""

from __future__ import annotations

import contextlib
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

import numpy as np

from XBrainLab.backend.dataset.recording import (
    SOURCE_CONTENT_IDENTITY_RUNTIME_KEY,
    normalize_source_content_identity,
)
from XBrainLab.backend.event_semantics import (
    mark_gdf_rejected_trials,
    sorted_event_codes,
)
from XBrainLab.backend.exceptions import (
    AtomicLabelApplyError,
    AtomicLabelStateUnknownError,
)
from XBrainLab.backend.load_data.bids import (
    bids_plan_for_target,
    prepare_bids_timestamp_rows_for_placement,
)
from XBrainLab.backend.load_data.bids_channels import apply_bids_channel_review
from XBrainLab.backend.load_data.candidate import InterpretationCandidate
from XBrainLab.backend.load_data.choices import carrier_targets, target_event_codes
from XBrainLab.backend.load_data.content_identity import assert_review_content_unchanged
from XBrainLab.backend.load_data.event_loader import timestamp_rows_from_sample_index
from XBrainLab.backend.load_data.event_values import (
    class_map_from_value_decisions,
    kept_label_decision,
    normalized_label_decisions,
)
from XBrainLab.backend.load_data.internal_events import resolve_run_event_mappings
from XBrainLab.backend.load_data.label_import import (
    LabelImportService,
    LabelOperation,
    TimestampLabelOperation,
)
from XBrainLab.backend.load_data.label_resource_reader import (
    AdmittedLabelResourceReader,
)
from XBrainLab.backend.load_data.pairing import resolve_label_file_pairing
from XBrainLab.backend.load_data.path_identity import (
    bind_file_choices,
    normalized_path_identity,
)
from XBrainLab.backend.utils.logger import logger

from .commands import LabelImportPlan
from .epoch_context import EPOCH_HINT_KEY
from .errors import ApplicationError
from .results import ErrorType


class LabelImportRecorder(Protocol):
    def __call__(
        self,
        *,
        plan: LabelImportPlan,
        mode: str,
        target_files: list[Any],
        file_mapping: dict[str, str],
        selected_event_names: set[str] | None,
        success_count: int,
    ) -> dict[str, Any] | None: ...


class TimestampLabelStateUnknownError(ApplicationError):
    """Non-recoverable application error for incomplete label rollback."""

    state_unknown = True

    def __init__(self, error: AtomicLabelStateUnknownError) -> None:
        rollback_failures = [
            {
                "target_path": failure.target_path,
                "exception_type": failure.exception_type,
                "message": failure.message,
            }
            for failure in error.rollback_failures
        ]
        super().__init__(
            message=str(error),
            error_type=ErrorType.INTERNAL,
            recoverable=False,
            diagnostics={
                "state_unknown": True,
                "retryable": False,
                "command_effect_may_have_applied": True,
                "operation_name": error.operation_name,
                "commit_error": str(error.commit_error),
                "commit_exception_type": type(error.commit_error).__name__,
                "rollback_failures": rollback_failures,
            },
        )


@dataclass
class _LabelTarget:
    """One recording and its own selection from a possibly shared carrier."""

    recording: Any
    path: str
    plan: dict[str, Any]
    class_map: dict[str, str]
    labels: Any


class DataInterpretationApplyService:
    """Apply reviewed metadata and label carriers to loaded EEG data."""

    def __init__(
        self,
        loaded_data: Sequence[Any],
        *,
        data_filepath: Callable[[Any], str],
        record_label_import: LabelImportRecorder,
    ) -> None:
        self._recordings = tuple(loaded_data)
        self._data_filepath = data_filepath
        self._record_label_import = record_label_import

    def apply_candidate_metadata_to_loaded_data(
        self,
        candidate: InterpretationCandidate,
    ) -> list[dict[str, str]]:
        """Mirror reviewed interpretation metadata onto loaded Raw wrappers."""
        paths = [self._safe_data_filepath(row) for row in self._recordings]
        metadata_by_path = bind_file_choices(
            {item.file: item for item in candidate.metadata}, paths
        )
        updated: list[dict[str, str]] = []
        for filepath, data in zip(paths, self._recordings, strict=True):
            metadata = metadata_by_path.get(filepath)
            if metadata is None:
                continue

            values = {
                "subject": str(metadata.subject.value or ""),
                "session": str(metadata.session.value or ""),
                "task": str(metadata.task.value or ""),
                "run": str(metadata.run.value or ""),
            }
            if values["subject"] and hasattr(data, "set_subject_name"):
                data.set_subject_name(values["subject"])
            if values["session"] and hasattr(data, "set_session_name"):
                data.set_session_name(values["session"])
            if hasattr(data, "set_runtime_detail"):
                data.set_runtime_detail("data_interpretation_metadata", values)
            updated.append({"file": Path(filepath).name, **values})

        return updated

    def bind_source_content_identity(
        self,
        candidate: InterpretationCandidate,
    ) -> list[dict[str, Any]]:
        """Attach reviewed EEG byte identities without rereading source files."""
        files = candidate.content_identity.get("files")
        if not isinstance(files, list):
            return []
        selected_paths = {self._path_key(item) for item in candidate.selected_eeg_files}
        identity_by_path: dict[str, dict[str, Any]] = {}
        for item in files:
            if not isinstance(item, dict) or item.get("role") != "selected_eeg":
                continue
            path = self._path_key(str(item.get("path") or ""))
            if not path:
                raise ValueError("Reviewed EEG content identity is invalid.")
            try:
                identity_by_path[path] = normalize_source_content_identity(
                    {
                        "algorithm": "sha256",
                        "sha256": item.get("sha256"),
                        "file_bytes": item.get("file_bytes"),
                    }
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("Reviewed EEG content identity is invalid.") from exc

        bound: list[dict[str, Any]] = []
        for data in self._recordings:
            path = self._path_key(self._safe_data_filepath(data))
            identity = identity_by_path.get(path)
            if identity is None:
                if path in selected_paths:
                    raise ValueError(
                        "Reviewed EEG content identity is missing for a loaded file."
                    )
                continue
            typed_setter = getattr(data, "set_source_content_identity", None)
            if callable(typed_setter):
                typed_setter(identity)
            else:
                setter = getattr(data, "set_runtime_detail", None)
                if not callable(setter):
                    raise TypeError(
                        "Loaded EEG data cannot retain its reviewed content identity."
                    )
                setter(SOURCE_CONTENT_IDENTITY_RUNTIME_KEY, identity)
            bound.append({"file": Path(path).name, **identity})
        return bound

    def apply_bids_channels(
        self,
        candidate: InterpretationCandidate,
    ) -> list[dict[str, Any]]:
        """Apply exact local BIDS channels.tsv types, units, and status."""
        review = candidate.bids.get("channel_review")
        if not isinstance(review, dict):
            return []
        return apply_bids_channel_review(
            review=review,
            loaded_data=list(self._recordings),
            data_filepath=self._data_filepath,
        )

    def apply_label_carriers(
        self,
        candidate: InterpretationCandidate,
        label_resources: AdmittedLabelResourceReader | None = None,
        *,
        recheck_content_identity: bool = True,
    ) -> dict[str, Any]:
        """Apply reviewed label carriers after interpretation apply."""
        if not candidate.label_carrier_plan:
            return {"status": "not_applicable", "reason": "No label carrier plan."}

        not_ready = self._not_ready_label_plans(candidate.label_carrier_plan)
        if not_ready:
            return {
                "status": "failed",
                "reason": (
                    "Label placement is not ready: "
                    + "; ".join(self._label_plan_name(item) for item in not_ready)
                    + "."
                ),
                "success_count": 0,
            }

        groups: dict[str, list[dict[str, Any]]] = {}
        for item in candidate.label_carrier_plan:
            # Conflicting run meanings intentionally leave the global map empty.
            placement = self._automatic_label_mode(
                item, self._class_map_for_target(candidate, {}, item)
            )
            if placement is not None:
                groups.setdefault(placement, []).append(item)
        if not groups:
            return {
                "status": "failed",
                "reason": ("No reviewed label carrier is safe to apply automatically."),
                "success_count": 0,
            }

        if len(groups) > 1:
            return {
                "status": "failed",
                "reason": (
                    "Reviewed label carriers use mixed placement modes. "
                    "Import one placement mode at a time or remap labels first."
                ),
                "success_count": 0,
            }

        ((mode, applicable),) = groups.items()
        if label_resources is None:
            raise ValueError(
                "Reviewed external labels require an admitted bounded reader."
            )

        if not self._recordings:
            return {
                "status": "skipped",
                "reason": "Automatic label application found no loaded EEG files.",
            }

        paths = [self._data_filepath(target) for target in self._recordings]
        pairing = resolve_label_file_pairing(applicable, paths)
        if not pairing.complete:
            return {"status": "skipped", "reason": pairing.blocking_reason()}
        file_mapping = pairing.file_mapping
        try:
            if recheck_content_identity:
                self._assert_reviewed_label_content_is_current(candidate)
            return self._apply_paired_labels(
                candidate, applicable, mode, file_mapping, label_resources
            )
        except AtomicLabelStateUnknownError as exc:
            raise TimestampLabelStateUnknownError(exc) from exc
        except AtomicLabelApplyError as exc:
            logger.error(
                "Atomic reviewed label application failed during %s.",
                exc.phase,
                exc_info=True,
            )
            return {
                "status": "failed",
                "reason": exc.user_message,
                "success_count": 0,
                "failure": {
                    "code": exc.error_code,
                    "phase": exc.phase,
                    "recoverable": exc.recoverable,
                    "state_unknown": exc.state_unknown,
                },
            }
        except Exception as exc:
            logger.error(
                "Failed to apply reviewed label carrier %s: %s",
                ", ".join(file_mapping.values()),
                exc,
                exc_info=True,
            )
            return {"status": "failed", "reason": str(exc), "success_count": 0}

    def _apply_paired_labels(
        self,
        candidate: InterpretationCandidate,
        applicable: list[dict[str, Any]],
        mode: str,
        file_mapping: dict[str, str],
        label_resources: AdmittedLabelResourceReader,
    ) -> dict[str, Any]:
        target_files = list(self._recordings)
        label_map = self._load_reviewed_label_map(applicable, mode, label_resources)
        targets = self._label_targets(candidate, applicable, file_mapping, label_map)
        selected_event_names: set[str] | None = None
        configs: dict[str, dict[str, Any]] = {}
        bids_placement: list[dict[str, Any]] = []
        if mode == "event_code":
            count = self._apply_reviewed_event_code_label_map(targets)
        elif mode == "sequence":
            operations: list[LabelOperation] = []
            selected_event_names = set()
            for target in targets:
                names = self._sequence_target_event_names(target.plan)
                selected_event_names.update(names)
                if len(label_map) > 1:
                    configs[file_mapping[target.path]] = {
                        "target_event_codes": sorted(names)
                    }
                operations.append(
                    (
                        target.recording,
                        target.labels,
                        self._label_import_mapping_from_class_map(target.class_map),
                        names,
                    )
                )
            count = LabelImportService().apply_labels_batch_checked(operations)
        else:
            count, bids_placement = self._apply_reviewed_timestamp_label_map(targets)
        if count != len(target_files):
            raise ValueError(
                f"Applied labels to {count}/{len(target_files)} mapped EEG file(s)."
            )
        label_carriers = sorted(label_map)
        plan = LabelImportPlan(
            target_indices=list(range(len(target_files))),
            label_paths=label_carriers,
            label_configs=configs,
            mapping=dict(candidate.class_map),
            file_mapping=file_mapping,
            mode=mode,
        )
        record = self._record_label_import(
            plan=plan,
            mode=mode,
            target_files=target_files,
            file_mapping=file_mapping,
            selected_event_names=selected_event_names,
            success_count=count,
        )
        self._record_epoch_hints(candidate, targets, mode)
        result = {
            "status": "applied",
            "success_count": int(count),
            "mode": mode,
            "label_import": record or {},
            "label_carrier": label_carriers[0],
            "label_carriers": label_carriers,
        }
        if mode == "timestamp":
            result["bids_placement"] = bids_placement
        return result

    @staticmethod
    def _assert_reviewed_label_content_is_current(
        candidate: InterpretationCandidate,
    ) -> None:
        if not candidate.content_identity:
            return
        assert_review_content_unchanged(
            expected=candidate.content_identity,
            label_carrier_plan=candidate.label_carrier_plan,
            selected_eeg_files=candidate.selected_eeg_files,
            class_map=candidate.class_map,
            event_roles=candidate.event_roles,
            run_event_mappings=candidate.run_event_mappings,
            candidate_id=candidate.candidate_id,
        )

    @classmethod
    def _not_ready_label_plans(
        cls,
        label_plans: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for plan in label_plans:
            review = plan.get("placement_review")
            status = (
                str(review.get("status") or "").strip()
                if isinstance(review, dict)
                else ""
            )
            unresolved_sequence_target = (
                str(plan.get("time_model") or "").strip().lower() == "trial_order"
                and str(plan.get("placement_method") or "").strip().lower()
                in {"", "eeg_event"}
                and not cls._sequence_target_event_names(plan)
            )
            if status != "ready" or unresolved_sequence_target:
                result.append(plan)
        return result

    @staticmethod
    def _label_plan_name(plan: dict[str, Any]) -> str:
        name = str(plan.get("name") or "").strip()
        if name:
            return name
        path = str(plan.get("path") or "").strip()
        return Path(path).name if path else "unnamed label carrier"

    def _label_targets(
        self,
        candidate: InterpretationCandidate,
        plans: list[dict[str, Any]],
        file_mapping: dict[str, str],
        label_map: dict[str, Any],
    ) -> list[_LabelTarget]:
        by_path = {str(plan["path"]).strip(): plan for plan in plans}
        carriers = {
            normalized_path_identity(path): carrier
            for path, carrier in file_mapping.items()
        }
        selected = {
            normalized_path_identity(path): path
            for path in candidate.selected_eeg_files
        }
        runs = resolve_run_event_mappings(
            candidate.selected_eeg_files,
            candidate.run_event_mappings,
            metadata=candidate.metadata,
            carrier_targets={
                path: carriers[key] for key, path in selected.items() if key in carriers
            },
            label_carriers=candidate.label_carriers,
        )
        targets = []
        for recording in self._recordings:
            path = self._data_filepath(recording)
            carrier = file_mapping[path]
            plan = bids_plan_for_target(by_path[carrier], path)
            run = runs.get(selected.get(normalized_path_identity(path), ""), {})
            targets.append(
                _LabelTarget(
                    recording,
                    path,
                    plan,
                    self._class_map_for_target(candidate, run, plan),
                    label_map[carrier],
                )
            )
        return targets

    def _apply_reviewed_event_code_label_map(self, targets: list[_LabelTarget]) -> int:
        for target in targets:
            events, _event_id = target.recording.get_event_list()
            mapping = self._label_import_mapping_from_class_map(target.class_map)
            target.recording.set_event(
                *self._remap_events_by_label_codes(events, target.labels, mapping)
            )
            setter = getattr(target.recording, "set_labels_imported", None)
            if callable(setter):
                setter(True)
        return len(targets)

    def _event_code_rows(
        self, loaded: Any, carrier: dict[str, Any]
    ) -> list[dict[str, str]]:
        if not isinstance(loaded, list) or not all(
            isinstance(row, dict) for row in loaded
        ):
            raise ValueError("Event-code label carrier did not produce row records.")
        rows = []
        for item in loaded:
            code = str(item.get("onset") or "").strip()
            label = str(item.get("label") or "").strip()
            if code and label:
                rows.append({"event_code": code, "label": label})
        rows = self._filter_reviewed_label_values(rows, carrier)
        if not rows:
            raise ValueError("Event-code label carrier contains no usable rows.")
        return rows

    @staticmethod
    def _remap_events_by_label_codes(
        events: Any,
        code_rows: list[dict[str, str]],
        mapping: dict[Any, str],
    ) -> tuple[Any, dict[str, int]]:
        code_to_label: dict[str, str] = {}
        for row in code_rows:
            code = str(row.get("event_code") or "").strip()
            label = str(row.get("label") or "").strip()
            if not code or not label:
                continue
            existing = code_to_label.get(code)
            if existing is not None and existing != label:
                raise ValueError(f"Event code {code} maps to multiple labels.")
            code_to_label[code] = label
        selected_rows: list[Any] = []
        event_id: dict[str, int] = {}
        for row in events:
            event_code = str(row[-1]).strip()
            if event_code not in code_to_label:
                continue
            label_value = code_to_label[event_code]
            display_name = str(mapping.get(label_value, label_value)).strip()
            updated = row.copy()
            updated[-1] = event_id.setdefault(display_name, len(event_id) + 1)
            selected_rows.append(updated)
        if not selected_rows:
            raise ValueError("No EEG events matched reviewed event-code labels.")
        return np.asarray(selected_rows, dtype=events.dtype), event_id

    def record_internal_epoch_hints(
        self,
        candidate: InterpretationCandidate,
    ) -> list[dict[str, Any]]:
        """Persist internal-event class choices for later epoch setup."""
        if candidate.label_carrier_plan or not (
            candidate.class_map or candidate.run_event_mappings
        ):
            return []
        if (
            str(candidate.choices.get("label_carrier") or "").strip()
            != "embedded_events"
            and "internal_events" not in candidate.event_roles
        ):
            return []
        selected_events = self._internal_epoch_event_codes(candidate)
        run_mappings = {
            normalized_path_identity(path): mapping
            for path, mapping in resolve_run_event_mappings(
                candidate.selected_eeg_files,
                candidate.run_event_mappings,
                metadata=candidate.metadata,
            ).items()
        }
        records: list[dict[str, Any]] = []
        for data in self._recordings:
            mark_gdf_rejected_trials(data)
            setter = getattr(data, "set_runtime_detail", None)
            if not callable(setter):
                continue
            class_map = self._class_map_for_target(
                candidate,
                run_mappings.get(
                    normalized_path_identity(self._data_filepath(data)), {}
                ),
            )
            event_label_aliases = {
                event_code: str(class_map.get(event_code) or event_code).strip()
                for event_code in selected_events
                if str(class_map.get(event_code) or event_code).strip()
            }
            hint = {
                "source": "Labels inside EEG files",
                "placement_method": "internal_events",
                "label_field": "Internal event",
                "time_field": "Event onset",
                "duration_field": "",
                "time_model": "sample_index_or_annotation_time",
                "granularity": "trial_or_event",
                "class_map": class_map,
                "event_roles": dict(candidate.event_roles),
                "event_label_aliases": event_label_aliases,
                "recommended_events": selected_events,
            }
            setter(EPOCH_HINT_KEY, hint)
            records.append(
                {"file": self._safe_data_filepath(data), "source": hint["source"]}
            )
        return records

    @staticmethod
    def _internal_epoch_event_codes(candidate: InterpretationCandidate) -> list[str]:
        selection = dict(candidate.internal_event_selection or {})
        values = selection.get("label_event_codes")
        if not isinstance(values, (list, tuple, set)):
            values = [
                code
                for mapping in candidate.run_event_mappings.values()
                for code in mapping
            ] or candidate.class_map.keys()

        return sorted_event_codes(values)

    def _load_reviewed_label_map(
        self,
        label_plans: list[dict[str, Any]],
        mode: str,
        label_resources: AdmittedLabelResourceReader,
    ) -> dict[str, Any]:
        label_map: dict[str, Any] = {}
        for carrier in label_plans:
            carrier_path = str(carrier.get("path") or "").strip()
            label_field = str(carrier.get("selected_label_field") or "").strip()
            anchor = str(carrier.get("selected_anchor") or "").strip()
            needs_anchor = mode != "sequence"
            if not carrier_path or not label_field or (needs_anchor and not anchor):
                if mode == "event_code":
                    raise ValueError(
                        "Reviewed event-code label carrier is missing "
                        "code or label field."
                    )
                raise ValueError(
                    "Reviewed label carrier is missing label field or anchor.",
                )
            labels = label_resources.load(carrier_path)
            if mode == "event_code":
                labels = self._event_code_rows(labels, carrier)
            elif mode == "sequence":
                labels = self._filter_reviewed_label_values(labels, carrier)
            label_map[carrier_path] = labels
        return label_map

    def _apply_reviewed_timestamp_label_map(
        self, targets: list[_LabelTarget]
    ) -> tuple[int, list[dict[str, Any]]]:
        placement_records: list[dict[str, Any]] = []
        operations: list[TimestampLabelOperation] = []
        for target in targets:
            plan = target.plan
            labels, placement_record = prepare_bids_timestamp_rows_for_placement(
                target.labels, plan
            )
            labels = self._timestamp_rows_with_value_decisions(
                self._timestamp_row_records(labels), plan
            )
            if str(plan.get("time_model") or "").strip().lower() == "sample_index":
                labels = timestamp_rows_from_sample_index(
                    labels,
                    sfreq=self._target_sample_frequency(target.recording),
                    first_samp=self._target_first_sample(target.recording),
                    sample_index_base=str(plan.get("sample_index_base") or ""),
                    sample_index_origin=str(plan.get("sample_index_origin") or ""),
                )
            target.labels = labels
            if placement_record is not None:
                placement_records.append(placement_record)
            operations.append(
                (
                    target.recording,
                    labels,
                    self._label_import_mapping_from_class_map(target.class_map),
                )
            )
        count = LabelImportService().apply_timestamp_labels_atomically(operations)
        return count, placement_records

    @staticmethod
    def _timestamp_row_records(labels: Any) -> list[dict[str, Any]]:
        if isinstance(labels, list):
            if not all(isinstance(item, dict) for item in labels):
                raise ValueError("Timestamp label payload contains a non-row value.")
            return labels
        array = np.asarray(labels)
        if array.ndim != 2 or array.shape[1] != 3:
            raise ValueError("Sample-anchored labels are not MNE event rows.")
        return [
            {
                "onset": DataInterpretationApplyService._python_scalar(row[0]),
                "duration": 0.0,
                "label": DataInterpretationApplyService._python_scalar(row[2]),
            }
            for row in array
        ]

    @staticmethod
    def _timestamp_rows_with_value_decisions(
        labels: list[dict[str, Any]],
        plan: dict[str, Any],
    ) -> list[dict[str, Any]]:
        raw_decisions = plan.get("value_decisions")
        if not isinstance(raw_decisions, dict):
            return [dict(row) for row in labels]
        decisions = normalized_label_decisions(raw_decisions)
        enriched: list[dict[str, Any]] = []
        for item in labels:
            decision = kept_label_decision(item.get("label"), decisions)
            if decision is None:
                continue
            row_index = len(enriched) + 1
            row = dict(item)
            use_as_class = decision.get("use_as_class")
            if not isinstance(use_as_class, bool):
                raise ValueError(
                    f"Timestamp label row {row_index} has no class-use decision.",
                )
            row["role"] = str(decision.get("role") or "unknown")
            row["use_as_class"] = use_as_class
            if use_as_class:
                class_name = str(decision.get("class_name") or "").strip()
                if not class_name:
                    raise ValueError(
                        f"Timestamp label row {row_index} has no reviewed class name.",
                    )
                row["class_name"] = class_name
            enriched.append(row)
        return enriched

    @staticmethod
    def _python_scalar(value: Any) -> Any:
        return value.item() if isinstance(value, np.generic) else value

    @staticmethod
    def _target_sample_frequency(target: Any) -> float:
        getter = getattr(target, "get_sfreq", None)
        if callable(getter):
            value = getter()
            if value:
                return float(cast(Any, value))
        get_mne = getattr(target, "get_mne", None)
        if callable(get_mne):
            mne_obj = get_mne()
            info = getattr(mne_obj, "info", {}) or {}
            value = info.get("sfreq") if isinstance(info, dict) else None
            if value:
                return float(cast(Any, value))
        raise ValueError("EEG sample frequency is required for sample-index labels.")

    @staticmethod
    def _target_first_sample(target: Any) -> int:
        get_mne = getattr(target, "get_mne", None)
        if not callable(get_mne):
            return 0
        mne_obj = get_mne()
        value = getattr(mne_obj, "first_samp", 0)
        if isinstance(value, int):
            return value
        if isinstance(value, np.integer):
            return int(value)
        return 0

    def _record_epoch_hints(
        self,
        candidate: InterpretationCandidate,
        targets: list[_LabelTarget],
        mode: str,
    ) -> None:
        for target in targets:
            setter = getattr(target.recording, "set_runtime_detail", None)
            if callable(setter):
                setter(
                    EPOCH_HINT_KEY,
                    self._epoch_hint_from_label_plan(
                        target.plan,
                        candidate=candidate,
                        class_map=target.class_map,
                        labels=target.labels,
                        mode=mode,
                    ),
                )

    def _epoch_hint_from_label_plan(
        self,
        plan: dict[str, Any],
        *,
        candidate: InterpretationCandidate,
        class_map: dict[str, str],
        labels: Any,
        mode: str,
    ) -> dict[str, Any]:
        bids_duration_evidence = self._bids_duration_epoch_evidence(plan)
        bids_duration_stats = (
            None
            if bids_duration_evidence is None
            else bids_duration_evidence["duration_stats"]
        )
        hint: dict[str, Any] = {
            "source": self._epoch_hint_source(plan, candidate=candidate),
            "placement_method": str(plan.get("placement_method") or "").strip(),
            "label_field": str(plan.get("selected_label_field") or "").strip(),
            "time_field": str(plan.get("selected_anchor") or "").strip(),
            "duration_field": str(plan.get("selected_duration_field") or "").strip(),
            "time_model": str(plan.get("time_model") or "").strip(),
            "granularity": str(plan.get("granularity") or "").strip(),
            "class_map": class_map,
            "event_roles": dict(candidate.event_roles),
            "recommended_events": [str(value) for value in class_map.values()],
            "duration_stats": (
                bids_duration_stats
                if bids_duration_stats is not None
                else self._duration_stats_from_loaded_labels(labels)
                or dict(plan.get("selected_duration_stats") or {})
            ),
            "label_import_mode": mode,
        }
        bids_review = plan.get("bids_event_review")
        if not isinstance(bids_review, dict):
            return hint
        placement = bids_review.get("placement")
        if not isinstance(placement, dict):
            return hint
        if bids_duration_evidence is not None:
            hint.update(bids_duration_evidence)
        hint["excluded_event_count"] = int(placement.get("excluded_event_count", 0))
        return hint

    @staticmethod
    def _epoch_hint_source(
        plan: dict[str, Any],
        *,
        candidate: InterpretationCandidate,
    ) -> str:
        if (
            candidate.source_kind == "bids"
            and str(plan.get("format") or "") == "BIDS events"
        ):
            return "BIDS events.tsv"
        return "Loaded label file"

    @staticmethod
    def _duration_stats_from_loaded_labels(labels: Any) -> dict[str, Any]:
        if not isinstance(labels, list):
            return {}
        values: list[float] = []
        for item in labels:
            if not isinstance(item, dict) or "duration" not in item:
                continue
            try:
                value = float(item["duration"])
            except (TypeError, ValueError):
                continue
            values.append(value)
        return DataInterpretationApplyService._duration_stats_from_values(values)

    @staticmethod
    def _bids_duration_epoch_evidence(
        plan: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Build internally consistent duration evidence for selected class rows."""
        review = plan.get("bids_event_review")
        if not isinstance(review, dict):
            return None
        row_evidence = review.get("row_evidence")
        if not isinstance(row_evidence, list):
            row_evidence = []
        values: list[float] = []
        selected_count = 0
        unknown_rows: list[int] = []
        for row in row_evidence:
            if not isinstance(row, dict) or row.get("placement_status") != "usable":
                continue
            value_decision = row.get("value_decision")
            if (
                not isinstance(value_decision, dict)
                or value_decision.get("use_as_class") is not True
            ):
                continue
            selected_count += 1
            if row.get("duration_provenance") == "known":
                raw = row.get("placement_duration_seconds", row.get("raw_duration"))
                with contextlib.suppress(TypeError, ValueError):
                    value = float(cast(Any, raw))
                    if math.isfinite(value):
                        values.append(value)
                        continue
            if row.get("row") is not None:
                unknown_rows.append(int(row["row"]))
        return {
            "duration_stats": (
                DataInterpretationApplyService._duration_stats_from_values(values)
            ),
            "placement_event_count": selected_count,
            "unknown_duration_count": selected_count - len(values),
            "unknown_duration_rows": unknown_rows,
        }

    @staticmethod
    def _duration_stats_from_values(values: list[float]) -> dict[str, Any]:
        if not values:
            return {}
        counts: dict[str, int] = {}
        for value in values:
            key = f"{value:g}"
            counts[key] = counts.get(key, 0) + 1
        return {
            "row_count": len(values),
            "value_counts": dict(sorted(counts.items())),
            "numeric_count": len(values),
            "min": min(values),
            "max": max(values),
        }

    @staticmethod
    def _class_map_for_target(
        candidate: InterpretationCandidate,
        run_mapping: dict[str, str],
        plan: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        if isinstance(plan, dict) and isinstance(plan.get("value_decisions"), dict):
            return class_map_from_value_decisions(plan["value_decisions"])
        result = dict(candidate.class_map)
        if isinstance(plan, dict):
            plan_mapping = plan.get("run_class_map")
            if isinstance(plan_mapping, dict):
                reviewed_mapping = {
                    str(key): str(value)
                    for key, value in plan_mapping.items()
                    if str(key).strip() and str(value).strip()
                }
                if isinstance(plan.get("bids_event_review"), dict):
                    result = reviewed_mapping
                else:
                    result.update(reviewed_mapping)
        result.update(run_mapping)
        return result

    @staticmethod
    def _filter_reviewed_label_values(
        labels: Any,
        plan: dict[str, Any],
    ) -> Any:
        decisions = plan.get("value_decisions")
        if not isinstance(decisions, dict):
            return labels

        normalized = normalized_label_decisions(decisions)

        def is_kept(item: Any) -> bool:
            raw_value: Any = item
            if isinstance(item, dict):
                raw_value = item.get("label")
            elif isinstance(item, (list, tuple, np.ndarray)):
                if len(item) == 0:
                    raise ValueError("Reviewed label row is empty.")
                raw_value = item[-1]
            return kept_label_decision(raw_value, normalized) is not None

        if isinstance(labels, np.ndarray):
            if labels.ndim == 0:
                return labels if is_kept(labels.item()) else labels.reshape(-1)[:0]
            mask = np.asarray([is_kept(item) for item in labels], dtype=bool)
            return labels[mask]
        if isinstance(labels, list):
            return [item for item in labels if is_kept(item)]
        if isinstance(labels, tuple):
            return tuple(item for item in labels if is_kept(item))
        raise ValueError("Reviewed label payload has an unsupported value shape.")

    @staticmethod
    def _sequence_target_event_names(plan: dict[str, Any]) -> set[str]:
        codes = carrier_targets(plan.get("selected_target_event_codes"))
        return set(
            target_event_codes(
                [c for c in codes if c != "trial order"], plan.get("selected_anchor")
            )
        )

    def _safe_data_filepath(self, data: Any) -> str:
        with contextlib.suppress(Exception):
            return str(self._data_filepath(data))
        return str(getattr(data, "filepath", ""))

    @staticmethod
    def _path_key(path: str) -> str:
        if not path:
            return ""
        with contextlib.suppress(Exception):
            return str(Path(path).resolve())
        return str(path)

    @staticmethod
    def _automatic_label_mode(
        plan: dict[str, Any], class_map: dict[str, str]
    ) -> str | None:
        """Select the placement allowed by the reviewed carrier and time model."""
        if not str(plan.get("selected_label_field") or "").strip():
            return None
        carrier = str(plan.get("format") or "").strip()
        placement = str(plan.get("placement_method") or "").strip().lower()
        anchor = str(plan.get("selected_anchor") or "").strip()
        time_model = str(plan.get("time_model") or "").strip().lower()
        table = carrier in {"BIDS events", "CSV", "TSV"}
        mat = carrier in {"MAT", "MAT labels"}
        if table and anchor:
            if placement == "event_code":
                return "event_code" if class_map else None
            if time_model in {"seconds", "relative_time", "sample_index"}:
                return "timestamp"

        if (
            not class_map
            or str(plan.get("granularity") or "").strip().lower() != "trial"
        ):
            return None
        if mat and anchor and time_model == "sample_index":
            return "anchored"
        if (
            (table or mat or carrier == "TXT")
            and placement in {"", "eeg_event"}
            and time_model == "trial_order"
            and DataInterpretationApplyService._sequence_target_event_names(plan)
        ):
            return "sequence"
        return None

    @staticmethod
    def _label_import_mapping_from_class_map(
        class_map: dict[str, str],
    ) -> dict[Any, str]:
        # Text carriers keep exact categories (including "01"). MAT payloads
        # can carry the same canonical decimal keys as numeric scalars.
        mapping: dict[Any, str] = dict(class_map)
        for key, value in class_map.items():
            with contextlib.suppress(ValueError):
                code = int(key)
                if str(code) == key:
                    mapping[code] = value
        return mapping
