"""Session state boundary for Data Interpretation commands."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import cache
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
from XBrainLab.backend.load_data.path_identity import (
    deduplicate_resolved_paths,
    lexical_path_identity,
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
    ApplyInterpretationCommand,
    Command,
    LabelImportPlan,
    PreviewInterpretationCommand,
    TableEdit,
    ValidateInterpretationCommand,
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
    # Earlier candidates can still be applied by ID. Only the current preview
    # can be reopened, so detached preparations need no preview archive.
    preview: InterpretationPreview | None = None
    validation_decisions: dict[str, ValidationDecision] = field(default_factory=dict)
    applied: AppliedInterpretation | None = None
    recipe: ImportRecipe | None = None
    latest_scan_id: str | None = None
    latest_recipe_path: str | None = None
    interpretation_counter: int = 0
    edited_import: ImportReplaySource | None = None

    @property
    def latest_candidate_id(self) -> str | None:
        return self.preview.candidate_id if self.preview else None

    def has_review(self) -> bool:
        """Whether there is workflow state to invalidate besides retained replay."""
        return any(
            (
                self.scans,
                self.candidates,
                self.validation_decisions,
                self.applied,
                self.recipe,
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

    def stage_command(self, command: Command) -> StagedInterpretationSessionState:
        """Detach just the selected inputs. Archived reviews stay with the session."""
        current = self._session
        work = InterpretationSessionCheckpoint(
            session_generation=current.session_generation,
            session_revision=current.session_revision,
            interpretation_counter=current.interpretation_counter,
            latest_scan_id=current.latest_scan_id,
        )
        if isinstance(command, PreviewInterpretationCommand):
            scan_id = command.scan_id or current.latest_scan_id
            # Only the latest candidate of the same scan can supply cached identities.
            candidate = self._latest_candidate()
            if candidate and candidate.scan_id != scan_id:
                candidate = None
        elif isinstance(
            command, (ApplyInterpretationCommand, ValidateInterpretationCommand)
        ):
            key = command.candidate_id or current.latest_candidate_id
            candidate = current.candidates.get(key) if key else None
            scan_id = None
            if candidate and isinstance(command, ApplyInterpretationCommand):
                key = candidate.candidate_id
                scan_id = candidate.scan_id
                if key in current.validation_decisions:
                    work.validation_decisions[key] = current.validation_decisions[key]
                work = replace(work, recipe=current.recipe)
        else:
            return StagedInterpretationSessionState(work)

        if scan_id and scan_id in current.scans:
            work.scans[scan_id] = current.scans[scan_id]
        if candidate:
            work.candidates[candidate.candidate_id] = candidate
            explicit_validation = (
                isinstance(command, ValidateInterpretationCommand)
                and command.candidate_id
            )
            if (
                not explicit_validation
                and candidate.candidate_id == current.latest_candidate_id
            ):
                work = replace(work, preview=current.preview)
        return StagedInterpretationSessionState(deepcopy(work))

    def publish_command(
        self, command: Command, staged: InterpretationSessionCheckpoint
    ) -> InterpretationSessionCheckpoint:
        """Merge only command outputs, preserving displaced maps for rollback."""
        current = self._session
        merged = replace(
            current,
            session_revision=staged.session_revision,
            interpretation_counter=staged.interpretation_counter,
            validation_decisions=current.validation_decisions
            | staged.validation_decisions,
        )
        if isinstance(command, ApplyInterpretationCommand):
            # Applying an older ID must not displace a newer pending preview.
            merged = replace(
                merged,
                applied=staged.applied,
                edited_import=None,
                candidates=current.candidates | staged.candidates,
                preview=staged.preview or current.preview,
            )
        elif staged.scans:
            # Catalog-only discovery and validation publish no scan or preview.
            merged = replace(
                merged,
                scans=current.scans | staged.scans,
                candidates=current.candidates | staged.candidates,
                latest_scan_id=staged.latest_scan_id,
                preview=staged.preview,
            )
        return self.publish_staged_session_state(merged)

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
            preview=None,
            session_revision=self._session.session_revision + 1,
        )

    def record_preview(
        self,
        candidate: InterpretationCandidate,
        preview: InterpretationPreview,
    ) -> None:
        """Store a candidate/preview pair and make it the latest review state."""
        self._session.candidates[candidate.candidate_id] = candidate
        self._session = replace(
            self._session,
            latest_scan_id=candidate.scan_id,
            preview=preview,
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
        self._session.validation_decisions[candidate.candidate_id] = decision
        self._session = replace(
            self._session,
            recipe=recipe,
            latest_scan_id=scan.scan_id,
            preview=preview,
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
        preview = self._session.preview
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
        preview = self._session.preview
        decision = (
            self._session.validation_decisions.get(self._session.latest_candidate_id)
            if self._session.latest_candidate_id
            else None
        )
        applied = self._session.applied
        # A new scan has no decisions. Never fall back to the previous
        # import's class map while the next review is pending.
        applied_review = applied
        if candidate is not None:
            if applied and candidate.candidate_id != applied.candidate_id:
                applied_review = None
        elif scan is not None:
            applied_review = None
        candidate_review = None if applied_review else candidate
        source = candidate or scan
        labels = applied_review or source or applied
        decisions = candidate_review or applied_review
        formats = candidate_review or scan or applied_review
        bids_source = decisions or scan or applied
        label_carrier_plan = decisions.label_carrier_plan if decisions else []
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
            latest_preview_id=preview.preview_id if preview else None,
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
            event_roles=dict(decisions.event_roles) if decisions else {},
            class_map=dict(decisions.class_map) if decisions else {},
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
        target_files: list[Any],
        success_count: int,
    ) -> dict[str, Any] | None:
        """Publish a completed label application across session projections."""
        applied = self._session.applied
        if applied is None or applied.skip_labels:
            return None
        if success_count <= 0 or success_count != len(target_files):
            return None

        try:
            return self._record_label_import_transaction(applied, plan, target_files)
        except Exception:
            self._session = replace(
                self._session, session_revision=self._session.session_revision + 1
            )
            raise

    def _record_label_import_transaction(
        self, applied: AppliedInterpretation, plan: LabelImportPlan, targets: list[Any]
    ) -> dict[str, Any]:
        """Project measured targets and counts onto the exact candidate applied."""
        session = self._session
        candidate = self.resolve_candidate(applied.candidate_id)
        carriers = self._label_path_values(plan.file_mapping.values())
        carrier_ids = {lexical_path_identity(path) for path in carriers}
        configs = self._label_configs_for_recipe(plan, carriers)
        class_map = self._label_mapping_for_recipe(plan.mapping)
        record = {
            "mode": plan.mode,
            "label_carriers": carriers,
            "label_configs": configs,
            "target_files": [self._data_filepath(item) for item in targets],
            "file_mapping": dict(plan.file_mapping),
            "selected_event_names": sorted(plan.selected_event_names or []),
            "class_map": class_map,
            "success_count": len(targets),
        }
        trace = f"label_import:{plan.mode}:{len(targets)}"
        enriched = self._applied_carriers(candidate, plan, targets, class_map, configs)
        placements = annotate_label_carrier_placements(
            enriched, candidate.internal_event_preview, candidate.selected_eeg_files
        )
        draft = replace(
            applied,
            label_sources=self._label_path_values([*applied.label_sources, *carriers]),
            label_carriers=self._label_path_values(
                [*applied.label_carriers, *carriers]
            ),
            label_carrier_plan=placements,
            label_carrier="external_files",
            excluded_label_carriers=self._label_path_values(
                path
                for path in applied.excluded_label_carriers
                if resolved_path_identity(path) not in carrier_ids
            ),
            event_roles=self._post_load_event_roles(applied, candidate),
            class_map=class_map or dict(applied.class_map),
            label_imports=[*applied.label_imports, record],
            recipe_trace=[*applied.recipe_trace, trace],
        )
        updated = replace(
            candidate,
            label_sources=list(draft.label_sources),
            label_carriers=list(draft.label_carriers),
            label_carrier_plan=[dict(item) for item in placements],
            event_roles=dict(draft.event_roles),
            class_map=dict(draft.class_map),
            class_map_source="label_import",
            confirmation_items=placement_confirmation_items(placements),
            blocked_reasons=placement_blocked_reasons(placements),
            choices=self._post_load_label_choices(candidate.choices, applied=draft),
            content_identity=self._post_load_content_identity(
                candidate=candidate, applied=draft
            ),
            recipe_trace=[*candidate.recipe_trace, trace],
        )
        decision = validate_interpretation_candidate(updated)
        # Applying an older candidate by ID must preserve a newer pending review.
        preview = session.preview
        if preview is not None and preview.candidate_id == updated.candidate_id:
            preview = build_interpretation_preview(
                preview_id=preview.preview_id,
                candidate=updated,
                scan=session.scans.get(candidate.scan_id),
                recipe=session.recipe,
                resource_preflight=preview.resource_preflight,
            )

        self._session = replace(
            session,
            candidates={**session.candidates, updated.candidate_id: updated},
            validation_decisions={
                **session.validation_decisions,
                updated.candidate_id: decision,
            },
            preview=preview,
            applied=replace(
                draft,
                validation_decision=decision.decision,
                confirmations=list(applied.confirmations),
            ),
            session_revision=session.session_revision + 1,
        )
        return record

    def _latest_scan(self) -> ScanResult | None:
        if not self._session.latest_scan_id:
            return None
        return self._session.scans.get(self._session.latest_scan_id)

    def _latest_candidate(self) -> InterpretationCandidate | None:
        if not self._session.latest_candidate_id:
            return None
        return self._session.candidates.get(self._session.latest_candidate_id)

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
            resolved_path_identity(path): config
            for path, config in raw_configs.items()
            if isinstance(config, dict)
        }
        for carrier in label_carriers:
            raw_config = configs_by_path.get(lexical_path_identity(carrier))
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
    def _label_path_values(paths: Iterable[Any]) -> list[str]:
        return sorted(
            deduplicate_resolved_paths(paths),
            key=lexical_path_identity,
        )

    @staticmethod
    def _applied_carriers(
        candidate: InterpretationCandidate,
        plan: LabelImportPlan,
        target_files: list[Any],
        class_map: dict[str, str],
        configs: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Enrich reviewed run decisions with measured application facts."""
        path_key = cache(resolved_path_identity)
        counts = DataInterpretationSessionState._class_counts_by_target(
            target_files, path_key
        )
        targets_by_carrier: dict[str, list[str]] = {}
        for target, mapped in plan.file_mapping.items():
            targets_by_carrier.setdefault(path_key(mapped), []).append(target)
        codes_by_carrier = {
            lexical_path_identity(path): config["target_event_codes"]
            for path, config in configs.items()
            if "target_event_codes" in config
        }
        shared_codes = sorted(plan.selected_event_names or [])
        result = []
        for reviewed in candidate.label_carrier_plan:
            item = dict(reviewed)
            result.append(item)
            key = path_key(reviewed["path"])
            targets = sorted(targets_by_carrier.pop(key, []))
            if not targets:
                continue
            distributions = {target: counts.get(path_key(target)) for target in targets}
            shared = distributions[targets[0]]
            if not all(value == shared for value in distributions.values()):
                shared = None
            codes = codes_by_carrier.get(key, shared_codes)
            if codes and plan.mode == "sequence":
                item["selected_anchor"] = codes[0]
            elif not codes and shared:
                codes = DataInterpretationSessionState._inferred_target_events(
                    candidate, targets, sum(shared.values())
                )
                if codes:
                    item["selected_anchor"] = codes[0]
            item.update(
                selected_target_file=targets[0] if len(targets) == 1 else "",
                selected_target_files=targets,
                selected_target_event_codes=list(codes),
                applied_event_counts_by_target={
                    target: sum(value.values())
                    for target, value in distributions.items()
                    if value is not None
                },
                value_decisions={
                    **external_label_decisions(class_map, counts=shared),
                    **reviewed.get("value_decisions", {}),
                },
                run_class_map={**class_map, **reviewed.get("run_class_map", {})},
            )
            if plan.mode != "timestamp" and not item.get("selected_anchor"):
                item["selected_anchor"] = "trial order"
            if shared and item.get("label_row_count") is None:
                item["label_row_count"] = sum(shared.values())

        if targets_by_carrier:
            raise PreconditionError(
                "Applied labels do not match the reviewed carriers."
            )
        return result

    @staticmethod
    def _inferred_target_events(
        candidate: InterpretationCandidate, targets: list[str], label_rows: int
    ) -> list[str]:
        """Infer codes only if events cover every row on each recording."""
        if label_rows <= 0:
            return []
        preview = candidate.internal_event_preview
        scanned_files = preview.get("scanned_files") or candidate.selected_eeg_files
        totals = dict.fromkeys(targets, 0)
        codes = []
        for row in preview.get("candidate_label_events", []):
            if not isinstance(row, Mapping):
                continue
            code = str(row.get("event_code") or row.get("code") or "").strip()
            if not code:
                continue
            counts = event_counts_for_recordings(dict(row), targets, scanned_files)
            if (
                "file_counts" not in row
                and len(targets) == 1
                and (not scanned_files or scanned_files == targets)
                and isinstance(row.get("event_count"), int)
            ):
                counts = {targets[0]: row["event_count"]}
            if any(counts.values()):
                codes.append(code)
                for target, count in counts.items():
                    totals[target] += count
        return codes if all(value == label_rows for value in totals.values()) else []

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
        candidate: InterpretationCandidate,
        applied: AppliedInterpretation,
    ) -> dict[str, Any]:
        if not candidate.content_identity:
            return {}
        previous_identity = candidate.content_identity
        admitted_file_identities = {}
        files_by_role: dict[str, list[str]] = {}
        for item in previous_identity.get("files", []):
            if not isinstance(item, Mapping):
                continue
            path = str(item.get("path") or "")
            role = str(item.get("role") or "")
            if path.strip() and role != "label_carrier":
                admitted_file_identities[path] = item
                files_by_role.setdefault(role, []).append(path)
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
            bids_events_json_files=files_by_role.get("bids_events_json", []),
            bids_eeg_json_files=files_by_role.get("bids_eeg_json", []),
            bids_channels_files=files_by_role.get("bids_channels", []),
            admitted_file_identities=admitted_file_identities,
            class_map=applied.class_map,
            event_roles=applied.event_roles,
            run_event_mappings=applied.run_event_mappings,
        )

    @staticmethod
    def _post_load_event_roles(
        applied: AppliedInterpretation,
        candidate: InterpretationCandidate,
    ) -> dict[str, str]:
        roles = dict(applied.event_roles)
        roles["label_carrier"] = "external label or event source"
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
        path_key: Callable[[str], str],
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
            result[path_key(str(get_filepath()))] = {
                str(class_name): int(event_counts.get(int(event_code), 0))
                for class_name, event_code in event_id.items()
            }
        return result
