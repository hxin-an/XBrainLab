"""Dataset-generation command handlers for the application command spine."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from itertools import islice
from typing import Any, NoReturn

from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.splitting.allocation import generated_datasets
from XBrainLab.backend.splitting.audit import (
    SplitAuditResult,
    audit_generated_splits,
    materialization_digest,
    split_preview_rows,
    split_protocols_for_config,
)
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import (
    SplitByType,
    SplitUnit,
    TrainingType,
)
from XBrainLab.backend.training.state import TrainingPipelineMutationBoundary

from ..splitting.specification import DatasetSplitRule, DatasetSplitSpecification
from .commands import (
    ClearDatasetsCommand,
    Command,
    SaveDatasetSplitCommand,
)
from .dataset_split_preview import DatasetSplitPreviewReceipt
from .errors import ApplicationError, PreconditionError, map_exception
from .pipeline_transaction import (
    DatasetPublicationSnapshot,
    PipelineStateTransaction,
    restore_after_failure,
)
from .results import ErrorType, HandlerResult
from .state import DatasetSplitLifecycle, DatasetStateSnapshot
from .training_runtime import is_stale_pipeline_boundary_error

_UNOBSERVED_EPOCH = object()
_MAX_FAILED_AUDIT_ISSUES = 20
_MAX_FAILED_AUDIT_INDICES = 10
_MAX_FAILED_DETAIL_ITEMS = 10


@dataclass(frozen=True)
class _SavedSplit:
    specification: DatasetSplitSpecification
    fingerprint: str
    epoch_revision: int
    receipt: DatasetSplitPreviewReceipt | None

    def preview_summary(self) -> dict[str, Any]:
        # Commands and detached snapshots may carry mutable extension values.
        return deepcopy(self.receipt.summary_payload()) if self.receipt else {}


@dataclass(frozen=True)
class _ActiveSplit:
    protocol: str
    fingerprint: str
    epoch_revision: int
    dataset_identity: tuple[tuple[int, int, int, int, int, int], ...]
    summary: dict[str, Any]


@dataclass(frozen=True)
class PreparedDatasetSplitCandidate:
    """Audited split candidate held privately until training admission succeeds."""

    candidate_id: str
    fingerprint: str
    epoch_revision: int
    training_boundary: TrainingPipelineMutationBoundary | None
    previous_publication: DatasetPublicationSnapshot
    candidate_publication: DatasetPublicationSnapshot
    previous_trainer_startup_snapshot: Any | None
    previous_active_split: _ActiveSplit | None
    protocol: str
    summary: dict[str, Any]
    already_committed: bool = False

    @property
    def datasets(self) -> tuple[Any, ...]:
        return self.candidate_publication.datasets

    def _diagnostics(self, *, trainer_retired: bool) -> dict[str, Any]:
        audit = self.summary.get("audit")
        return {
            "candidate_id": self.candidate_id,
            "materialized": not self.already_committed,
            "cache_reused": self.already_committed,
            "dataset_count": len(self.datasets),
            "trainer_retired": trainer_retired,
            "protocol": self.protocol,
            "split_audit": deepcopy(audit) if isinstance(audit, dict) else {},
            "split_epoch_revision": self.epoch_revision,
            "split_specification_fingerprint": self.fingerprint,
            "split_summary": deepcopy(self.summary),
        }


class DatasetGenerationCommandService:
    """Handle dataset generation, split auditing, and dataset cleanup commands."""

    def __init__(
        self,
        *,
        study: Any,
        training: Any,
        has_trainer: Callable[[], bool],
        pipeline_transaction: PipelineStateTransaction | None = None,
        get_publication_generation: Callable[[], int] | None = None,
    ) -> None:
        self.study = study
        self.training = training
        self._has_trainer = has_trainer
        self._pipeline_transaction = pipeline_transaction or PipelineStateTransaction(
            study,
        )
        self._get_publication_generation = get_publication_generation
        self._observed_epoch: Any = _UNOBSERVED_EPOCH
        self._epoch_revision = 0
        self._saved_split: _SavedSplit | None = None
        self._active_split: _ActiveSplit | None = None
        self._prepared_candidate: PreparedDatasetSplitCandidate | None = None
        self._materializing_key: tuple[int, str] | None = None
        self._last_split_attempt: dict[str, Any] = {}

    def adopt_study_split(self, source: DatasetGenerationCommandService) -> None:
        """Bind only committed split decisions to the transferred epoch and masks."""
        source._observe_epoch()
        saved = source._saved_split
        if (
            self.study.epoch_data is not source._observed_epoch
            or source._prepared_candidate is not None
            or source._materializing_key is not None
            or source._last_split_attempt
            or (
                self.study.datasets
                and (
                    saved is None
                    or source._matching_active(saved, self.study.datasets) is None
                )
            )
        ):
            raise PreconditionError(
                "The working session has an unverified dataset split."
            )
        self._observed_epoch = source._observed_epoch
        self._epoch_revision = source._epoch_revision
        self._saved_split = source._saved_split
        self._active_split = source._active_split

    def handle_save_dataset_split(self, command: Command) -> HandlerResult:
        if not isinstance(command, SaveDatasetSplitCommand):
            raise TypeError("Invalid command for configure_dataset_split")
        specification = _specification_from_command(command)
        config = specification.to_config()
        receipt = self._validated_receipt(
            command.preview_receipt, specification=specification
        )
        epoch_revision = self._observe_epoch()
        fingerprint = specification.fingerprint
        saved = _SavedSplit(specification, fingerprint, epoch_revision, receipt)
        datasets = self.study.datasets
        reuse_verified = self._matching_active(saved, datasets) is not None
        cached = self._prepared_candidate
        if cached is not None and not self._candidate_matches_current_state(
            cached, saved
        ):
            cached = None
        # A new review can describe different rows even when the split configuration
        # is unchanged. Check before publishing it or retiring the prior decision.
        if reuse_verified:
            _require_preview_evidence_matches(receipt, datasets, config)
        elif cached is not None:
            _require_preview_evidence_matches(receipt, cached.datasets, config)
        self._saved_split = saved
        self._prepared_candidate = cached
        self._last_split_attempt = {}
        return (
            "Data splitting specification saved.",
            {
                "split_specification": specification.to_payload(),
                "split_specification_fingerprint": fingerprint,
                "split_epoch_revision": epoch_revision,
                "split_preview_summary": saved.preview_summary(),
                "materialized": reuse_verified,
                "verified_split_reused": reuse_verified,
                "existing_dataset_count": len(datasets),
                "existing_trainer_preserved": self._has_trainer(),
            },
        )

    def _require_saved_split(self) -> _SavedSplit:
        epoch_revision = self._observe_epoch()
        saved = self._saved_split
        if saved is None or saved.epoch_revision != epoch_revision:
            raise PreconditionError(
                "Save a valid data splitting specification before training."
            )
        return saved

    def prepare_saved_split_candidate(self) -> PreparedDatasetSplitCandidate:
        """Materialize and audit without publishing or retiring training state."""
        saved = self._require_saved_split()
        active = self._matching_active(saved, self.study.datasets)
        cached = self._prepared_candidate
        if (
            active is None
            and cached is not None
            and self._candidate_matches_current_state(cached, saved)
        ):
            return cached

        transaction = self._pipeline_transaction
        previous = transaction.capture_dataset_publication()
        if active is not None:
            boundary = None
            publication = previous
            protocol, summary = active.protocol, active.summary
            kind, identity = "active", id(active)
        else:
            boundary = transaction.begin_downstream_replacement()
            self._materializing_key = (saved.epoch_revision, saved.fingerprint)
            try:
                publication, protocol, summary = self._materialize(saved, previous)
            except Exception as exc:
                trainer_present = boundary.read_boundary.trainer_identity is not None
                self._raise_preserved_generation_error(
                    exc,
                    replacement_required=bool(
                        previous.datasets
                        or previous.dataset_generator is not None
                        or trainer_present
                    ),
                    previous_trainer_present=trainer_present,
                )
            finally:
                self._materializing_key = None
            kind, identity = "candidate", id(publication.dataset_generator)

        candidate = PreparedDatasetSplitCandidate(
            candidate_id=f"{kind}:{saved.epoch_revision}:{saved.fingerprint}:{identity}",
            fingerprint=saved.fingerprint,
            epoch_revision=saved.epoch_revision,
            training_boundary=boundary,
            previous_publication=previous,
            candidate_publication=publication,
            previous_trainer_startup_snapshot=transaction.capture_training_startup_snapshot(),
            previous_active_split=self._active_split,
            protocol=protocol,
            summary=deepcopy(summary),
            already_committed=active is not None,
        )
        if active is None:
            self._prepared_candidate = candidate
            self._last_split_attempt = {}
        return candidate

    def _materialize(
        self, saved: _SavedSplit, previous: DatasetPublicationSnapshot
    ) -> tuple[DatasetPublicationSnapshot, str, dict[str, Any]]:
        config = saved.specification.to_config()
        generator = self.study.get_datasets_generator(config)
        datasets = generated_datasets(generator.generate())
        protocols = split_protocols_for_config(config)
        _require_preview_evidence_matches(saved.receipt, datasets, config)
        audit, blocking = audit_generated_splits(datasets, protocols)
        bounded = _bounded_audit(audit)
        summary = (
            {
                "count": len(datasets),
                "train_count": sum(d.get_train_len() for d in datasets),
                "val_count": sum(d.get_val_len() for d in datasets),
                "test_count": sum(d.get_test_len() for d in datasets),
                "audit": deepcopy(bounded),
            }
            if datasets
            else {}
        )
        if blocking:
            self._prepared_candidate = None
            self._last_split_attempt = {
                "status": DatasetSplitLifecycle.FAILED.value,
                "split_epoch_revision": saved.epoch_revision,
                "split_specification_fingerprint": saved.fingerprint,
                "split_summary": deepcopy(summary),
                "audit": deepcopy(bounded),
            }
            raise ApplicationError(
                message=(
                    "Generated dataset failed split audit; fix split coverage, "
                    "source-coordinate provenance, or leakage before training."
                ),
                error_type=ErrorType.DATA_MISMATCH,
                diagnostics={
                    "dataset_count": len(datasets),
                    "protocol": protocols["test"],
                    "blocking_issue_kinds": sorted(
                        {
                            str(issue.details.get("kind") or "unspecified")
                            for issue in blocking
                        }
                    ),
                    "split_audit": bounded,
                    "split_summary": summary,
                },
            )
        publication = replace(
            previous, datasets=tuple(datasets), dataset_generator=generator
        )
        return publication, protocols["test"], summary

    def commit_prepared_split(
        self,
        candidate: PreparedDatasetSplitCandidate,
    ) -> dict[str, Any]:
        """Atomically publish one still-current candidate after train admission."""
        if not isinstance(candidate, PreparedDatasetSplitCandidate):
            raise TypeError("candidate must be a PreparedDatasetSplitCandidate")
        saved = self._require_saved_split()
        if (
            candidate.already_committed
            and self._matching_active(saved, self.study.datasets) is not None
        ):
            return candidate._diagnostics(trainer_retired=False)
        if (
            candidate is not self._prepared_candidate
            or not self._candidate_matches_current_state(candidate, saved)
            or candidate.training_boundary is None
        ):
            self._prepared_candidate = None
            raise PreconditionError(
                "Data split preparation became stale before training could start. "
                "Retry training to prepare it again.",
                diagnostics={"state_preserved": True, "retryable": True},
            )

        trainer_retired = self._commit_replacement(
            candidate, candidate.training_boundary
        )
        self._active_split = _ActiveSplit(
            protocol=candidate.protocol,
            fingerprint=saved.fingerprint,
            epoch_revision=saved.epoch_revision,
            dataset_identity=self._dataset_identity(candidate.datasets),
            summary=deepcopy(candidate.summary),
        )
        self._prepared_candidate = None
        self._last_split_attempt = {}
        return candidate._diagnostics(trainer_retired=trainer_retired)

    def _commit_replacement(
        self,
        candidate: PreparedDatasetSplitCandidate,
        boundary: TrainingPipelineMutationBoundary,
    ) -> bool:
        transaction = self._pipeline_transaction
        try:
            return transaction.commit_dataset_replacement(
                candidate.candidate_publication, expected=boundary
            )
        except Exception as exc:
            self._prepared_candidate = None
            if not is_stale_pipeline_boundary_error(exc):
                restore_after_failure(
                    exc,
                    partial(
                        transaction.restore_training_startup_snapshot,
                        candidate.previous_trainer_startup_snapshot,
                    ),
                    partial(
                        transaction.restore_dataset_publication,
                        candidate.previous_publication,
                    ),
                )
            self._raise_preserved_generation_error(
                exc,
                replacement_required=True,
                previous_trainer_present=boundary.read_boundary.trainer_identity
                is not None,
            )

    def discard_prepared_split(self) -> bool:
        """Release one speculative candidate without changing active state."""
        discarded = self._prepared_candidate is not None
        self._prepared_candidate = None
        self._materializing_key = None
        return discarded

    def restore_committed_candidate(
        self,
        candidate: PreparedDatasetSplitCandidate,
    ) -> None:
        """Restore active data and history when admitted training cannot start."""
        if not isinstance(candidate, PreparedDatasetSplitCandidate):
            raise TypeError("candidate must be a PreparedDatasetSplitCandidate")
        self._pipeline_transaction.restore_training_startup_snapshot(
            candidate.previous_trainer_startup_snapshot,
        )
        self._pipeline_transaction.restore_dataset_publication(
            candidate.previous_publication
        )
        self._active_split = candidate.previous_active_split
        self._prepared_candidate = None
        self._materializing_key = None
        self._last_split_attempt = {}

    def handle_clear_datasets(self, command: Command) -> HandlerResult:
        if not isinstance(command, ClearDatasetsCommand):
            raise TypeError("Invalid command for clear_datasets")
        dataset_count = len(getattr(self.study, "datasets", []) or [])
        trainer_present = self._has_trainer()
        self.training.clean_datasets(force_update=True)
        self._clear_split_state()
        return (
            "Datasets and dependent training plans cleared.",
            {
                "dataset_count_before": dataset_count,
                "trainer_cleared": trainer_present,
            },
        )

    def _raise_preserved_generation_error(
        self,
        exc: Exception,
        *,
        replacement_required: bool,
        previous_trainer_present: bool,
    ) -> NoReturn:
        mapped = map_exception(exc)
        raise ApplicationError(
            message=mapped.message,
            error_type=mapped.error_type,
            recoverable=mapped.recoverable,
            diagnostics={
                **mapped.diagnostics,
                "state_preserved": True,
                "replacement_mode": "replace_existing"
                if replacement_required
                else "create",
                "replacement_required": replacement_required,
                "previous_trainer_present": previous_trainer_present,
            },
        ) from exc

    def active_split_summary(self, datasets: list[Any]) -> dict[str, Any]:
        """Return only the summary verified for the currently active datasets."""
        active = self._active_split
        if (
            active is None
            or not datasets
            or active.dataset_identity != self._dataset_identity(datasets)
        ):
            return {}
        return deepcopy(active.summary)

    def dataset_split_state(self, datasets: list[Any]) -> DatasetStateSnapshot:
        """Return detached saved/materialized state for ApplicationService snapshots."""
        epoch_revision = self._observe_epoch()
        saved = self._saved_split
        if saved is None or saved.epoch_revision != epoch_revision:
            return DatasetStateSnapshot(
                active_split_summary=self.active_split_summary(datasets)
            )
        materialized = self._matching_active(saved, datasets) is not None
        lifecycle = DatasetSplitLifecycle.SAVED
        if self._materializing_key == (saved.epoch_revision, saved.fingerprint):
            lifecycle = DatasetSplitLifecycle.MATERIALIZING
        elif self._last_split_attempt:
            lifecycle = DatasetSplitLifecycle.FAILED
        elif materialized:
            lifecycle = DatasetSplitLifecycle.VERIFIED
        return DatasetStateSnapshot(
            split_spec_saved=True,
            split_specification=saved.specification.to_payload(),
            split_specification_fingerprint=saved.fingerprint,
            split_epoch_revision=saved.epoch_revision,
            split_preview_summary=saved.preview_summary(),
            split_lifecycle=lifecycle,
            split_materialized=materialized,
            active_split_summary=self.active_split_summary(datasets),
            last_split_attempt=deepcopy(self._last_split_attempt),
        )

    def _validated_receipt(
        self,
        receipt: DatasetSplitPreviewReceipt | None,
        *,
        specification: DatasetSplitSpecification,
    ) -> DatasetSplitPreviewReceipt | None:
        if receipt is None:
            return None
        if not isinstance(receipt, DatasetSplitPreviewReceipt):
            raise PreconditionError("Dataset split preview receipt is invalid.")
        if (
            receipt.specification != specification
            or receipt.specification_fingerprint != specification.fingerprint
        ):
            raise PreconditionError(
                "Dataset split preview receipt does not match the saved specification."
            )
        if self._get_publication_generation is not None:
            current_generation = self._get_publication_generation()
            if receipt.publication_generation != current_generation:
                raise PreconditionError(
                    "Dataset split preview receipt is stale. Review the split again."
                )
        current_epoch = getattr(
            getattr(self.study, "data_manager", None),
            "epoch_data",
            None,
        )
        if receipt.epoch_token != id(current_epoch):
            raise PreconditionError(
                "Dataset split preview receipt is stale for the current EEG epochs."
            )
        if not re.fullmatch(r"[0-9a-f]{64}", receipt.materialization_digest):
            raise PreconditionError(
                "Dataset split preview receipt lacks a canonical materialization "
                "digest. Review the split again."
            )
        # Commands may carry mutable values even on a frozen row.
        return deepcopy(receipt)

    def _clear_split_state(self) -> None:
        self._saved_split = None
        self._active_split = None
        self.discard_prepared_split()
        self._last_split_attempt = {}

    def _observe_epoch(self) -> int:
        epoch = getattr(getattr(self.study, "data_manager", None), "epoch_data", None)
        if self._observed_epoch is _UNOBSERVED_EPOCH:
            self._observed_epoch = epoch
            self._epoch_revision = 1
            return self._epoch_revision
        if epoch is self._observed_epoch:
            return self._epoch_revision
        self._observed_epoch = epoch
        self._epoch_revision += 1
        self._clear_split_state()
        return self._epoch_revision

    @staticmethod
    def _dataset_identity(
        datasets: Sequence[Any],
    ) -> tuple[tuple[int, int, int, int, int, int], ...]:
        """Build a cheap token without invoking dataset or epoch accessors."""
        return tuple(
            (
                id(dataset),
                id(getattr(dataset, "epoch_data", None)),
                id(getattr(dataset, "train_mask", None)),
                id(getattr(dataset, "val_mask", None)),
                id(getattr(dataset, "test_mask", None)),
                int(getattr(dataset, "_resource_fingerprint_revision", 0)),
            )
            for dataset in datasets
        )

    def _matching_active(
        self, saved: _SavedSplit, datasets: Sequence[Dataset]
    ) -> _ActiveSplit | None:
        active = self._active_split
        if (
            active is not None
            and datasets
            and active.fingerprint == saved.fingerprint
            and active.epoch_revision == saved.epoch_revision
            and active.dataset_identity == self._dataset_identity(datasets)
        ):
            return active
        return None

    def _candidate_matches_current_state(
        self,
        candidate: PreparedDatasetSplitCandidate,
        saved: _SavedSplit,
    ) -> bool:
        if (
            candidate.already_committed
            or candidate.fingerprint != saved.fingerprint
            or candidate.epoch_revision != saved.epoch_revision
            or candidate.training_boundary is None
        ):
            return False
        current = self._pipeline_transaction.capture_dataset_publication()
        if current != candidate.previous_publication:
            return False
        try:
            boundary = self._pipeline_transaction.begin_downstream_replacement()
        except Exception:
            return False
        return boundary == candidate.training_boundary


def _bounded_audit(audit: SplitAuditResult) -> dict[str, Any]:
    """Detach only the bounded prefix shared by commands and snapshots."""
    issues = [
        {
            "dataset_name": str(issue.dataset_name)[:200],
            "severity": str(issue.severity)[:40],
            "message": str(issue.message)[:500],
            "indices": list(issue.indices[:_MAX_FAILED_AUDIT_INDICES]),
            "details": _bounded_detail(issue.details),
        }
        for issue in audit.issues[:_MAX_FAILED_AUDIT_ISSUES]
    ]
    return {
        "ok": audit.ok,
        "dataset_count": audit.dataset_count,
        "issues": issues,
        "truncated_issue_count": len(audit.issues) - len(issues),
    }


def _bounded_detail(value: Any) -> Any:
    if value is None or type(value) in {bool, int, float}:
        return value
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, (list, tuple)):
        return [_bounded_detail(item) for item in value[:_MAX_FAILED_DETAIL_ITEMS]]
    if isinstance(value, dict):
        return {
            str(key): _bounded_detail(item)
            for key, item in islice(value.items(), _MAX_FAILED_DETAIL_ITEMS)
        }
    return type(value).__name__


def _specification_from_command(
    command: SaveDatasetSplitCommand,
) -> DatasetSplitSpecification:
    if command.split_config is not None:
        return DatasetSplitSpecification.from_payload(command.split_config)
    split_by = {
        "trial": SplitByType.TRIAL,
        "session": SplitByType.SESSION,
        "subject": SplitByType.SUBJECT,
    }.get(command.split_strategy.lower())
    if split_by is None:
        raise ValueError(f"Unknown split strategy: {command.split_strategy}")
    training_type = {
        "individual": TrainingType.IND,
        "group": TrainingType.FULL,
    }.get(command.training_mode.lower())
    if training_type is None:
        raise ValueError(f"Unknown training mode: {command.training_mode}")

    def ratio_rule(ratio: float) -> DatasetSplitRule:
        return DatasetSplitRule(split_by.value, SplitUnit.RATIO.value, str(ratio))

    return DatasetSplitSpecification(
        train_type=training_type.value,
        is_cross_validation=False,
        val_splitters=(ratio_rule(command.val_ratio),),
        test_splitters=(ratio_rule(command.test_ratio),),
    )


def _require_preview_evidence_matches(
    receipt: DatasetSplitPreviewReceipt | None,
    datasets: Sequence[Dataset],
    config: DataSplittingConfig,
) -> None:
    if receipt is None:
        return
    digest = materialization_digest(datasets)
    if receipt.materialization_digest != digest:
        raise PreconditionError(
            "Dataset split materialization differs from its reviewed preview. "
            "Review the split again before training.",
            diagnostics={
                "expected_materialization_digest": receipt.materialization_digest,
                "actual_materialization_digest": digest,
                "state_preserved": True,
            },
        )
    rows = split_preview_rows(
        datasets,
        test_rule=config.test_rule,
        validation_rule=config.validation_rule,
    )
    if (
        receipt.total_count != len(rows)
        or receipt.truncated_count != len(rows) - len(receipt.rows)
        or receipt.train_count != sum(row["train_count"] for row in rows)
        or receipt.validation_count != sum(row["validation_count"] for row in rows)
        or receipt.test_count != sum(row["test_count"] for row in rows)
        or [row._to_payload() for row in receipt.rows] != rows[: len(receipt.rows)]
    ):
        raise PreconditionError(
            "Dataset split evidence differs from its reviewed preview. "
            "Review the split again before training.",
            diagnostics={"state_preserved": True},
        )
