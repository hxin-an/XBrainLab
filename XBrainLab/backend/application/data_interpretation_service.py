"""Data Interpretation command coordinator.

This module owns the Data Interpretation lifecycle state and application logic
that used to live inside ``ApplicationService``. ``ApplicationService`` remains
the command/result envelope and capability gate.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from XBrainLab.backend.dataset.state import (
    DatasetInterpretationPort,
    PreparedDatasetImport,
)
from XBrainLab.backend.load_data import bids_dataset_index as bids_index_module
from XBrainLab.backend.load_data.applied import (
    AppliedInterpretation,
    InterpretationDecision,
)
from XBrainLab.backend.load_data.bids_dataset_index import BidsDatasetIndex
from XBrainLab.backend.load_data.bids_resources import BidsEventsJsonReader
from XBrainLab.backend.load_data.bids_subject_catalog import (
    inspect_bids_subject_catalog,
)
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
    InterpretationResourceScope,
    build_interpretation_candidate,
    resolve_interpretation_resource_scope,
    selected_eeg_paths,
)
from XBrainLab.backend.load_data.content_identity import (
    identity_paths,
)
from XBrainLab.backend.load_data.file_observation import (
    FileChangedDuringReadError,
    open_stable_file,
)
from XBrainLab.backend.load_data.label_resource_reader import (
    AdmittedLabelResourceReader,
    LabelResourceSpec,
)
from XBrainLab.backend.load_data.path_identity import (
    CanonicalPathIdentityScope,
    normalized_path_identity,
)
from XBrainLab.backend.load_data.placement import placement_messages
from XBrainLab.backend.load_data.recipe import (
    IMPORT_RECIPE_MAX_BYTES,
    ImportRecipe,
    ImportRecipeTooLargeError,
    build_import_recipe,
    choices_from_import_recipe,
    parse_import_recipe,
    read_import_recipe_bytes,
)
from XBrainLab.backend.load_data.resource_reader import AdmittedResourceReader
from XBrainLab.backend.load_data.review import (
    ValidationDecision,
    build_interpretation_preview,
    validate_interpretation_candidate,
)
from XBrainLab.backend.load_data.scan import (
    ScanPreflightScope,
    ScanResult,
    discover_explicit_file_preflight_scope,
    discover_source_preflight_scope,
    scan_source_path,
)
from XBrainLab.backend.utils.filesystem_identity import (
    filesystem_change_time_ns,
)

from .command_gate import command_access
from .commands import (
    ApplyInterpretationCommand,
    Command,
    CommandName,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    TableEdit,
    ValidateInterpretationCommand,
)
from .data_interpretation_apply import DataInterpretationApplyService
from .data_interpretation_apply_preparation import (
    InterpretationApplyPlan,
    PipelineStateIdentity,
    PreparedInterpretationApply,
    assert_source_content_boundaries_match,
    assert_source_file_boundaries_current,
    capture_source_file_boundaries,
)
from .data_interpretation_discovery_preparation import (
    DiscoveryCommand,
    InterpretationDiscoveryPlan,
    PreparedInterpretationDiscovery,
    _AdmissionKey,
    _PreviewResourceAdmission,
    _resource_keys,
)
from .data_interpretation_state import (
    DataInterpretationSessionState,
    InterpretationSessionCheckpoint,
    StagedInterpretationSessionState,
)
from .errors import (
    ApplicationError,
    ConfirmationRequiredError,
    PreconditionError,
)
from .label_resource_admission import admit_label_resources
from .owned_work import owned_work_checkpoint, owned_work_commit_boundary
from .pipeline_transaction import PipelineStateTransaction
from .resource_guard import (
    ResourcePreflightResult,
    ResourceRiskLevel,
    available_ram_bytes,
    check_import_resource_preflight,
    enforce_resource_preflight,
)
from .resource_receipt import (
    PreflightReceiptAuthority,
    fingerprint_resource_preflight,
    fingerprint_resource_scope,
)
from .results import ErrorType, HandlerResult
from .state import InterpretationStateSnapshot, PreparedCommandBoundary

_BIDS_STRUCTURE_CHANGED = (
    "The BIDS dataset structure changed after preview; preview and "
    "review the source again before import."
)


def _deduplicate_resource_paths(paths: list[str]) -> list[str]:
    """Preserve display spelling while collapsing filesystem-equivalent paths."""
    result: list[str] = []
    seen: set[str] = set()
    for path in paths:
        identity = normalized_path_identity(path)
        if not identity or identity in seen:
            continue
        seen.add(identity)
        result.append(path)
    return result


def _stat_change_time_is_reliable() -> bool:
    """Return whether ``st_ctime`` tracks content-changing metadata updates."""
    # Native Windows exposes creation time as st_ctime. A same-size rewrite can
    # therefore restore mtime and evade a stat-only cache check. In that
    # environment candidate content digests must be recomputed instead of reused.
    return os.name != "nt"


@dataclass(frozen=True, slots=True)
class _PreviewRequest:
    """Keep review choices, confirmation and recipe identity together."""

    command: (
        ReviewInterpretationCommand
        | PreviewInterpretationCommand
        | ReloadInterpretationRecipeCommand
    )
    choices: dict[str, Any]
    candidate_id: str | None = None
    recipe_path: str | None = None
    recipe_scope: dict[str, Any] | None = None


def _stale_bids_review(reason: str) -> PreconditionError:
    return PreconditionError(
        reason,
        diagnostics={
            "code": "bids_dataset_structure_changed_after_review",
            "state_preserved": True,
            "next_action": "preview_and_review_again",
        },
    )


def _reviewed_bids_index_change_reason(
    state: DataInterpretationSessionState,
    candidate: InterpretationCandidate,
) -> str | None:
    if candidate.source_kind != "bids" or not candidate.bids.get("is_bids"):
        return None
    root = str(candidate.bids.get("root") or candidate.source_path).strip()
    if not root:
        return "The reviewed BIDS dataset root is no longer available."
    index = state.bids_index(candidate.candidate_id)
    if index is None or not index.matches_root(root) or not index.is_current():
        return _BIDS_STRUCTURE_CHANGED
    return None


def _apply_admission_key(
    candidate: InterpretationCandidate, paths: list[str]
) -> _AdmissionKey:
    return (
        CommandName.APPLY_INTERPRETATION.value,
        candidate.candidate_id,
        _resource_keys(paths),
    )


def _reusable_safe_admission(
    admissions: Mapping[_AdmissionKey, _PreviewResourceAdmission],
    *,
    cache_key: _AdmissionKey,
    scope: InterpretationResourceScope | None = None,
) -> _PreviewResourceAdmission | None:
    cached = admissions.get(cache_key)
    if cached is None:
        return None
    if cache_key[0] == CommandName.APPLY_INTERPRETATION.value and (
        not _stat_change_time_is_reliable()
        or not cached.matches_apply_scope(cache_key[2])
    ):
        return None
    # Detached Apply may read, but never evict from, the live review cache.
    return cached.refreshed(scope or cached.resource_scope, available_ram_bytes())


def _candidate_resource_paths(candidate: InterpretationCandidate) -> list[str]:
    """Return the deduplicated EEG and external-label apply scope."""
    return _deduplicate_resource_paths(
        [
            *candidate.selected_eeg_files,
            *candidate.label_carriers,
            *identity_paths(candidate.content_identity),
        ]
    )


def _resource_scope_entries(paths: list[str]) -> list[dict[str, Any]]:
    """Return deterministic file identities without reading EEG payloads."""
    entries: list[dict[str, Any]] = []
    normalized_paths = sorted(
        {str(Path(raw_path).expanduser().resolve(strict=False)) for raw_path in paths},
    )
    for resolved in normalized_paths:
        path = Path(resolved)
        try:
            stat = path.stat()
            changed_ns = filesystem_change_time_ns(path, stat)
        except OSError as exc:
            entries.append(
                {
                    "path": resolved,
                    "status": "unavailable",
                    "error": exc.__class__.__name__,
                },
            )
            continue
        entries.append(
            {
                "path": resolved,
                "status": "available",
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "ctime_ns": changed_ns,
                "device": stat.st_dev,
                "inode": stat.st_ino,
            },
        )
    return entries


@dataclass(slots=True)
class _ReviewPreparation:
    """Build a review without access to the dataset or pipeline transaction."""

    state: DataInterpretationSessionState
    receipts: Mapping[CommandName, PreflightReceiptAuthority]
    admissions: dict[_AdmissionKey, _PreviewResourceAdmission]

    def prepare(self, command: DiscoveryCommand) -> tuple[str, dict[str, Any]]:
        if isinstance(command, ScanSourceCommand):
            return self._prepare_scan_source(command)
        if isinstance(command, ReviewInterpretationCommand):
            return self._prepare_review_interpretation(command)
        if isinstance(command, PreviewInterpretationCommand):
            return self._prepare_preview_interpretation(command)
        return self._prepare_validate_interpretation(command)

    def _review_index(
        self, scan: ScanResult, scope: ScanPreflightScope | None
    ) -> BidsDatasetIndex | None:
        # An explicit hint also creates a provisional index for ordinary folders.
        # Those entries must never evict a reviewed BIDS snapshot.
        if not scan.bids.get("is_bids"):
            return None
        return scope.bids_index if scope else self.state.bids_index(scan.scan_id)

    def _prepare_scan_source(
        self,
        command: ScanSourceCommand,
    ) -> tuple[str, dict[str, Any]]:
        """Discover a source in the detached interpretation session."""
        if command.catalog_only:
            source_hint = str(command.source_hint).strip().casefold()
            if source_hint not in {"auto", "bids"}:
                raise ValueError(
                    "Catalog-only discovery requires an auto or BIDS source."
                )
            if source_hint == "bids":
                bids_index = self._bids_index_for_hint(command.source_path, "bids")
                catalog = inspect_bids_subject_catalog(
                    command.source_path,
                    bids_index=bids_index,
                )
                return (
                    f"Found {catalog['subject_count']} BIDS subject(s).",
                    {
                        "payload_type": "bids_subject_catalog",
                        "bids_subject_catalog": catalog,
                    },
                )

            scope = discover_source_preflight_scope(
                source_path=command.source_path,
                source_hint="auto",
                bids_index=self._bids_index_for_hint(
                    command.source_path,
                    "auto",
                ),
            )
            diagnostics: dict[str, Any] = {
                "payload_type": "source_classification",
                "source_kind": scope.source_kind,
            }
            if scope.source_kind == "bids":
                catalog = inspect_bids_subject_catalog(
                    scope.source_path,
                    bids_index=scope.bids_index,
                )
                diagnostics["bids_subject_catalog"] = catalog
            return (
                f"Detected {scope.source_kind} EEG source.",
                diagnostics,
            )
        scan_id = self.state.next_id("scan")
        scope = discover_source_preflight_scope(
            source_path=command.source_path,
            source_hint=command.source_hint,
            label_sources=command.label_sources,
            selected_bids_subjects=command.selected_bids_subjects,
            bids_index=self._bids_index_for_hint(
                command.source_path,
                command.source_hint,
            ),
        )
        paths = scope.paths
        preflight = check_import_resource_preflight(paths)
        path_identity_scope = CanonicalPathIdentityScope.from_admitted_paths(paths)
        resource_reader = AdmittedResourceReader.from_resource_preflight(
            paths,
            preflight,
            path_identity_scope=path_identity_scope,
        )
        scan = scan_source_path(
            scan_id=scan_id,
            source_path=command.source_path,
            source_hint=command.source_hint,
            label_sources=command.label_sources,
            preflight_scope=scope,
            materialize_metadata=False,
            resource_reader=resource_reader,
        )
        # Resolve parser dependencies for every format. A malformed .vhdr
        # or .set must still fail here even if no BIDS admission can be cached.
        preview_scope = resolve_interpretation_resource_scope(
            scan,
            {},
            bids_events_json_by_carrier=scope.bids_events_json_by_carrier,
        )
        if (
            preflight.risk_level is ResourceRiskLevel.SAFE
            and scan.bids.get("is_bids")
            and all(resource_reader.admits(path) for path in preview_scope.paths)
        ):
            preview_admission = _PreviewResourceAdmission(
                preflight=preflight,
                resource_reader=resource_reader,
                bids_events_json_reader=BidsEventsJsonReader.from_resource_preflight(
                    preview_scope.bids_events_json_files,
                    preflight,
                    candidates_by_carrier=(preview_scope.bids_events_json_by_carrier),
                ),
                resource_scope=preview_scope,
                scan_preflight_scope=scope,
            )
            self._remember_safe_admission(
                self._preview_admission_cache_key(scan, preview_scope.paths),
                preview_admission,
            )
        self.state.record_scan(scan, self._review_index(scan, scope))
        return (
            f"Scanned source and found {len(scan.eeg_files)} EEG file(s).",
            {
                "payload_type": "scan_result",
                "scan_result": scan.to_dict(),
            },
        )

    def _prepare_review_interpretation(
        self,
        command: ReviewInterpretationCommand,
    ) -> tuple[str, dict[str, Any]]:
        """Build and validate a review in the detached session."""
        scan, admission = self._scan_after_resource_preflight(
            request=_PreviewRequest(command, command.choices),
            source_path=command.source_path,
            source_hint=command.source_hint,
            label_sources=command.label_sources,
        )
        owned_work_checkpoint("Preparing interpretation candidate")
        return self._finish_review(scan, admission, command.choices)

    def _prepare_preview_interpretation(
        self,
        command: PreviewInterpretationCommand,
    ) -> tuple[str, dict[str, Any]]:
        """Build one preview in the detached session."""
        scan = self.state.resolve_scan(command.scan_id)
        request = _PreviewRequest(command, command.choices, scan.scan_id)
        replace_scan = False
        selected_eeg_files = {
            str(Path(path).expanduser().resolve(strict=False))
            for path in selected_eeg_paths(command.choices).values()
        }
        scanned_eeg_files = {
            str(Path(path).expanduser().resolve(strict=False))
            for path in scan.eeg_files
        }
        selected_scope_changed = not selected_eeg_files.issubset(scanned_eeg_files)
        scan_index = self.state.bids_index(scan.scan_id)
        if (
            not scan.bids.get("metadata_materialized")
            or selected_scope_changed
            or (
                scan.bids.get("is_bids")
                and (scan_index is None or not scan_index.is_current())
            )
        ):
            # Keep discovery available when the preview selects a subset.
            replace_scan = not (
                selected_eeg_files
                and scanned_eeg_files
                and selected_eeg_files != scanned_eeg_files
            )
            cached_materialization = self._materialize_cached_bids_scan(
                scan=scan,
                choices=command.choices,
            )
            if cached_materialization is not None:
                scan, admission = cached_materialization
            else:
                scan, admission = self._scan_after_resource_preflight(
                    previous_scan=scan,
                    source_path=scan.source_path,
                    source_hint=scan.source_hint,
                    label_sources=list(scan.label_sources),
                    request=request,
                )
        else:
            admission = self._resolve_preview_resource_preflight(
                scan=scan,
                request=request,
                scope=resolve_interpretation_resource_scope(scan, command.choices),
            )
        return self._finish_review(
            scan,
            admission,
            command.choices,
            preview_only=True,
            replace_scan=replace_scan,
        )

    def _finish_review(
        self,
        scan: ScanResult,
        admission: _PreviewResourceAdmission,
        choices: dict[str, Any],
        *,
        recipe: ImportRecipe | None = None,
        recipe_path: str = "",
        preview_only: bool = False,
        replace_scan: bool = True,
    ) -> tuple[str, dict[str, Any]]:
        """Build one preview and project the same admitted data for every review."""
        candidate_id = self.state.next_id("candidate")
        preview_id = self.state.next_id("preview")
        candidate = build_interpretation_candidate(
            candidate_id=candidate_id,
            scan=scan,
            choices=choices,
            known_label_carriers=admission.known_label_carriers,
            bids_events_json_reader=admission.bids_events_json_reader,
            resource_reader=admission.resource_reader,
            resource_scope=admission.resource_scope,
            admitted_content_identities=(
                self._latest_admitted_content_identities(
                    admission, expected_scan_id=scan.scan_id
                )
                if admission.admission_cache_reused
                else None
            ),
        )
        if recipe is None and _stat_change_time_is_reliable():
            self._remember_safe_admission(
                _apply_admission_key(candidate, _candidate_resource_paths(candidate)),
                admission,
            )
        preview = build_interpretation_preview(
            preview_id=preview_id,
            candidate=candidate,
            scan=scan,
            recipe=recipe,
            remap_scan=admission.scan_preflight_scope if recipe is not None else None,
            resource_preflight=admission.to_diagnostics(),
        )
        payload = {
            "candidate": candidate.to_public_dict(),
            "preview": preview.to_dict(),
            "resource_preflight": deepcopy(preview.resource_preflight),
        }
        index = self._review_index(scan, admission.scan_preflight_scope)
        # Only a combined review validates here. Validate and Apply recheck the bytes.
        decision = (
            None
            if preview_only
            else validate_interpretation_candidate(
                candidate, recheck_content_identity=False
            )
        )
        self.state.record_preview(
            candidate,
            preview,
            scan=scan if replace_scan else None,
            index=index,
            decision=decision,
        )
        if decision is None:
            return "Interpretation preview ready.", {
                "payload_type": "interpretation_preview",
                **payload,
            }
        payload.update(
            scan_result=scan.to_dict(), validation_decision=decision.to_dict()
        )
        if recipe is None:
            return f"Interpretation review: {decision.decision}.", {
                "payload_type": "interpretation_review",
                **payload,
            }
        self.state.record_recipe(
            recipe, recipe_path=recipe_path, reloaded_scan_id=scan.scan_id
        )
        return "Interpretation recipe reloaded for review.", {
            "payload_type": "recipe_reload_preview",
            "recipe": recipe.to_public_dict(),
            **payload,
        }

    def _prepare_validate_interpretation(
        self,
        command: ValidateInterpretationCommand,
    ) -> tuple[str, dict[str, Any]]:
        """Recheck reviewed content in the detached session."""
        candidate = self.state.resolve_candidate(command.candidate_id)
        if bids_index_reason := _reviewed_bids_index_change_reason(
            self.state, candidate
        ):
            candidate = replace(
                candidate,
                blocked_reasons=[*candidate.blocked_reasons, bids_index_reason],
            )
        decision = validate_interpretation_candidate(candidate)
        self.state.record_validation(candidate.candidate_id, decision)
        return (
            f"Interpretation validation: {decision.decision}.",
            {
                "payload_type": "validation_decision",
                "validation_decision": decision.to_dict(),
            },
        )

    def _resolve_preview_resource_preflight(
        self,
        *,
        scan: ScanResult,
        request: _PreviewRequest,
        scope: InterpretationResourceScope,
        metadata_files: list[str] | None = None,
    ) -> _PreviewResourceAdmission:
        """Check all payloads before candidate preview may materialize labels."""
        paths = [*scope.paths, *(metadata_files or [])]
        if request.recipe_path:
            paths.append(request.recipe_path)
        resource_paths = _deduplicate_resource_paths(paths)
        receipt_authority = self.receipts[request.command.name]
        # A new participants.tsv must invalidate an earlier SAFE review.
        cache_key = self._preview_admission_cache_key(
            scan, resource_paths, receipt_authority.command_name
        )
        cached_admission = _reusable_safe_admission(
            self.admissions,
            cache_key=cache_key,
            scope=scope,
        )
        preflight = (
            cached_admission.preflight
            if cached_admission is not None
            else check_import_resource_preflight(resource_paths)
        )
        fingerprints = None
        if preflight.requires_confirmation:
            fingerprints = {
                "scope_fingerprint": fingerprint_resource_scope(
                    {
                        "command": receipt_authority.command_name,
                        "context": {
                            "scan_id": scan.scan_id,
                            "source_path": scan.source_path,
                            "source_hint": scan.source_hint,
                            "source_kind": scan.source_kind,
                            "label_sources": list(scan.label_sources),
                        },
                        "resources": _resource_scope_entries(resource_paths),
                    }
                ),
                "configuration_fingerprint": fingerprint_resource_scope(
                    {"choices": request.choices, **(request.recipe_scope or {})}
                ),
                "preflight_fingerprint": fingerprint_resource_preflight(preflight),
            }
        receipt_reused = receipt_authority.authorize_preflight(
            preflight,
            confirmed=request.command.resource_preflight_confirmed,
            token=request.command.resource_preflight_token,
            reuse_pending=not request.command.resource_preflight_confirmed,
            candidate_id=request.candidate_id,
            fingerprints=fingerprints,
        )
        if cached_admission is not None:
            # Only SAFE admissions are reused, so no confirmation was consumed.
            return cached_admission
        bids_events_json_reader = BidsEventsJsonReader.from_resource_preflight(
            scope.bids_events_json_files,
            preflight,
            candidates_by_carrier=scope.bids_events_json_by_carrier,
        )
        sidecar_paths = {
            normalized_path_identity(path) for path in scope.bids_events_json_files
        }
        path_identity_scope = CanonicalPathIdentityScope.from_admitted_paths(
            resource_paths
        )
        resource_reader = AdmittedResourceReader.from_resource_preflight(
            [
                path
                for path in resource_paths
                if normalized_path_identity(path) not in sidecar_paths
            ],
            preflight,
            dependent_files=scope.eeg_dependencies_by_file,
            path_identity_scope=path_identity_scope,
        )
        admission = _PreviewResourceAdmission(
            preflight=preflight,
            resource_reader=resource_reader,
            bids_events_json_reader=bids_events_json_reader,
            resource_scope=scope,
            confirmation_receipt_reused=receipt_reused,
        )
        self._remember_safe_admission(cache_key, admission)
        return admission

    @staticmethod
    def _preview_admission_cache_key(
        scan: ScanResult,
        paths: list[str],
        command_name: str = CommandName.PREVIEW_INTERPRETATION.value,
    ) -> _AdmissionKey:
        keys = {normalized_path_identity(path) for path in paths}
        keys.discard("")
        return command_name, scan.scan_id, tuple(sorted(keys))

    def _materialize_cached_bids_scan(
        self,
        *,
        scan: ScanResult,
        choices: dict[str, Any],
    ) -> tuple[ScanResult, _PreviewResourceAdmission] | None:
        """Materialize one unchanged BIDS scan without repeating discovery."""
        if not scan.bids.get("is_bids"):
            return None
        scope = resolve_interpretation_resource_scope(scan, choices)
        admission = _reusable_safe_admission(
            self.admissions,
            cache_key=self._preview_admission_cache_key(scan, scope.paths),
            scope=scope,
        )
        if admission is None or admission.scan_preflight_scope is None:
            return None
        return self._materialize_admitted_scan(
            scan.scan_id, admission.scan_preflight_scope, admission, choices
        )

    @staticmethod
    def _materialize_admitted_scan(
        scan_id: str,
        scope: ScanPreflightScope,
        admission: _PreviewResourceAdmission,
        choices: dict[str, Any],
    ) -> tuple[ScanResult, _PreviewResourceAdmission]:
        """Refresh candidate metadata without widening the admitted sidecar catalog."""
        scan = scan_source_path(
            scan_id=scan_id,
            source_path=scope.source_path,
            source_hint=scope.source_hint,
            label_sources=scope.label_sources,
            preflight_scope=scope,
            materialize_metadata=True,
            resource_reader=admission.resource_reader,
        )
        return scan, replace(
            admission,
            scan_preflight_scope=scope,
            resource_scope=resolve_interpretation_resource_scope(
                scan,
                choices,
                bids_events_json_by_carrier=admission.resource_scope.bids_events_json_by_carrier,
            ),
        )

    def _latest_admitted_content_identities(
        self,
        admission: _PreviewResourceAdmission,
        *,
        expected_scan_id: str,
    ) -> dict[str, dict[str, Any]]:
        if not _stat_change_time_is_reliable():
            return {}
        try:
            candidate = self.state.resolve_candidate(None)
        except PreconditionError:
            return {}
        if candidate.scan_id != expected_scan_id:
            return {}
        return admission.admitted_identities(candidate)

    def _remember_safe_admission(
        self,
        cache_key: _AdmissionKey,
        admission: _PreviewResourceAdmission,
    ) -> None:
        if admission.preflight.risk_level is not ResourceRiskLevel.SAFE:
            return
        if (
            cache_key[0] == CommandName.APPLY_INTERPRETATION.value
            and not admission.matches_apply_scope(cache_key[2])
        ):
            return
        self.admissions[cache_key] = admission
        while len(self.admissions) > 8:
            self.admissions.pop(next(iter(self.admissions)))

    @staticmethod
    def _bids_index_for_hint(
        source_path: str, source_hint: str
    ) -> BidsDatasetIndex | None:
        if str(source_hint or "auto").strip().casefold() not in {"auto", "bids"}:
            return None
        return bids_index_module.current_bids_dataset_index_for_path(source_path)

    def _scan_after_resource_preflight(
        self,
        *,
        request: _PreviewRequest,
        source_path: str,
        source_hint: str,
        label_sources: list[str],
        previous_scan: ScanResult | None = None,
    ) -> tuple[ScanResult, _PreviewResourceAdmission]:
        """Admit scan payloads and metadata before BIDS tables are parsed."""
        scan_id = previous_scan.scan_id if previous_scan else None
        choices = request.choices
        selected_eeg_files = list(selected_eeg_paths(choices).values())
        if str(source_hint).strip().lower() == "file" and selected_eeg_files:
            scope = discover_explicit_file_preflight_scope(
                source_path=source_path,
                selected_eeg_files=selected_eeg_files,
                label_sources=label_sources,
            )
        else:
            scope = discover_source_preflight_scope(
                source_path=source_path,
                source_hint=source_hint,
                label_sources=label_sources,
                # Rediscovery must not silently widen a subject selection.
                selected_bids_subjects=self._selected_bids_subjects(choices)
                or (
                    previous_scan.bids.get("selected_subjects")
                    if previous_scan
                    else None
                ),
                bids_index=self._bids_index_for_hint(source_path, source_hint),
            )
        if (
            previous_scan
            and previous_scan.bids.get("is_bids")
            and (scope.source_kind != "bids" or not scope.bids.get("is_bids"))
        ):
            # Losing a BIDS root must not broaden a subject scan to a folder.
            raise _stale_bids_review(_BIDS_STRUCTURE_CHANGED)
        provisional_scan_id = scan_id or "resource-preflight"
        selection_scan = scope.selection_scan_result(scan_id=provisional_scan_id)
        selection_resource_scope = resolve_interpretation_resource_scope(
            selection_scan,
            choices,
            bids_events_json_by_carrier=scope.bids_events_json_by_carrier,
        )
        admission = self._resolve_preview_resource_preflight(
            scan=selection_scan,
            request=request,
            metadata_files=scope.metadata_files,
            scope=selection_resource_scope,
        )
        scan, admission = self._materialize_admitted_scan(
            scan_id or self.state.next_id("scan"), scope, admission, choices
        )
        # Review and Reload use the provisional key. Only Preview looks up a
        # materialized scan ID, and Apply is keyed by candidate ID.
        if scan_id:
            self._remember_safe_admission(
                self._preview_admission_cache_key(scan, admission.resource_scope.paths),
                admission,
            )
        return scan, admission

    @staticmethod
    def _selected_bids_subjects(choices: dict[str, Any]) -> list[str]:
        raw_subjects = choices.get("selected_bids_subjects", [])
        if not isinstance(raw_subjects, (list, tuple)):
            return []
        return [str(value).strip() for value in raw_subjects if str(value).strip()]

    def reload(
        self,
        command: ReloadInterpretationRecipeCommand,
        recipe: ImportRecipe,
        recipe_path: str,
        encoded: bytes,
    ) -> tuple[str, dict[str, Any]]:
        choices = choices_from_import_recipe(recipe)
        scan, admission = self._scan_after_resource_preflight(
            source_path=recipe.source_path,
            source_hint=recipe.source_kind or "recipe",
            label_sources=recipe.label_sources,
            request=_PreviewRequest(
                command,
                choices,
                candidate_id=recipe.recipe_id,
                recipe_path=recipe_path,
                recipe_scope={
                    "stage": "source_preview",
                    "recipe_content_sha256": hashlib.sha256(encoded).hexdigest(),
                    "recipe": recipe.to_dict(),
                },
            ),
        )
        return self._finish_review(
            scan, admission, choices, recipe=recipe, recipe_path=recipe_path
        )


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
        review = _ReviewPreparation(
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
        label_resources = self._admitted_reviewed_label_resources(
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
            expected_count = len(candidate.selected_eeg_files)
            if (
                prepared_dataset.errors
                or prepared_dataset.success_count != expected_count
            ):
                errors = list(prepared_dataset.errors)
                raise ApplicationError(
                    message=(
                        "Failed to apply interpretation without changing the active "
                        f"dataset: loaded {prepared_dataset.success_count}/"
                        f"{expected_count} file(s)"
                        + (f"; errors: {errors}" if errors else ".")
                    ),
                    error_type=ErrorType.RUNTIME,
                    recoverable=True,
                    diagnostics={
                        "errors": errors,
                        "success_count": prepared_dataset.success_count,
                        "expected_count": expected_count,
                        "state_preserved": True,
                    },
                )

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
        self._ensure_label_apply_succeeded(candidate, label_apply)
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
        elif label_apply.get("status") == "failed":
            message += (
                " Reviewed labels were not applied: "
                f"{label_apply.get('reason', 'unknown error')}."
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
        if reason := _reviewed_bids_index_change_reason(self.state, candidate):
            raise _stale_bids_review(reason)

    @staticmethod
    def _admitted_reviewed_label_resources(
        candidate: InterpretationCandidate,
        preflight: ResourcePreflightResult,
    ) -> AdmittedLabelResourceReader | None:
        specs: list[LabelResourceSpec] = []
        for plan in candidate.label_carrier_plan:
            path = str(plan.get("path") or "").strip()
            if not path:
                continue
            time_model = str(plan.get("time_model") or "").strip().lower()
            sequence_only = time_model == "trial_order"
            anchor = (
                None
                if sequence_only
                else (str(plan.get("selected_anchor") or "").strip() or None)
            )
            placement = str(plan.get("placement_method") or "").strip().lower()
            duration = None
            if anchor and placement != "event_code":
                duration = (
                    str(plan.get("selected_duration_field") or "").strip() or None
                )
            specs.append(
                LabelResourceSpec(
                    path=path,
                    label_field=str(plan.get("selected_label_field") or "").strip()
                    or None,
                    anchor=anchor,
                    duration_field=duration,
                    sequence_only=sequence_only,
                )
            )
        if not specs:
            return None
        return admit_label_resources(specs, preflight)

    def _resolve_apply_resource_preflight(
        self,
        *,
        command: ApplyInterpretationCommand,
        candidate: InterpretationCandidate,
    ) -> tuple[ResourcePreflightResult, bool]:
        """Return one current preflight without trusting stale UI confirmation."""
        resource_paths = _candidate_resource_paths(candidate)
        owned_work_checkpoint("Binding reviewed import resource scope")
        # Bind the source metadata before estimating, even for a cached admission.
        entries = _resource_scope_entries(resource_paths)
        cached = _reusable_safe_admission(
            self._safe_preview_admissions,
            cache_key=_apply_admission_key(candidate, resource_paths),
        )
        if cached is not None:
            preflight = cached.preflight
        else:
            owned_work_checkpoint("Estimating reviewed import resources")
            preflight = check_import_resource_preflight(resource_paths)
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

    def _ensure_label_apply_succeeded(
        self,
        candidate: InterpretationCandidate,
        label_apply: dict[str, Any],
    ) -> None:
        if (
            not candidate.label_carrier_plan
            or candidate.choices.get("skip_labels")
            or label_apply.get("status") == "applied"
        ):
            return
        # A rewritten payload may fail materialization before the final hash.
        # Report changed bytes before interpreting this as a placement error.
        candidate.verify_content()
        raise ApplicationError(
            message=(
                "Failed to apply interpretation without changing the active "
                "dataset: "
                + str(label_apply.get("reason") or "label application failed")
            ),
            error_type=ErrorType.VALIDATION,
            recoverable=True,
            diagnostics={
                "label_apply": dict(label_apply),
                "state_preserved": True,
            },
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
        recipe_path = self._validate_recipe_input(command.recipe_path)
        recipe_preflight = check_import_resource_preflight([recipe_path])
        # Recipe JSON is hard-capped at 1 MiB. Enforce a blocking result before
        # parsing, then include the recipe in the one authoritative combined
        # preview check below so one UI consent never has to cross two challenges.
        if recipe_preflight.blocking:
            enforce_resource_preflight(recipe_preflight, confirmed=False)
        recipe_reader = AdmittedResourceReader.from_resource_preflight(
            [recipe_path],
            recipe_preflight,
        )
        try:
            with recipe_reader.guard(
                [recipe_path],
                purpose="import recipe reload",
            ):
                encoded = self._read_stable_recipe(Path(recipe_path))
                recipe = parse_import_recipe(encoded)
        except ImportRecipeTooLargeError as exc:
            raise self._oversized_recipe_error(
                path=Path(recipe_path),
                file_bytes=exc.file_bytes_at_least,
                file_bytes_is_lower_bound=True,
            ) from exc
        review = _ReviewPreparation(
            self.state, self._receipts, self._safe_preview_admissions
        )
        return review.reload(command, recipe, recipe_path, encoded)

    @staticmethod
    def _read_stable_recipe(path: Path) -> bytes:
        """Bind the bounded recipe to both the admitted path and open file."""
        try:
            with open_stable_file(path) as (handle, _, _):
                return read_import_recipe_bytes(path, handle)
        except FileChangedDuringReadError as exc:
            raise PreconditionError(
                f"Import recipe changed while it was being identified: {path}.",
                diagnostics={
                    "code": "interpretation_recipe_changed_during_fingerprint",
                    "path": str(path),
                },
            ) from exc
        except OSError as exc:
            raise DataInterpretationCommandService._unavailable_recipe_error(
                path, exc
            ) from exc

    @staticmethod
    def _validate_recipe_input(recipe_path: str) -> str:
        """Resolve a recipe whose size is safe for the existing JSON loader."""
        path = Path(recipe_path).expanduser()
        try:
            stat = path.stat()
        except OSError as exc:
            raise DataInterpretationCommandService._unavailable_recipe_error(
                path, exc
            ) from exc
        if not path.is_file():
            raise PreconditionError(
                f"Import recipe must be a JSON file: {path}.",
                diagnostics={
                    "recipe_input": {
                        "risk_level": "blocking",
                        "path": str(path),
                        "message": "The selected recipe path is not a file.",
                    },
                },
            )
        resolved = path.resolve()
        file_bytes = max(int(stat.st_size), 0)
        if file_bytes > IMPORT_RECIPE_MAX_BYTES:
            raise DataInterpretationCommandService._oversized_recipe_error(
                path=resolved,
                file_bytes=file_bytes,
            )
        return str(resolved)

    @staticmethod
    def _unavailable_recipe_error(path: Path, exc: OSError) -> PreconditionError:
        return PreconditionError(
            f"Import recipe is unavailable: {path}.",
            diagnostics={
                "recipe_input": {
                    "risk_level": "blocking",
                    "path": str(path),
                    "message": str(exc),
                }
            },
        )

    @staticmethod
    def _oversized_recipe_error(
        *,
        path: Path,
        file_bytes: int,
        file_bytes_is_lower_bound: bool = False,
    ) -> PreconditionError:
        qualifier = "at least " if file_bytes_is_lower_bound else ""
        message = (
            f"Import recipe is {qualifier}{file_bytes} bytes, above the bounded "
            f"{IMPORT_RECIPE_MAX_BYTES}-byte input limit. Choose a smaller recipe "
            "JSON file."
        )
        diagnostics: dict[str, Any] = {
            "risk_level": "blocking",
            "path": str(path),
            "max_bytes": IMPORT_RECIPE_MAX_BYTES,
            "message": message,
        }
        size_key = "file_bytes_at_least" if file_bytes_is_lower_bound else "file_bytes"
        diagnostics[size_key] = file_bytes
        return PreconditionError(
            message,
            diagnostics={"recipe_input": diagnostics},
        )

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
