"""Session state boundary for Data Interpretation commands."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from XBrainLab.backend.load_data.applied import (
    AppliedInterpretation,
    InterpretationDecision,
)
from XBrainLab.backend.load_data.candidate import InterpretationCandidate
from XBrainLab.backend.load_data.content_identity import build_review_content_identity
from XBrainLab.backend.load_data.event_values import (
    external_label_decisions,
)
from XBrainLab.backend.load_data.formats import label_carrier_format
from XBrainLab.backend.load_data.path_identity import (
    deduplicate_resolved_paths,
    resolved_path_identity,
)
from XBrainLab.backend.load_data.placement import (
    annotate_label_carrier_placements,
    event_counts_for_recordings,
    placement_blocked_reasons,
    placement_confirmation_items,
)
from XBrainLab.backend.load_data.public_projection import (
    project_bids_review,
    project_label_carrier_plan,
)
from XBrainLab.backend.load_data.recipe import ImportRecipe
from XBrainLab.backend.load_data.review import (
    InterpretationPreview,
    ValidationDecision,
    build_interpretation_preview,
    validate_interpretation_candidate,
)
from XBrainLab.backend.load_data.scan import ScanResult

from .commands import (
    LabelImportPlan,
    TableEdit,
)
from .epoch_handoff import build_epoch_handoff, copy_run_event_mappings
from .errors import PreconditionError
from .state import InterpretationStateSnapshot

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ImportReplaySource:
    """Original import inputs and applied table edits for script replay."""

    applied: AppliedInterpretation
    candidate: InterpretationCandidate
    source_kind: str
    source_hint: str
    recipe_path: str | None
    table_edits: tuple[TableEdit, ...] = ()


@dataclass(frozen=True)
class InterpretationSessionCheckpoint:
    """Complete review/session state for a generation-bound detached prepare."""

    session_generation: int = 0
    session_revision: int = 0
    scans: dict[str, ScanResult] = field(default_factory=dict)
    recipe_paths_by_scan: dict[str, str] = field(default_factory=dict)
    candidates: dict[str, InterpretationCandidate] = field(default_factory=dict)
    previews: dict[str, InterpretationPreview] = field(default_factory=dict)
    validation_decisions: dict[str, ValidationDecision] = field(default_factory=dict)
    applied: AppliedInterpretation | None = None
    recipe: ImportRecipe | None = None
    latest_scan_id: str | None = None
    latest_candidate_id: str | None = None
    latest_preview_id: str | None = None
    latest_recipe_path: str | None = None
    interpretation_counter: int = 0
    edited_import: ImportReplaySource | None = None

    def has_review(self) -> bool:
        """Whether there is workflow state to invalidate besides retained replay."""
        return any(
            (
                self.scans,
                self.candidates,
                self.previews,
                self.validation_decisions,
                self.applied,
                self.recipe,
                self.latest_scan_id,
                self.latest_candidate_id,
                self.latest_preview_id,
                self.latest_recipe_path,
            )
        )


class StagedInterpretationSessionState:
    """Transfer detached session dictionaries exactly once."""

    __slots__ = ("_checkpoint",)

    def __init__(self, checkpoint: InterpretationSessionCheckpoint) -> None:
        if not isinstance(checkpoint, InterpretationSessionCheckpoint):
            raise TypeError("checkpoint must be InterpretationSessionCheckpoint")
        self._checkpoint: InterpretationSessionCheckpoint | None = checkpoint

    def take(self) -> InterpretationSessionCheckpoint:
        checkpoint = self._checkpoint
        if checkpoint is None:
            raise RuntimeError("staged interpretation session was already transferred")
        self._checkpoint = None
        return checkpoint


@dataclass(frozen=True, slots=True)
class InterpretationSessionIdentity:
    """Immutable scalar identity for one interpretation-session revision."""

    session_generation: int
    session_revision: int


class DataInterpretationSessionState:
    """Own Data Interpretation lifecycle objects, IDs, and snapshots."""

    def __init__(self, *, data_filepath: Callable[[Any], str]) -> None:
        self._data_filepath = data_filepath
        self._session = InterpretationSessionCheckpoint()

    def next_id(self, prefix: str) -> str:
        """Return the next lifecycle identifier for a Data Interpretation object."""
        session = self._session
        counter = session.interpretation_counter + 1
        self._session = replace(
            session,
            interpretation_counter=counter,
            session_revision=session.session_revision + 1,
        )
        return f"{prefix}-{counter}"

    def checkpoint_session_state(self) -> InterpretationSessionCheckpoint:
        """Give detached preparation its own mutable review payloads."""
        return deepcopy(self._session)

    def session_identity(self) -> InterpretationSessionIdentity:
        """Capture the current lifecycle identity without copying its payloads."""
        return InterpretationSessionIdentity(
            session_generation=self._session.session_generation,
            session_revision=self._session.session_revision,
        )

    def session_identity_is_current(
        self,
        identity: InterpretationSessionIdentity,
    ) -> bool:
        """Return whether no interpretation-session mutation followed identity."""
        if not isinstance(identity, InterpretationSessionIdentity):
            raise TypeError("identity must be InterpretationSessionIdentity")
        return (
            self._session.session_generation == identity.session_generation
            and self._session.session_revision == identity.session_revision
        )

    def stage_session_state(self) -> InterpretationSessionCheckpoint:
        """Detach the complete session dictionaries for an ownership transfer."""
        with self.transfer_session_state() as checkpoint:
            return checkpoint

    @contextmanager
    def transfer_session_state(self) -> Iterator[InterpretationSessionCheckpoint]:
        """Release the locked source's review only after the receiver commits."""
        session = self._session
        yield session
        self._session = InterpretationSessionCheckpoint(
            session_generation=session.session_generation,
            session_revision=session.session_revision + 1,
        )

    def publish_staged_session_state(
        self,
        checkpoint: InterpretationSessionCheckpoint,
    ) -> InterpretationSessionCheckpoint:
        """Adopt the prepared session and return the displaced state for rollback."""
        if not isinstance(checkpoint, InterpretationSessionCheckpoint):
            raise TypeError("checkpoint must be InterpretationSessionCheckpoint")
        previous = self._session
        self._session = replace(
            checkpoint,
            session_revision=max(previous.session_revision, checkpoint.session_revision)
            + 1,
        )
        return previous

    def record_scan(self, scan: ScanResult) -> None:
        """Store a scan result and make it the latest review source."""
        self._session.scans[scan.scan_id] = scan
        self._session = replace(
            self._session,
            latest_scan_id=scan.scan_id,
            latest_candidate_id=None,
            latest_preview_id=None,
            session_revision=self._session.session_revision + 1,
        )

    def record_preview(
        self,
        candidate: InterpretationCandidate,
        preview: InterpretationPreview,
    ) -> None:
        """Store a candidate/preview pair and make it the latest review state."""
        self._session.candidates[candidate.candidate_id] = candidate
        self._session.previews[preview.preview_id] = preview
        self._session = replace(
            self._session,
            latest_candidate_id=candidate.candidate_id,
            latest_preview_id=preview.preview_id,
            session_revision=self._session.session_revision + 1,
        )

    def record_validation(
        self,
        candidate_id: str,
        decision: ValidationDecision,
    ) -> None:
        """Store a validation decision for a candidate."""
        self._session.validation_decisions[candidate_id] = decision
        self._session = replace(
            self._session,
            session_revision=self._session.session_revision + 1,
        )

    def record_applied(self, applied: AppliedInterpretation) -> None:
        """Store an applied interpretation as downstream workflow truth."""
        self._session = replace(
            self._session,
            edited_import=None,
            applied=applied,
            session_revision=self._session.session_revision + 1,
        )

    def record_recipe(
        self,
        recipe: ImportRecipe,
        *,
        recipe_path: str | None,
    ) -> None:
        """Store a saved/reloaded recipe and optional artifact path."""
        self._session = replace(
            self._session,
            recipe=recipe,
            latest_recipe_path=recipe_path or None,
            session_revision=self._session.session_revision + 1,
        )

    def record_recipe_reload(
        self,
        *,
        recipe: ImportRecipe,
        scan: ScanResult,
        candidate: InterpretationCandidate,
        preview: InterpretationPreview,
        decision: ValidationDecision,
        recipe_path: str,
    ) -> None:
        """Store lifecycle objects produced by reloading a recipe."""
        self._session.scans[scan.scan_id] = scan
        self._session.recipe_paths_by_scan[scan.scan_id] = recipe_path
        self._session.candidates[candidate.candidate_id] = candidate
        self._session.previews[preview.preview_id] = preview
        self._session.validation_decisions[candidate.candidate_id] = decision
        self._session = replace(
            self._session,
            recipe=recipe,
            latest_scan_id=scan.scan_id,
            latest_candidate_id=candidate.candidate_id,
            latest_preview_id=preview.preview_id,
            latest_recipe_path=recipe_path,
            session_revision=self._session.session_revision + 1,
        )

    def reloaded_recipe_path(self, scan_id: str) -> str | None:
        """Return the artifact that produced this scan, including older reviews."""
        return self._session.recipe_paths_by_scan.get(scan_id)

    def resolve_scan(self, scan_id: str | None) -> ScanResult:
        """Return owned read-only state; mutations must use session mutators."""
        target_id = scan_id or self._session.latest_scan_id
        if not target_id or target_id not in self._session.scans:
            raise PreconditionError(
                "Scan a data source before previewing interpretation.",
            )
        return self._session.scans[target_id]

    def resolve_candidate(
        self,
        candidate_id: str | None,
    ) -> InterpretationCandidate:
        """Return owned read-only state; mutations must use session mutators."""
        target_id = candidate_id or self._session.latest_candidate_id
        if not target_id or target_id not in self._session.candidates:
            raise PreconditionError("Preview an interpretation candidate first.")
        return self._session.candidates[target_id]

    def resolve_validation_decision(
        self,
        candidate_id: str,
    ) -> ValidationDecision | None:
        """Return owned read-only state; mutations must use session mutators."""
        return self._session.validation_decisions.get(candidate_id)

    def resolve_applied_interpretation(self) -> AppliedInterpretation:
        """Return owned read-only state; mutations must use session mutators."""
        if self._session.applied is None:
            raise PreconditionError("Apply an interpretation before saving a recipe.")
        return self._session.applied

    def current_review(self) -> dict[str, Any]:
        """Return a detached payload for reopening the exact pending review."""
        scan = self._latest_scan()
        candidate = self._latest_candidate()
        preview = self._latest_preview()
        if scan is None or candidate is None or preview is None:
            raise PreconditionError("No Data Import review is ready to open.")
        decision = self._session.validation_decisions.get(candidate.candidate_id)
        if decision is None:
            raise PreconditionError(
                "Validate the Data Import review before opening it."
            )

        candidate_payload = candidate.to_public_dict()
        choices = candidate_payload.get("choices", {})
        return {
            "source_path": scan.source_path,
            "source_hint": scan.source_hint,
            "label_sources": list(scan.label_sources),
            "choices": dict(choices) if isinstance(choices, dict) else {},
            "scan_result": scan.to_dict(),
            "candidate": candidate_payload,
            "preview": preview.to_dict(),
            "validation_decision": decision.to_dict(),
        }

    def snapshot(self) -> InterpretationStateSnapshot:
        """Return the current Data Interpretation state snapshot."""
        scan = self._latest_scan()
        candidate = self._latest_candidate()
        preview = self._latest_preview()
        decision = (
            self._session.validation_decisions.get(self._session.latest_candidate_id)
            if self._session.latest_candidate_id
            else None
        )
        applied = self._session.applied
        applied_review = self._applied_for_current_review(
            applied=applied,
            scan=scan,
            candidate=candidate,
            preview=preview,
        )
        candidate_review = None if applied_review is not None else candidate
        preview_review = None if applied_review is not None else preview
        # A scan alone has no class decisions. Use whole sources here so that
        # an explicitly empty mapping never falls back to a previous import.
        source = candidate or scan
        labels = applied_review or source or applied
        decisions = candidate_review or applied_review
        review = decisions or preview_review
        formats = candidate_review or preview_review or scan or applied_review
        bids_source = review or scan or applied
        label_carrier_plan = (
            decisions.label_carrier_plan
            if decisions
            else preview_review.label_carrier_preview
            if preview_review
            else []
        )
        # Epoching operates on the data already loaded into the active pipeline.
        # A newly opened scan/recipe review is pending state and must not replace
        # the applied interpretation until the user explicitly applies it.
        epoch_handoff = build_epoch_handoff(candidate_review, applied)
        return InterpretationStateSnapshot(
            has_scan_result=scan is not None,
            has_candidate=candidate is not None,
            has_preview=preview is not None,
            has_validation_decision=decision is not None,
            has_applied_interpretation=applied is not None,
            has_pending_candidate=candidate_review is not None,
            has_recipe=self._session.recipe is not None,
            latest_scan_id=self._session.latest_scan_id,
            latest_candidate_id=self._session.latest_candidate_id,
            latest_preview_id=self._session.latest_preview_id,
            latest_interpretation_id=applied.interpretation_id if applied else None,
            latest_recipe_id=self._session.recipe.recipe_id
            if self._session.recipe is not None
            else None,
            source_path=source.source_path if source else None,
            source_kind=source.source_kind if source else None,
            label_sources=list(labels.label_sources) if labels else [],
            validation_decision=decision.decision if decision else None,
            pending_confirmation=(
                decision is not None
                and decision.decision == InterpretationDecision.NEEDS_CONFIRMATION.value
                and applied_review is None
            ),
            blocked_reasons=list(decision.blocked_reasons if decision else []),
            warnings=self._warnings(scan, preview),
            action_items=self._action_items(preview, decision),
            summary=preview.summary if preview else None,
            metadata_preview=list(preview.metadata_preview if preview else []),
            label_carriers=list(labels.label_carriers) if labels else [],
            bids=project_bids_review(bids_source.bids if bids_source else {}),
            label_carrier_plan=project_label_carrier_plan(label_carrier_plan),
            format_capabilities=[dict(item) for item in formats.format_capabilities]
            if formats
            else [],
            event_roles=dict(review.event_roles) if review else {},
            class_map=dict(review.class_map) if review else {},
            run_event_mappings=copy_run_event_mappings(decisions),
            epoch_handoff=epoch_handoff,
            label_import_count=len(applied.label_imports) if applied else 0,
            label_imports=[dict(item) for item in applied.label_imports]
            if applied
            else [],
            recipe_path=self._session.latest_recipe_path,
        )

    def clear(self, *, advance_generation: bool = True) -> None:
        """Invalidate the review while keeping the lifecycle ID sequence."""
        session = self._session
        changed = (
            advance_generation
            or session.has_review()
            or session.edited_import is not None
        )
        self._session = InterpretationSessionCheckpoint(
            session_generation=session.session_generation + int(advance_generation),
            session_revision=session.session_revision + int(changed),
            interpretation_counter=session.interpretation_counter,
        )

    def import_replay_source(self) -> ImportReplaySource | None:
        """Read the committed origin even after table edits retire the active review."""
        if self._session.edited_import is not None:
            return self._session.edited_import
        applied = self._session.applied
        if applied is None:
            return None
        candidate = self._session.candidates.get(applied.candidate_id)
        scan = self._session.scans.get(candidate.scan_id) if candidate else None
        if candidate is None or scan is None:
            return None
        return ImportReplaySource(
            applied,
            candidate,
            scan.source_kind,
            scan.source_hint,
            self.reloaded_recipe_path(candidate.scan_id),
        )

    def invalidate_for_legacy_raw_mutation(self, edit: TableEdit | None = None) -> bool:
        """Drop interpretation truth that no longer describes the active raw data."""
        had_lifecycle_state = self._session.has_review()
        origin = self.import_replay_source() if edit is not None else None
        self.clear(advance_generation=had_lifecycle_state)
        if origin is not None and edit is not None:
            self._session = replace(
                self._session,
                edited_import=replace(
                    origin, table_edits=(*origin.table_edits, deepcopy(edit))
                ),
            )
        return had_lifecycle_state

    def record_label_import_for_recipe(
        self,
        *,
        plan: LabelImportPlan,
        mode: str,
        target_files: list[Any],
        file_mapping: dict[str, str],
        selected_event_names: set[str] | None,
        success_count: int,
    ) -> dict[str, Any] | None:
        """Record a complete reviewed label apply into recipe state atomically."""
        if success_count <= 0 or success_count != len(target_files):
            return None
        applied = self._session.applied
        if applied is None or applied.skip_labels:
            return None

        try:
            return self._record_label_import_transaction(
                plan=plan,
                mode=mode,
                target_files=target_files,
                file_mapping=file_mapping,
                selected_event_names=selected_event_names,
                success_count=success_count,
                applied=applied,
            )
        except Exception:
            self._session = replace(
                self._session, session_revision=self._session.session_revision + 1
            )
            raise

    def _record_label_import_transaction(
        self,
        *,
        plan: LabelImportPlan,
        mode: str,
        target_files: list[Any],
        file_mapping: dict[str, str],
        selected_event_names: set[str] | None,
        success_count: int,
        applied: AppliedInterpretation,
    ) -> dict[str, Any]:
        """Stage every interpretation projection before committing any of them."""
        label_carriers = self._label_path_values(
            file_mapping.values() or plan.label_paths
        )
        label_carrier_identities = {
            self._label_path_key(path) for path in label_carriers
        }
        label_configs = self._label_configs_for_recipe(plan, label_carriers)
        class_map = self._label_mapping_for_recipe(plan.mapping)
        imported_carrier_plan = self._label_import_carrier_plan(
            label_carriers=label_carriers,
            label_configs=label_configs,
            file_mapping=file_mapping,
            class_map=class_map,
            mode=mode,
            selected_event_names=selected_event_names,
            target_files=target_files,
        )
        record = {
            "mode": mode,
            "label_carriers": label_carriers,
            "label_configs": label_configs,
            "target_files": [self._data_filepath(item) for item in target_files],
            "file_mapping": {
                str(key): str(value) for key, value in file_mapping.items()
            },
            "selected_event_names": sorted(selected_event_names or []),
            "class_map": class_map,
            "success_count": int(success_count),
        }
        label_import_trace = f"label_import:{mode}:{success_count}"
        candidate = self._session.candidates.get(applied.candidate_id)
        scan = (
            self._session.scans.get(candidate.scan_id)
            if candidate is not None
            else None
        )
        if candidate is not None:
            imported_carrier_plan = self._bind_inferred_target_events(
                imported_carrier_plan,
                candidate.internal_event_preview,
                candidate.selected_eeg_files,
            )
        updated_carrier_plan = self._merge_label_carrier_plans(
            applied.label_carrier_plan, imported_carrier_plan
        )
        if candidate is not None:
            updated_carrier_plan = annotate_label_carrier_placements(
                updated_carrier_plan,
                candidate.internal_event_preview,
                candidate.selected_eeg_files,
            )
        updated_event_roles = self._post_load_event_roles(applied, candidate)
        updated_class_map = class_map or dict(applied.class_map)
        updated_draft = replace(
            applied,
            label_sources=self._label_path_values(
                [*applied.label_sources, *label_carriers]
            ),
            label_carriers=self._label_path_values(
                [*applied.label_carriers, *label_carriers]
            ),
            label_carrier_plan=updated_carrier_plan,
            label_carrier="external_files",
            excluded_label_carriers=self._label_path_values(
                path
                for path in applied.excluded_label_carriers
                if self._label_path_key(path) not in label_carrier_identities
            ),
            event_roles=updated_event_roles,
            class_map=updated_class_map,
            label_imports=[*applied.label_imports, record],
            recipe_trace=[*applied.recipe_trace, label_import_trace],
        )
        content_identity = self._post_load_content_identity(
            candidate=candidate,
            applied=updated_draft,
        )
        placement_confirmations = placement_confirmation_items(updated_carrier_plan)
        placement_blockers = placement_blocked_reasons(updated_carrier_plan)
        updated_candidate = (
            replace(
                candidate,
                label_sources=list(updated_draft.label_sources),
                label_carriers=list(updated_draft.label_carriers),
                label_carrier_plan=[
                    dict(item) for item in updated_draft.label_carrier_plan
                ],
                event_roles=dict(updated_draft.event_roles),
                class_map=dict(updated_draft.class_map),
                class_map_source="label_import",
                confirmation_items=placement_confirmations,
                blocked_reasons=placement_blockers,
                choices=self._post_load_label_choices(
                    candidate.choices,
                    applied=updated_draft,
                ),
                content_identity=content_identity,
                recipe_trace=[*candidate.recipe_trace, label_import_trace],
            )
            if candidate is not None
            else None
        )
        updated_decision = (
            validate_interpretation_candidate(updated_candidate)
            if updated_candidate is not None
            else None
        )
        updated = replace(
            updated_draft,
            validation_decision=(
                updated_decision.decision
                if updated_decision is not None
                else updated_draft.validation_decision
            ),
            confirmations=list(applied.confirmations),
        )
        preview = (
            self._preview_for_candidate(updated_candidate.candidate_id)
            if updated_candidate is not None
            else None
        )
        # A loaded recipe is an immutable input. Interpretation IDs are local
        # to one session and can repeat when another session replays the file.
        updated_preview = (
            build_interpretation_preview(
                preview_id=preview.preview_id,
                candidate=updated_candidate,
                scan=scan,
                recipe=self._session.recipe,
                resource_preflight=preview.resource_preflight,
            )
            if preview is not None and updated_candidate is not None
            else None
        )

        # Stage the changed dictionaries privately. No partial review becomes visible
        # when a later projection or allocation fails.
        session = self._session
        updated_session = replace(
            session,
            candidates=session.candidates.copy(),
            previews=session.previews.copy(),
            validation_decisions=session.validation_decisions.copy(),
            applied=updated,
            session_revision=session.session_revision + 1,
        )
        if updated_candidate is not None:
            updated_session.candidates[updated_candidate.candidate_id] = (
                updated_candidate
            )
        if updated_preview is not None:
            updated_session.previews[updated_preview.preview_id] = updated_preview
        if updated_decision is not None:
            updated_session.validation_decisions[updated_decision.candidate_id] = (
                updated_decision
            )
        self._session = updated_session
        return record

    def _preview_for_candidate(
        self,
        candidate_id: str,
    ) -> InterpretationPreview | None:
        for preview in reversed(list(self._session.previews.values())):
            if preview.candidate_id == candidate_id:
                return preview
        return None

    def _latest_scan(self) -> ScanResult | None:
        if not self._session.latest_scan_id:
            return None
        return self._session.scans.get(self._session.latest_scan_id)

    def _latest_candidate(self) -> InterpretationCandidate | None:
        if not self._session.latest_candidate_id:
            return None
        return self._session.candidates.get(self._session.latest_candidate_id)

    def _latest_preview(self) -> InterpretationPreview | None:
        if not self._session.latest_preview_id:
            return None
        return self._session.previews.get(self._session.latest_preview_id)

    @staticmethod
    def _applied_for_current_review(
        *,
        applied: AppliedInterpretation | None,
        scan: ScanResult | None,
        candidate: InterpretationCandidate | None,
        preview: InterpretationPreview | None,
    ) -> AppliedInterpretation | None:
        if applied is None:
            return None
        if candidate is not None:
            return applied if candidate.candidate_id == applied.candidate_id else None
        if preview is not None:
            return applied if preview.candidate_id == applied.candidate_id else None
        if scan is not None:
            return None
        return applied

    @staticmethod
    def _warnings(
        scan: ScanResult | None,
        preview: InterpretationPreview | None,
    ) -> list[str]:
        if preview is not None:
            return list(preview.warnings)
        if scan is not None:
            return list(scan.warnings)
        return []

    @staticmethod
    def _action_items(
        preview: InterpretationPreview | None,
        decision: ValidationDecision | None,
    ) -> list[dict[str, str]]:
        if decision is not None and decision.action_items:
            return [dict(item) for item in decision.action_items]
        if preview is not None:
            return [dict(item) for item in preview.action_items]
        return []

    @staticmethod
    def _label_mapping_for_recipe(mapping: Any) -> dict[str, str]:
        if not isinstance(mapping, dict):
            return {}
        return {str(key): str(value) for key, value in mapping.items()}

    @staticmethod
    def _label_configs_for_recipe(
        plan: LabelImportPlan,
        label_carriers: list[str],
    ) -> dict[str, dict[str, Any]]:
        allowed_fields = {
            "label_field",
            "anchor",
            "duration_field",
            "sequence_only",
            "target_event_codes",
        }
        result: dict[str, dict[str, Any]] = {}
        raw_configs = plan.label_configs if isinstance(plan.label_configs, dict) else {}
        configs_by_path = {
            DataInterpretationSessionState._label_path_key(path): config
            for path, config in raw_configs.items()
            if isinstance(config, dict)
        }
        for carrier in label_carriers:
            raw_config = configs_by_path.get(
                DataInterpretationSessionState._label_path_key(carrier)
            )
            if not isinstance(raw_config, dict):
                continue
            config = {
                str(key): value
                for key, value in raw_config.items()
                if str(key) in allowed_fields and value not in (None, "")
            }
            if config:
                result[carrier] = config
        return result

    @staticmethod
    def _label_path_key(path: Any) -> str:
        return resolved_path_identity(path)

    @staticmethod
    def _label_path_values(paths: Iterable[Any]) -> list[str]:
        return sorted(
            deduplicate_resolved_paths(paths),
            key=lambda path: (resolved_path_identity(path), path),
        )

    @staticmethod
    def _label_import_carrier_plan(
        *,
        label_carriers: list[str],
        label_configs: dict[str, dict[str, Any]],
        file_mapping: dict[str, str],
        class_map: dict[str, str],
        mode: str,
        selected_event_names: set[str] | None,
        target_files: list[Any],
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        class_counts_by_target = DataInterpretationSessionState._class_counts_by_target(
            target_files
        )
        normalized_mode = str(mode or "").strip().lower()
        shared_event_codes = sorted(
            str(value).strip()
            for value in (selected_event_names or set())
            if str(value).strip()
        )
        targets_by_carrier: dict[str, list[str]] = {}
        for target, mapped_carrier in file_mapping.items():
            carrier_key = DataInterpretationSessionState._label_path_key(mapped_carrier)
            targets_by_carrier.setdefault(carrier_key, []).append(str(target))
        for targets in targets_by_carrier.values():
            targets.sort()
        for carrier in label_carriers:
            config = label_configs.get(carrier, {})
            target_event_codes = config.get("target_event_codes", shared_event_codes)
            targets = targets_by_carrier.get(
                DataInterpretationSessionState._label_path_key(carrier),
                [],
            )
            carrier_class_counts = DataInterpretationSessionState._shared_class_counts(
                targets=targets,
                class_counts_by_target=class_counts_by_target,
            )
            carrier_value_decisions = external_label_decisions(
                class_map, counts=carrier_class_counts
            )
            label_row_count = (
                sum(carrier_class_counts.values()) if carrier_class_counts else None
            )
            applied_event_counts_by_target = {
                target: sum(
                    class_counts_by_target[
                        DataInterpretationSessionState._label_path_key(target)
                    ].values()
                )
                for target in targets
                if DataInterpretationSessionState._label_path_key(target)
                in class_counts_by_target
            }
            selected_anchor = str(config.get("anchor") or "")
            if normalized_mode != "timestamp" and not selected_anchor:
                selected_anchor = (
                    target_event_codes[0] if target_event_codes else "trial order"
                )
            item: dict[str, Any] = {
                "path": carrier,
                "format": label_carrier_format(Path(carrier)),
                "selected_target_file": targets[0] if len(targets) == 1 else "",
                "selected_target_files": targets,
                "selected_target_event_codes": target_event_codes,
                "selected_label_field": str(config.get("label_field") or ""),
                "selected_anchor": selected_anchor,
                "selected_duration_field": str(config.get("duration_field") or ""),
                "label_row_count": label_row_count,
                "applied_event_counts_by_target": applied_event_counts_by_target,
                "placement_method": (
                    "time_field" if normalized_mode == "timestamp" else "eeg_event"
                ),
                "time_model": (
                    "seconds" if normalized_mode == "timestamp" else "trial_order"
                ),
                "granularity": "trial",
                "role": "external labels",
                "value_decisions": carrier_value_decisions,
                "run_class_map": dict(class_map),
            }
            result.append(item)
        return result

    @staticmethod
    def _bind_inferred_target_events(
        carrier_plan: list[dict[str, Any]],
        internal_event_preview: dict[str, Any],
        selected_files: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        rows = [
            dict(item)
            for item in internal_event_preview.get("candidate_label_events", [])
            if isinstance(item, Mapping)
            and str(item.get("event_code") or item.get("code") or "").strip()
        ]
        if not rows:
            return [dict(item) for item in carrier_plan]

        scanned_files = (
            internal_event_preview.get("scanned_files") or selected_files or []
        )
        result: list[dict[str, Any]] = []
        for plan in carrier_plan:
            item = dict(plan)
            if item.get("selected_target_event_codes"):
                result.append(item)
                continue
            label_rows = item.get("label_row_count")
            targets = [
                str(path)
                for path in item.get("selected_target_files", [])
                if str(path).strip()
            ]
            if not isinstance(label_rows, int) or label_rows <= 0 or not targets:
                result.append(item)
                continue
            totals = dict.fromkeys(targets, 0)
            event_codes = []
            for row in rows:
                counts = event_counts_for_recordings(row, targets, scanned_files)
                if (
                    "file_counts" not in row
                    and len(targets) == 1
                    and (not scanned_files or scanned_files == targets)
                    and isinstance(row.get("event_count"), int)
                ):
                    counts = {targets[0]: row["event_count"]}
                if any(counts.values()):
                    event_codes.append(
                        str(row.get("event_code") or row["code"]).strip()
                    )
                    for target, count in counts.items():
                        totals[target] += count
            if event_codes and all(total == label_rows for total in totals.values()):
                item["selected_target_event_codes"] = event_codes
                item["selected_anchor"] = event_codes[0]
            result.append(item)
        return result

    @staticmethod
    def _post_load_label_choices(
        existing: dict[str, Any],
        *,
        applied: AppliedInterpretation,
    ) -> dict[str, Any]:
        choices = dict(existing)
        choices.pop("class_map", None)
        choices.update(
            {
                "skip_labels": False,
                "label_sources": list(applied.label_sources),
                "label_carrier": "external_files",
                "required_label_carriers": list(applied.label_carriers),
                "excluded_label_carriers": list(applied.excluded_label_carriers),
                "label_carrier_choices": {
                    str(item.get("path") or ""): {
                        "label_field": str(item.get("selected_label_field") or ""),
                        "anchor": str(item.get("selected_anchor") or ""),
                        "duration_field": str(
                            item.get("selected_duration_field") or ""
                        ),
                        "placement_method": str(item.get("placement_method") or ""),
                        "time_model": str(item.get("time_model") or ""),
                        "granularity": str(item.get("granularity") or ""),
                        "target_file": str(item.get("selected_target_file") or ""),
                        "target_files": list(item.get("selected_target_files") or []),
                        "target_event_codes": list(
                            item.get("selected_target_event_codes") or []
                        ),
                        "value_decisions": dict(item.get("value_decisions") or {}),
                    }
                    for item in applied.label_carrier_plan
                    if str(item.get("path") or "").strip()
                },
            }
        )
        return choices

    def _post_load_content_identity(
        self,
        *,
        candidate: InterpretationCandidate | None,
        applied: AppliedInterpretation,
    ) -> dict[str, Any]:
        if candidate is None or not candidate.content_identity:
            return {}
        previous_identity = candidate.content_identity
        previous_files = [
            dict(item)
            for item in previous_identity.get("files", [])
            if isinstance(item, Mapping)
        ]
        admitted_file_identities = {
            str(item.get("path") or ""): {
                "file_bytes": item.get("file_bytes"),
                "sha256": item.get("sha256"),
            }
            for item in previous_files
            if str(item.get("path") or "").strip()
            and str(item.get("role") or "") != "label_carrier"
        }
        parser_dependencies = {
            str(item.get("path") or ""): [
                str(path) for path in item.get("dependencies", []) if str(path).strip()
            ]
            for item in previous_identity.get("parser_dependencies", [])
            if isinstance(item, Mapping)
            and str(item.get("path") or "").strip()
            and isinstance(item.get("dependencies"), list)
        }
        return build_review_content_identity(
            label_carrier_plan=applied.label_carrier_plan,
            selected_eeg_files=candidate.selected_eeg_files,
            eeg_parser_dependencies=parser_dependencies,
            bids_events_json_files=[
                str(item.get("path") or "")
                for item in previous_files
                if item.get("role") == "bids_events_json"
            ],
            bids_eeg_json_files=[
                str(item.get("path") or "")
                for item in previous_files
                if item.get("role") == "bids_eeg_json"
            ],
            bids_channels_files=[
                str(item.get("path") or "")
                for item in previous_files
                if item.get("role") == "bids_channels"
            ],
            admitted_file_identities=admitted_file_identities,
            class_map=applied.class_map,
            event_roles=applied.event_roles,
            run_event_mappings=applied.run_event_mappings,
        )

    @staticmethod
    def _post_load_event_roles(
        applied: AppliedInterpretation,
        candidate: InterpretationCandidate | None,
    ) -> dict[str, str]:
        roles = dict(applied.event_roles)
        roles["label_carrier"] = "external label or event source"
        if candidate is None:
            return roles
        if candidate.bids.get("is_bids"):
            roles.update(
                {
                    "onset": "time anchor",
                    "duration": "event duration",
                    "trial_type": "class label candidate",
                }
            )
            return roles
        extensions = {
            Path(path).suffix.casefold() for path in candidate.selected_eeg_files
        }
        if extensions & {".gdf", ".edf", ".bdf", ".set", ".vhdr"}:
            roles["internal_events"] = "event role candidates"
        return roles

    @staticmethod
    def _class_counts_by_target(
        target_files: list[Any],
    ) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {}
        for target in target_files:
            get_event_list = getattr(target, "get_event_list", None)
            get_filepath = getattr(target, "get_filepath", None)
            if not callable(get_event_list) or not callable(get_filepath):
                continue
            try:
                events, event_id = cast(
                    Callable[
                        [],
                        tuple[Iterable[Sequence[Any]], Mapping[str, int]],
                    ],
                    get_event_list,
                )()
            except Exception:
                logger.debug(
                    "Could not derive post-load class counts for recipe identity.",
                    exc_info=True,
                )
                continue
            if not isinstance(event_id, Mapping):
                continue
            event_counts = Counter(int(row[-1]) for row in events if len(row) >= 1)
            result[DataInterpretationSessionState._label_path_key(get_filepath())] = {
                str(class_name): int(event_counts.get(int(event_code), 0))
                for class_name, event_code in event_id.items()
            }
        return result

    @staticmethod
    def _shared_class_counts(
        *,
        targets: list[str],
        class_counts_by_target: dict[str, dict[str, int]],
    ) -> dict[str, int]:
        observed = [
            class_counts_by_target[
                DataInterpretationSessionState._label_path_key(target)
            ]
            for target in targets
            if DataInterpretationSessionState._label_path_key(target)
            in class_counts_by_target
        ]
        if len(observed) != len(targets) or not observed:
            return {}
        return observed[0] if all(item == observed[0] for item in observed[1:]) else {}

    @staticmethod
    def _merge_label_carrier_plans(
        existing: list[dict[str, Any]],
        imported: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        result = [dict(item) for item in existing]
        by_path = {
            DataInterpretationSessionState._label_path_key(item.get("path")): index
            for index, item in enumerate(result)
            if str(item.get("path") or "")
        }
        for item in imported:
            path = str(item.get("path") or "")
            path_identity = DataInterpretationSessionState._label_path_key(path)
            index = by_path.get(path_identity)
            if index is None:
                by_path[path_identity] = len(result)
                result.append(dict(item))
                continue
            merged = dict(result[index])
            authoritative_fields = {
                "selected_target_file",
                "selected_target_files",
                "selected_target_event_codes",
            }
            reviewed_parser_fields = {
                "selected_label_field",
                "selected_anchor",
                "selected_duration_field",
            }
            for key, value in item.items():
                if key in {"value_decisions", "run_class_map"}:
                    imported_mapping = dict(value) if isinstance(value, dict) else {}
                    raw_reviewed_mapping = merged.get(key)
                    reviewed_mapping = (
                        dict(raw_reviewed_mapping)
                        if isinstance(raw_reviewed_mapping, dict)
                        else {}
                    )
                    merged[key] = {
                        **imported_mapping,
                        **reviewed_mapping,
                    }
                    continue
                if (
                    key == "selected_anchor"
                    and value == "trial order"
                    and merged.get(key) not in (None, "")
                ):
                    continue
                if (
                    key in authoritative_fields
                    or (key in reviewed_parser_fields and value not in (None, ""))
                    or key not in merged
                    or merged[key] in (None, "")
                ):
                    merged[key] = value
            result[index] = merged
        return result
