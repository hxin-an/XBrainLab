"""Data Interpretation command coordinator.

This module owns the Data Interpretation lifecycle state and application logic
that used to live inside ``ApplicationService``. ``ApplicationService`` remains
the command/result envelope and capability gate.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from typing import Any

from XBrainLab.backend.dataset.state import (
    DatasetInterpretationPort,
    PreparedDatasetImport,
)
from XBrainLab.backend.load_data.applied import (
    AppliedInterpretation,
    InterpretationDecision,
)
from XBrainLab.backend.load_data.candidate import InterpretationCandidate
from XBrainLab.backend.load_data.label_resource_reader import (
    AdmittedLabelResourceReader,
)
from XBrainLab.backend.load_data.placement import placement_messages
from XBrainLab.backend.load_data.recipe import build_import_recipe
from XBrainLab.backend.load_data.review import ValidationDecision

from . import data_interpretation_resources as resources
from . import label_resource_admission
from .command_gate import command_access
from .commands import (
    ApplyInterpretationCommand,
    Command,
    CommandName,
    ReloadInterpretationRecipeCommand,
    SaveInterpretationRecipeCommand,
    TableEdit,
)
from .data_interpretation_apply import DataInterpretationApplyService
from .data_interpretation_apply_preparation import (
    InterpretationApplyPlan,
    PipelineStateIdentity,
    PreparedInterpretationApply,
    assert_source_content_boundaries_match,
    assert_source_file_boundaries_current,
    capture_source_file_boundaries,
    ensure_complete_import,
    ensure_label_apply_succeeded,
)
from .data_interpretation_discovery_preparation import (
    DiscoveryCommand,
    InterpretationDiscoveryPlan,
    PreparedInterpretationDiscovery,
    _AdmissionKey,
    _PreviewResourceAdmission,
)
from .data_interpretation_review import (
    ReviewPreparation,
    reviewed_bids_index_change_reason,
    stale_bids_review,
)
from .data_interpretation_state import (
    DataInterpretationSessionState,
    InterpretationSessionCheckpoint,
    StagedInterpretationSessionState,
)
from .errors import (
    ConfirmationRequiredError,
    PreconditionError,
)
from .owned_work import owned_work_checkpoint, owned_work_commit_boundary
from .pipeline_transaction import PipelineStateTransaction
from .resource_guard import ResourcePreflightResult
from .resource_receipt import (
    PreflightReceiptAuthority,
    fingerprint_resource_preflight,
    fingerprint_resource_scope,
)
from .results import HandlerResult
from .state import InterpretationStateSnapshot, PreparedCommandBoundary


class DataInterpretationCommandService:
    """Handle Data Interpretation commands and related recipe state."""

    def __init__(
        self,
        dataset_controller: DatasetInterpretationPort,
        *,
        data_filepath: Callable[[Any], str],
        pipeline_transaction: PipelineStateTransaction | None = None,
    ) -> None:
        self.dataset = dataset_controller
        self._data_filepath = data_filepath
        self._pipeline_transaction = pipeline_transaction
        self.state = DataInterpretationSessionState(
            data_filepath=self._data_filepath,
        )
        self._receipts = {
            name: PreflightReceiptAuthority(
                command_name=name.value, clock=lambda: time.monotonic()
            )
            for name in (
                CommandName.APPLY_INTERPRETATION,
                CommandName.PREVIEW_INTERPRETATION,
                CommandName.REVIEW_INTERPRETATION,
                CommandName.RELOAD_INTERPRETATION_RECIPE,
            )
        }
        self._safe_preview_admissions: dict[
            _AdmissionKey,
            _PreviewResourceAdmission,
        ] = {}

    def begin_interpretation_discovery(
        self,
        command: DiscoveryCommand,
        *,
        application_boundary: PreparedCommandBoundary,
    ) -> InterpretationDiscoveryPlan:
        """Capture immutable review state before detached filesystem work."""
        owned_work_checkpoint("Preparing selected EEG data")
        if not isinstance(command, DiscoveryCommand):
            raise TypeError("command must be a Data Interpretation review command")
        return InterpretationDiscoveryPlan(
            command=deepcopy(command),
            application=application_boundary,
            interpretation_identity=self.state.session_identity(),
            staged_state=self.state.stage_command(command),
            safe_preview_admissions=tuple(self._safe_preview_admissions.items()),
        )

    def prepare_interpretation_discovery(
        self,
        plan: InterpretationDiscoveryPlan,
    ) -> PreparedInterpretationDiscovery:
        """Scan and build review state on a detached session owner."""
        if not isinstance(plan, InterpretationDiscoveryPlan):
            raise TypeError("plan must be InterpretationDiscoveryPlan")
        review = ReviewPreparation(
            self._staged_session(plan.staged_state),
            self._receipts,
            dict(plan.safe_preview_admissions),
        )
        message, diagnostics = review.prepare(plan.command)
        prepared = PreparedInterpretationDiscovery.create(
            plan=plan,
            staged_state=StagedInterpretationSessionState(
                review.state.stage_session_state()
            ),
            message=message,
            diagnostics=diagnostics,
            safe_preview_admissions=review.admissions,
        )
        owned_work_checkpoint("Checking selected EEG data")
        return prepared

    def commit_prepared_interpretation_discovery(
        self,
        prepared: PreparedInterpretationDiscovery,
    ) -> HandlerResult:
        """Publish one exact detached review after final cancellation admission."""
        if not isinstance(prepared, PreparedInterpretationDiscovery):
            raise TypeError("prepared must be PreparedInterpretationDiscovery")
        if not self.discovery_plan_is_current(prepared.plan):
            raise PreconditionError(
                "Data Import review state changed while discovery was prepared. "
                "Review the current source and retry.",
                diagnostics={
                    "code": "stale_prepared_interpretation_discovery",
                    "stale_prepared_interpretation_discovery": True,
                    "state_preserved": True,
                },
            )
        safe_preview_admissions = dict(prepared.safe_preview_admissions)
        handler_result = prepared.handler_result()
        owned_work_commit_boundary("Publishing Data Import discovery")
        command = prepared.plan.command
        staged = prepared.take_staged_state()
        # A catalog query consumes its preparation but cannot supersede a review.
        if command_access(command, command.name) == "mutation":
            self.state.publish_command(command, staged)
            self._safe_preview_admissions = safe_preview_admissions
        return handler_result

    def discovery_plan_is_current(
        self,
        plan: InterpretationDiscoveryPlan,
    ) -> bool:
        """Return whether the exact review session captured by a plan still owns it."""
        if not isinstance(plan, InterpretationDiscoveryPlan):
            raise TypeError("plan must be InterpretationDiscoveryPlan")
        return self.state.session_identity_is_current(plan.interpretation_identity)

    def _staged_session(
        self, staged: StagedInterpretationSessionState
    ) -> DataInterpretationSessionState:
        session = DataInterpretationSessionState(data_filepath=self._data_filepath)
        session.publish_staged_session_state(staged.take())
        return session

    def begin_apply_interpretation(
        self,
        command: ApplyInterpretationCommand,
        *,
        application_boundary: PreparedCommandBoundary,
    ) -> InterpretationApplyPlan:
        """Capture a short immutable admission before detached materialization."""
        if not isinstance(command, ApplyInterpretationCommand):
            raise TypeError("Invalid command for apply_interpretation")
        if not isinstance(application_boundary, PreparedCommandBoundary):
            raise TypeError("application_boundary must be a PreparedCommandBoundary")
        if self._pipeline_transaction is None:
            raise RuntimeError(
                "Interpretation apply preparation requires a pipeline transaction."
            )
        owned_work_checkpoint("Preparing interpretation apply")
        candidate = self.state.resolve_candidate(command.candidate_id)
        self._assert_reviewed_bids_index_is_current(candidate)
        decision = self.state.resolve_validation_decision(candidate.candidate_id)
        if decision is None:
            raise PreconditionError("Validate an interpretation before applying it.")
        self._ensure_candidate_can_apply(command, candidate, decision)
        training_boundary = self._pipeline_transaction.begin_raw_replacement()
        training_startup_snapshot = (
            self._pipeline_transaction.capture_training_startup_snapshot()
        )
        pipeline_snapshot = self._pipeline_transaction.capture()
        return InterpretationApplyPlan(
            command=command,
            candidate_id=candidate.candidate_id,
            content_scope_sha256=str(
                candidate.content_identity.get("scope_sha256") or ""
            ),
            application=application_boundary,
            training=training_boundary,
            training_startup_snapshot=training_startup_snapshot,
            pipeline_snapshot=pipeline_snapshot,
            pipeline_identity=PipelineStateIdentity.from_snapshot(pipeline_snapshot),
            interpretation_identity=self.state.session_identity(),
            staged_state=self.state.stage_command(command),
        )

    def prepare_apply_interpretation(
        self,
        plan: InterpretationApplyPlan,
    ) -> PreparedInterpretationApply:
        """Load and annotate replacement Raw holders without mutating the Study."""
        if not isinstance(plan, InterpretationApplyPlan):
            raise TypeError("plan must be an InterpretationApplyPlan")
        self._ensure_apply_session_is_current(plan)
        detached_state = self._staged_session(plan.staged_state)
        candidate = detached_state.resolve_candidate(plan.candidate_id)
        decision = detached_state.resolve_validation_decision(candidate.candidate_id)
        if decision is None:
            raise PreconditionError("Validate an interpretation before applying it.")
        preflight, receipt_reused = self._resolve_apply_resource_preflight(
            command=plan.command, candidate=candidate
        )
        self._ensure_apply_session_is_current(plan)
        owned_work_checkpoint("Admitting reviewed label resources")
        label_resources = label_resource_admission.admit_reviewed_labels(
            candidate,
            preflight,
        )
        self._ensure_apply_session_is_current(plan)
        with ExitStack() as parents:
            try:
                source_files, ensure_current = capture_source_file_boundaries(
                    candidate.content_identity, parents
                )
            except PreconditionError:
                # Preserve actionable missing or resized input diagnostics.
                candidate.verify_content()
                raise
            prepared_dataset = self.dataset.prepare_replacement_import(
                candidate.selected_eeg_files
            )
            ensure_complete_import(prepared_dataset, len(candidate.selected_eeg_files))
            message, diagnostics = self._apply_to_recordings(
                prepared_dataset, detached_state, candidate, decision, label_resources
            )
            diagnostics["resource_preflight"] = {
                **preflight.to_diagnostics(),
                "confirmation_receipt_reused": receipt_reused,
            }
            prepared = PreparedInterpretationApply(
                plan=plan,
                dataset=prepared_dataset,
                candidate=candidate,
                decision=decision,
                staged_state=StagedInterpretationSessionState(
                    detached_state.stage_session_state()
                ),
                source_files=source_files,
                message=message,
                diagnostics=diagnostics,
            )

            verified = self.verify_prepared_apply_content(prepared)
            ensure_current()
            return verified

    def _apply_to_recordings(
        self,
        prepared_dataset: PreparedDatasetImport,
        detached_state: DataInterpretationSessionState,
        candidate: InterpretationCandidate,
        decision: ValidationDecision,
        label_resources: AdmittedLabelResourceReader | None,
    ) -> tuple[str, dict[str, Any]]:
        """Annotate the detached recordings and describe the resulting review."""
        detached_apply = DataInterpretationApplyService(
            prepared_dataset.loaded_data,
            data_filepath=self._data_filepath,
            record_label_import=detached_state.record_label_import_for_recipe,
        )
        loaded_files = [
            self._data_filepath(data) for data in prepared_dataset.loaded_data
        ]
        owned_work_checkpoint("Binding reviewed source identity")
        source_identity_apply = detached_apply.bind_source_content_identity(candidate)
        owned_work_checkpoint("Applying reviewed channel metadata")
        channels_apply = detached_apply.apply_bids_channels(candidate)
        owned_work_checkpoint("Recording interpreted dataset state")
        detached_state.record_applied(
            AppliedInterpretation.from_candidate(
                interpretation_id=detached_state.next_id("interpretation"),
                candidate=candidate,
                decision=decision,
                loaded_files=loaded_files,
            )
        )
        owned_work_checkpoint("Applying reviewed recording metadata")
        metadata_apply = detached_apply.apply_candidate_metadata_to_loaded_data(
            candidate
        )
        owned_work_checkpoint("Applying reviewed label carriers")
        label_apply = detached_apply.apply_label_carriers(
            candidate,
            label_resources,
        )
        owned_work_checkpoint("Recording reviewed epoch hints")
        internal_epoch_hints = detached_apply.record_internal_epoch_hints(candidate)
        ensure_label_apply_succeeded(candidate, label_apply)
        owned_work_checkpoint("Interpretation apply prepared")
        # Build the response before publication. A conversion failure here
        # must leave the previous dataset and its training history intact.
        message = (
            "Applied interpretation and loaded "
            f"{prepared_dataset.success_count} file(s)."
        )
        if label_apply.get("status") == "applied":
            message += (
                " Imported reviewed labels for "
                f"{label_apply.get('success_count', 0)} file(s)."
            )
        applied = detached_state.resolve_applied_interpretation()
        return message, {
            "payload_type": "applied_interpretation",
            "success_count": prepared_dataset.success_count,
            "errors": list(prepared_dataset.errors),
            "applied_interpretation": applied.to_dict(),
            "metadata_apply": deepcopy(metadata_apply),
            "source_identity_apply": deepcopy(source_identity_apply),
            "channels_apply": deepcopy(channels_apply),
            "label_carriers_pending": list(candidate.label_carriers),
            "label_apply": deepcopy(label_apply),
            "internal_epoch_hints": deepcopy(internal_epoch_hints),
        }

    def verify_prepared_apply_content(
        self,
        prepared: PreparedInterpretationApply,
    ) -> PreparedInterpretationApply:
        """Rehash all reviewed bytes outside the shared command lock."""
        if not isinstance(prepared, PreparedInterpretationApply):
            raise TypeError("prepared must be a PreparedInterpretationApply")
        owned_work_checkpoint("Verifying prepared import content")
        observed_identity = prepared.candidate.verify_content()
        assert_source_content_boundaries_match(observed_identity, prepared.source_files)
        return replace(
            prepared, verified_scope_sha256=observed_identity["scope_sha256"]
        )

    def commit_prepared_apply_interpretation(
        self,
        prepared: PreparedInterpretationApply,
    ) -> HandlerResult:
        """Revalidate every captured identity and atomically publish prepared data."""
        if not isinstance(prepared, PreparedInterpretationApply):
            raise TypeError("prepared must be a PreparedInterpretationApply")
        transaction = self._pipeline_transaction
        if transaction is None:
            raise RuntimeError(
                "Interpretation apply commit requires a pipeline transaction."
            )
        plan = prepared.plan
        candidate = self.state.resolve_candidate(plan.candidate_id)
        decision = self.state.resolve_validation_decision(candidate.candidate_id)
        current_scope_sha256 = str(candidate.content_identity.get("scope_sha256") or "")
        current_pipeline = transaction.capture()
        if (
            candidate != prepared.candidate
            or decision != prepared.decision
            or current_scope_sha256 != plan.content_scope_sha256
            or current_scope_sha256 != prepared.verified_scope_sha256
            or not self.state.session_identity_is_current(plan.interpretation_identity)
            or PipelineStateIdentity.from_snapshot(current_pipeline)
            != plan.pipeline_identity
        ):
            raise self._stale_apply_error()
        self._assert_reviewed_bids_index_is_current(candidate)
        assert_source_content_boundaries_match(
            prepared.candidate.content_identity,
            prepared.source_files,
        )
        assert_source_file_boundaries_current(prepared.source_files)
        owned_work_commit_boundary("Committing interpreted dataset")
        rollback_state: InterpretationSessionCheckpoint | None = None

        def publish() -> None:
            nonlocal rollback_state
            self.dataset.commit_prepared_import(prepared.dataset)
            rollback_state = self.state.publish_command(
                plan.command, prepared.take_staged_state()
            )

        def restore_session() -> None:
            if rollback_state is not None:
                self.state.publish_staged_session_state(rollback_state)

        trainer_retired = transaction.commit_pipeline_replacement(
            plan.training,
            publish=publish,
            training_snapshot=plan.training_startup_snapshot,
            pipeline_snapshot=plan.pipeline_snapshot,
            restore_session=restore_session,
        )
        return prepared.message, {
            **prepared.diagnostics,
            "trainer_retired": trainer_retired,
        }

    def _ensure_apply_session_is_current(
        self,
        plan: InterpretationApplyPlan,
    ) -> None:
        if self.state.session_identity_is_current(plan.interpretation_identity):
            return
        raise self._stale_apply_error()

    @staticmethod
    def _stale_apply_error() -> PreconditionError:
        return PreconditionError(
            "Data Import state changed while recordings were prepared. "
            "Review the current interpretation and retry.",
            diagnostics={
                "code": "stale_prepared_interpretation_apply",
                "stale_prepared_interpretation_apply": True,
                "state_preserved": True,
            },
        )

    def _assert_reviewed_bids_index_is_current(
        self,
        candidate: InterpretationCandidate,
    ) -> None:
        if reason := reviewed_bids_index_change_reason(self.state, candidate):
            raise stale_bids_review(reason)

    def _resolve_apply_resource_preflight(
        self,
        *,
        command: ApplyInterpretationCommand,
        candidate: InterpretationCandidate,
    ) -> tuple[ResourcePreflightResult, bool]:
        """Return one current preflight without trusting stale UI confirmation."""
        resource_paths = resources.candidate_resource_paths(candidate)
        owned_work_checkpoint("Binding reviewed import resource scope")
        # Bind the source metadata before estimating, even for a cached admission.
        entries = resources.resource_scope_entries(resource_paths)
        cached = resources.reusable_safe_admission(
            self._safe_preview_admissions,
            cache_key=resources.apply_key(candidate, resource_paths),
        )
        if cached is not None:
            preflight = cached.preflight
        else:
            owned_work_checkpoint("Estimating reviewed import resources")
            preflight = resources.check_import_resource_preflight(resource_paths)
        owned_work_checkpoint("Finalizing reviewed import resource preflight")
        reused = self._receipts[CommandName.APPLY_INTERPRETATION].authorize_preflight(
            preflight,
            confirmed=command.resource_preflight_confirmed,
            token=command.resource_preflight_token,
            reuse_pending=not command.resource_preflight_token,
            candidate_id=candidate.candidate_id,
            fingerprints=(
                {
                    "scope_fingerprint": fingerprint_resource_scope(entries),
                    "configuration_fingerprint": "",
                    "preflight_fingerprint": fingerprint_resource_preflight(preflight),
                }
                if preflight.requires_confirmation
                else None
            ),
        )
        return preflight, reused

    def _ensure_candidate_can_apply(
        self,
        command: ApplyInterpretationCommand,
        candidate: InterpretationCandidate,
        decision: ValidationDecision,
    ) -> None:
        """Enforce the target candidate's own validation decision."""
        if not bool(candidate.choices.get("skip_labels")):
            placement_reasons, _ = placement_messages(candidate.label_carrier_plan)
            if placement_reasons:
                raise PreconditionError("; ".join(placement_reasons))
        if decision.decision == InterpretationDecision.BLOCKED.value:
            blocked = (
                "; ".join(decision.blocked_reasons) or "Interpretation is blocked."
            )
            raise PreconditionError(blocked)
        if self.dataset.get_loaded_data_list() and not command.confirmed:
            raise ConfirmationRequiredError(
                "Confirm replacing the currently loaded EEG data.",
            )
        if (
            decision.decision == InterpretationDecision.NEEDS_CONFIRMATION.value
            and not command.confirmed
        ):
            raise ConfirmationRequiredError(
                "Confirm this interpretation before applying it.",
            )

    def handle_save_interpretation_recipe(self, command: Command) -> HandlerResult:
        """Persist the latest applied interpretation as a reusable recipe."""
        if not isinstance(command, SaveInterpretationRecipeCommand):
            raise TypeError("Invalid command for save_interpretation_recipe")
        applied = self.state.resolve_applied_interpretation()
        candidate = self.state.resolve_candidate(applied.candidate_id)
        recipe_id = self.state.next_id("recipe")
        recipe = build_import_recipe(
            recipe_id=recipe_id,
            applied=applied,
            warnings=list(candidate.warnings),
            content_identity=candidate.content_identity,
        )
        if command.recipe_path:
            recipe.write_json(command.recipe_path)
        self.state.record_recipe(recipe, recipe_path=command.recipe_path)
        return (
            "Interpretation recipe saved.",
            {
                "payload_type": "import_recipe",
                "recipe": recipe.to_public_dict(),
                "recipe_path": command.recipe_path,
            },
        )

    def handle_reload_interpretation_recipe(self, command: Command) -> HandlerResult:
        """Reload a saved recipe and rebuild scan / preview / validation state."""
        if not isinstance(command, ReloadInterpretationRecipeCommand):
            raise TypeError("Invalid command for reload_interpretation_recipe")
        if not command.recipe_path:
            raise PreconditionError("recipe_path is required.")
        review = ReviewPreparation(
            self.state, self._receipts, self._safe_preview_admissions
        )
        return review.reload(command)

    def snapshot(self) -> InterpretationStateSnapshot:
        """Return the current Data Interpretation state snapshot."""
        return self.state.snapshot()

    def current_review(self) -> dict[str, Any]:
        """Return the exact pending review without rescanning its resources."""
        return self.state.current_review()

    def clear(self) -> None:
        """Clear Data Interpretation lifecycle state."""
        self.state.clear()
        self._clear_resource_receipts()

    def invalidate_for_legacy_raw_mutation(self, edit: TableEdit | None = None) -> bool:
        """Invalidate reviewed import truth after a compatibility raw edit."""
        invalidated = self.state.invalidate_for_legacy_raw_mutation(edit)
        self._clear_resource_receipts()
        return invalidated

    def _clear_resource_receipts(self) -> None:
        for authority in self._receipts.values():
            authority.clear()
        self._safe_preview_admissions.clear()
