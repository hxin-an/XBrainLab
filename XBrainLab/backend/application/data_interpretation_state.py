"""Session state boundary for Data Interpretation commands."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from XBrainLab.backend.dataset.state import retained_recordings
from XBrainLab.backend.load_data.applied import (
    AppliedInterpretation,
    InterpretationDecision,
)
from XBrainLab.backend.load_data.bids_dataset_index import BidsDatasetIndex
from XBrainLab.backend.load_data.candidate import InterpretationCandidate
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

from .applied_label_projection import project_applied_labels
from .commands import (
    ApplyInterpretationCommand,
    Command,
    LabelImportPlan,
    PreviewInterpretationCommand,
    RemoveFilesCommand,
    TableEdit,
    ValidateInterpretationCommand,
)
from .epoch_handoff import (
    build_epoch_handoff,
    copy_run_event_mappings,
    retained_epoch_handoff,
)
from .errors import PreconditionError
from .state import InterpretationStateSnapshot


@dataclass(frozen=True)
class ImportReplaySource:
    """Original import inputs and applied table edits for script replay."""

    applied: AppliedInterpretation
    candidate: InterpretationCandidate
    source_kind: str
    source_hint: str
    recipe_path: str | None
    table_edits: tuple[TableEdit, ...] = ()

    def epoch_handoff(self) -> dict[str, Any]:
        """Only row removal changes which reviewed labels remain in the study."""
        files = self.applied.loaded_files
        for edit in self.table_edits:
            if isinstance(edit, RemoveFilesCommand):
                files = retained_recordings(files, edit.indices)
        return retained_epoch_handoff(self.applied, self.candidate, files)


class InterpretationSessionIdentity:
    """An opaque revision token. A detached or restored session gets its own."""

    __slots__ = ()


@dataclass(frozen=True)
class InterpretationSessionCheckpoint:
    """Complete review/session state for a revision-bound detached prepare."""

    # dataclasses.replace always creates a fresh token, including on rollback.
    identity: InterpretationSessionIdentity = field(
        default_factory=InterpretationSessionIdentity,
        init=False,
        repr=False,
        compare=False,
    )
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
    # A review and its directory snapshot must transfer and roll back together.
    bids_indexes: MappingProxyType[str, BidsDatasetIndex] = field(
        default_factory=lambda: MappingProxyType({}), repr=False
    )

    def detached(self) -> InterpretationSessionCheckpoint:
        # Share only the read-only snapshots. Mutable review payloads stay isolated.
        return deepcopy(self, {id(self.bids_indexes): self.bids_indexes})

    def with_index(
        self, index: BidsDatasetIndex | None, *keys: str
    ) -> MappingProxyType[str, BidsDatasetIndex]:
        if index is None:
            return self.bids_indexes
        bindings = dict(self.bids_indexes)
        for key in keys:
            if bindings.get(key) is not index:
                bindings.pop(key, None)
                bindings[key] = index
        # Keep at most four snapshots. Evict all aliases of the oldest together.
        if len({id(item) for item in bindings.values()}) > 4:
            oldest = next(iter(bindings.values()))
            bindings = {
                key: item for key, item in bindings.items() if item is not oldest
            }
        return MappingProxyType(bindings)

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


@dataclass(slots=True, repr=False, eq=False)
class StagedInterpretationSessionState:
    """Transfer detached session dictionaries exactly once."""

    _checkpoint: InterpretationSessionCheckpoint | None

    def __post_init__(self) -> None:
        if not isinstance(self._checkpoint, InterpretationSessionCheckpoint):
            raise TypeError("checkpoint must be InterpretationSessionCheckpoint")

    def take(self) -> InterpretationSessionCheckpoint:
        checkpoint = self._checkpoint
        if checkpoint is None:
            raise RuntimeError("staged interpretation session was already transferred")
        self._checkpoint = None
        return checkpoint


class DataInterpretationSessionState:
    """Own Data Interpretation lifecycle objects, IDs, and snapshots."""

    def __init__(self, *, data_filepath: Callable[[Any], str]) -> None:
        self._data_filepath = data_filepath
        self._session = InterpretationSessionCheckpoint()

    def _advance(self, **changes: Any) -> None:
        """Even a same-value edit invalidates outstanding preparations."""
        self._session = replace(self._session, **changes)

    def next_id(self, prefix: str) -> str:
        """Return the next lifecycle identifier for a Data Interpretation object."""
        counter = self._session.interpretation_counter + 1
        self._advance(interpretation_counter=counter)
        return f"{prefix}-{counter}"

    def checkpoint_session_state(self) -> InterpretationSessionCheckpoint:
        """Give detached preparation its own mutable review payloads."""
        return self._session.detached()

    def bids_index(self, review_id: str) -> BidsDatasetIndex | None:
        return self._session.bids_indexes.get(review_id)

    def previous_files(self, command: Command) -> tuple[tuple[str, int, str], ...]:
        """A preview of the same scan can reuse admitted file hashes, never choices."""
        if not isinstance(command, PreviewInterpretationCommand):
            return ()
        previous = self._latest_candidate()
        if not previous or previous.scan_id != (
            command.scan_id or self._session.latest_scan_id
        ):
            return ()
        return tuple(
            (
                str(row.get("path") or "").strip(),
                size,
                str(row.get("sha256") or "").strip(),
            )
            for row in previous.content_identity.get("files", []) or ()
            if isinstance(row, dict)
            and isinstance((size := row.get("file_bytes")), int)
            and not isinstance(size, bool)
        )

    @property
    def latest_candidate_id(self) -> str | None:
        return self._session.latest_candidate_id

    def stage_command(self, command: Command) -> StagedInterpretationSessionState:
        """Detach just the input selected by this command, excluding the archive."""
        current = self._session
        work = InterpretationSessionCheckpoint(
            interpretation_counter=current.interpretation_counter,
            latest_scan_id=current.latest_scan_id,
            bids_indexes=current.bids_indexes,
        )
        if isinstance(command, PreviewInterpretationCommand):
            scan_id = command.scan_id or current.latest_scan_id
            if scan_id and scan_id in current.scans:
                work.scans[scan_id] = current.scans[scan_id]
        elif isinstance(command, ValidateInterpretationCommand):
            key = command.candidate_id
            if key and key in current.candidates:
                work.candidates[key] = current.candidates[key]
        elif isinstance(command, ApplyInterpretationCommand):
            candidate = self.resolve_candidate(command.candidate_id)
            key = candidate.candidate_id
            work.candidates[key] = candidate
            work.validation_decisions[key] = current.validation_decisions[key]
            if key == current.latest_candidate_id:
                # Only Apply updates existing review rows with measured counts.
                scan_id = candidate.scan_id
                if scan_id in current.scans:
                    work.scans[scan_id] = current.scans[scan_id]
                work = replace(work, preview=current.preview, recipe=current.recipe)
        else:
            return StagedInterpretationSessionState(work)
        return StagedInterpretationSessionState(work.detached())

    def publish_command(
        self, command: Command, work: InterpretationSessionCheckpoint
    ) -> InterpretationSessionCheckpoint:
        """Merge command outputs and retain the displaced maps for rollback."""
        current = self._session
        merged = replace(
            current,
            interpretation_counter=work.interpretation_counter,
            validation_decisions=current.validation_decisions
            | work.validation_decisions,
        )
        if isinstance(command, ApplyInterpretationCommand):
            # Applying an older ID must not displace a newer pending preview.
            merged = replace(
                merged,
                applied=work.applied,
                edited_import=None,
                candidates=current.candidates | work.candidates,
                preview=work.preview or current.preview,
            )
        elif not isinstance(command, ValidateInterpretationCommand):
            merged = replace(
                merged,
                scans=current.scans | work.scans,
                bids_indexes=work.bids_indexes,
                candidates=current.candidates | work.candidates,
                latest_scan_id=work.latest_scan_id,
                preview=work.preview,
            )
        return self.publish_staged_session_state(merged)

    def session_identity(self) -> InterpretationSessionIdentity:
        """Capture the current lifecycle identity without copying its payloads."""
        return self._session.identity

    def session_identity_is_current(
        self,
        identity: InterpretationSessionIdentity,
    ) -> bool:
        """Return whether no interpretation-session mutation followed identity."""
        if not isinstance(identity, InterpretationSessionIdentity):
            raise TypeError("identity must be InterpretationSessionIdentity")
        return identity is self._session.identity

    def stage_session_state(self) -> StagedInterpretationSessionState:
        """Detach a completed preparation for one publication."""
        with self.transfer_session_state() as checkpoint:
            return StagedInterpretationSessionState(checkpoint)

    @contextmanager
    def transfer_session_state(self) -> Iterator[InterpretationSessionCheckpoint]:
        """Release the locked source's review only after the receiver commits."""
        session = self._session
        yield session
        self._session = InterpretationSessionCheckpoint()

    def publish_staged_session_state(
        self,
        checkpoint: InterpretationSessionCheckpoint,
    ) -> InterpretationSessionCheckpoint:
        """Adopt the prepared session and return the displaced state for rollback."""
        if not isinstance(checkpoint, InterpretationSessionCheckpoint):
            raise TypeError("checkpoint must be InterpretationSessionCheckpoint")
        previous = self._session
        self._session = replace(checkpoint)
        return previous

    def record_scan(
        self, scan: ScanResult, index: BidsDatasetIndex | None = None
    ) -> None:
        """Store a scan result and make it the latest review source."""
        self._session.scans[scan.scan_id] = scan
        self._advance(
            latest_scan_id=scan.scan_id,
            bids_indexes=self._session.with_index(index, scan.scan_id),
            preview=None,
        )

    def record_preview(
        self,
        candidate: InterpretationCandidate,
        preview: InterpretationPreview,
        *,
        scan: ScanResult | None = None,
        index: BidsDatasetIndex | None = None,
        decision: ValidationDecision | None = None,
    ) -> None:
        """Keep a subset preview without replacing the full discovery scan."""
        session = self._session
        key = candidate.candidate_id
        bindings = (
            session.with_index(index, key)
            if scan is None
            else session.with_index(index, key, scan.scan_id)
        )
        if scan is not None:
            session.scans[scan.scan_id] = scan
        if decision is not None:
            session.validation_decisions[key] = decision
        session.candidates[key] = candidate
        self._advance(
            latest_scan_id=candidate.scan_id,
            preview=preview,
            bids_indexes=bindings,
        )

    def record_validation(
        self,
        candidate_id: str,
        decision: ValidationDecision,
    ) -> None:
        """Store a validation decision for a candidate."""
        self._session.validation_decisions[candidate_id] = decision
        self._advance()

    def record_applied(self, applied: AppliedInterpretation) -> None:
        """Store an applied interpretation as downstream workflow truth."""
        self._advance(
            edited_import=None,
            applied=applied,
        )

    def record_recipe(
        self,
        recipe: ImportRecipe,
        *,
        recipe_path: str | None,
        reloaded_scan_id: str | None = None,
    ) -> None:
        """Keep the original artifact path for every reloaded scan."""
        if reloaded_scan_id and recipe_path:
            self._session.recipe_paths_by_scan[reloaded_scan_id] = recipe_path
        self._advance(
            recipe=recipe,
            latest_recipe_path=recipe_path or None,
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
            self._session.validation_decisions.get(preview.candidate_id)
            if preview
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
        warnings = preview or scan
        actions = decision if decision and decision.action_items else preview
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
        edited = self._session.edited_import
        epoch_handoff = (
            edited.epoch_handoff()
            if edited is not None
            else build_epoch_handoff(candidate_review, applied)
        )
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
            warnings=list(warnings.warnings) if warnings else [],
            action_items=[dict(item) for item in actions.action_items]
            if actions
            else [],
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

    def clear(self, *, force_revision: bool = True) -> None:
        """Invalidate the review while keeping the lifecycle ID sequence."""
        session = self._session
        if force_revision or session.has_review() or session.edited_import is not None:
            self._session = InterpretationSessionCheckpoint(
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
        self.clear(force_revision=False)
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
            self._advance()
            raise

    def _record_label_import_transaction(
        self, applied: AppliedInterpretation, plan: LabelImportPlan, targets: list[Any]
    ) -> dict[str, Any]:
        """Project measured targets and counts onto the exact candidate applied."""
        session = self._session
        candidate = self.resolve_candidate(applied.candidate_id)
        draft, updated = project_applied_labels(
            applied, candidate, plan, targets, self._data_filepath
        )
        # This is a detached projection. Apply rehashes every reviewed file after
        # loading and checks the original decisions before it can publish.
        decision = validate_interpretation_candidate(
            updated, recheck_content_identity=False
        )
        # Applying an older candidate by ID must preserve a newer pending review.
        preview = session.preview
        if preview is not None and preview.candidate_id == updated.candidate_id:
            preview = build_interpretation_preview(
                preview_id=preview.preview_id,
                decision=decision,
                candidate=updated,
                scan=session.scans.get(candidate.scan_id),
                recipe=session.recipe,
                resource_preflight=preview.resource_preflight,
            )

        self._advance(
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
        )
        return draft.label_imports[-1]

    def _latest_scan(self) -> ScanResult | None:
        if not self._session.latest_scan_id:
            return None
        return self._session.scans.get(self._session.latest_scan_id)

    def _latest_candidate(self) -> InterpretationCandidate | None:
        if not self._session.latest_candidate_id:
            return None
        return self._session.candidates.get(self._session.latest_candidate_id)
