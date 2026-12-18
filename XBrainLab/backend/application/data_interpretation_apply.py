"""Apply helpers for reviewed Data Interpretation candidates."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from XBrainLab.backend.dataset.recording import (
    Raw,
    normalize_source_content_identity,
)
from XBrainLab.backend.event_semantics import (
    internal_event_aliases,
    mark_gdf_rejected_trials,
    sorted_event_codes,
)
from XBrainLab.backend.exceptions import (
    AtomicLabelApplyError,
    AtomicLabelStateUnknownError,
)
from XBrainLab.backend.load_data import reviewed_labels
from XBrainLab.backend.load_data.bids import (
    bids_plan_for_target,
    prepare_bids_timestamp_rows_for_placement,
)
from XBrainLab.backend.load_data.bids_channels import apply_bids_channel_review
from XBrainLab.backend.load_data.candidate import InterpretationCandidate
from XBrainLab.backend.load_data.event_loader import timestamp_rows_from_sample_index
from XBrainLab.backend.load_data.internal_events import (
    resolve_run_event_mappings,
    reviewed_recording_events,
)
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
from .epoch_handoff import label_epoch_hint
from .errors import ApplicationError
from .results import ErrorType


class LabelImportRecorder(Protocol):
    def __call__(
        self,
        *,
        plan: LabelImportPlan,
        target_files: list[Any],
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

    recording: Raw
    path: str
    plan: dict[str, Any]
    class_map: dict[str, str]
    labels: Any


class DataInterpretationApplyService:
    """Apply reviewed metadata and label carriers to loaded EEG data."""

    def __init__(
        self,
        loaded_data: Sequence[Raw],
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
        paths = [self._data_filepath(row) for row in self._recordings]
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
            if values["subject"]:
                data.set_subject_name(values["subject"])
            if values["session"]:
                data.set_session_name(values["session"])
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
            path = self._path_key(self._data_filepath(data))
            identity = identity_by_path.get(path)
            if identity is None:
                if path in selected_paths:
                    raise ValueError(
                        "Reviewed EEG content identity is missing for a loaded file."
                    )
                continue
            data.set_source_content_identity(identity)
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
    ) -> dict[str, Any]:
        """Apply reviewed label carriers after interpretation apply."""
        if not candidate.label_carrier_plan:
            return {"status": "not_applicable", "reason": "No label carrier plan."}

        selection = reviewed_labels.placement_group(candidate)
        if isinstance(selection, str):
            return {"status": "failed", "reason": selection, "success_count": 0}
        mode, applicable = selection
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
                names = reviewed_labels.sequence_target_event_names(target.plan)
                selected_event_names.update(names)
                if len(label_map) > 1:
                    configs[file_mapping[target.path]] = {
                        "target_event_codes": sorted(names)
                    }
                operations.append(
                    (
                        target.recording,
                        target.labels,
                        reviewed_labels.import_mapping(target.class_map),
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
            label_configs=configs,
            mapping=dict(candidate.class_map),
            file_mapping=file_mapping,
            mode=mode,
            selected_event_names=selected_event_names,
        )
        record = self._record_label_import(
            plan=plan, target_files=target_files, success_count=count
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
                    reviewed_labels.class_map_for_target(candidate, run, plan),
                    label_map[carrier],
                )
            )
        return targets

    def _apply_reviewed_event_code_label_map(self, targets: list[_LabelTarget]) -> int:
        for target in targets:
            events, descriptions = reviewed_recording_events(target.recording.get_mne())
            mapping = reviewed_labels.import_mapping(target.class_map)
            target.recording.set_event(
                *reviewed_labels.remap_events_by_label_codes(
                    events, descriptions, target.labels, mapping
                )
            )
            target.recording.set_labels_imported(True)
        return len(targets)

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
            class_map = reviewed_labels.class_map_for_target(
                candidate,
                run_mappings.get(
                    normalized_path_identity(self._data_filepath(data)), {}
                ),
            )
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
                "event_label_aliases": internal_event_aliases(
                    selected_events, class_map
                ),
                "recommended_events": selected_events,
            }
            data.set_runtime_detail(EPOCH_HINT_KEY, hint)
            records.append(
                {"file": self._data_filepath(data), "source": hint["source"]}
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
                labels = reviewed_labels.event_code_rows(labels, carrier)
            elif mode == "sequence":
                labels = reviewed_labels.filter_reviewed_label_values(labels, carrier)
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
            labels = reviewed_labels.timestamp_rows(labels, plan)
            if str(plan.get("time_model") or "").strip().lower() == "sample_index":
                labels = timestamp_rows_from_sample_index(
                    labels,
                    sfreq=target.recording.get_sfreq(),
                    first_samp=int(
                        getattr(target.recording.get_mne(), "first_samp", 0)
                    ),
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
                    reviewed_labels.import_mapping(target.class_map),
                )
            )
        count = LabelImportService().apply_timestamp_labels_atomically(operations)
        return count, placement_records

    def _record_epoch_hints(
        self,
        candidate: InterpretationCandidate,
        targets: list[_LabelTarget],
        mode: str,
    ) -> None:
        for target in targets:
            target.recording.set_runtime_detail(
                EPOCH_HINT_KEY,
                label_epoch_hint(
                    target.plan,
                    candidate=candidate,
                    class_map=target.class_map,
                    labels=target.labels,
                    mode=mode,
                ),
            )

    @staticmethod
    def _path_key(path: str) -> str:
        if not path:
            return ""
        with contextlib.suppress(Exception):
            return str(Path(path).resolve())
        return str(path)
