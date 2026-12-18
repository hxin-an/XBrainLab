"""Prepare a review from an isolated session without dataset or publication access."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any

from XBrainLab.backend.load_data import bids_dataset_index as bids_index_module
from XBrainLab.backend.load_data.bids_dataset_index import BidsDatasetIndex
from XBrainLab.backend.load_data.bids_resources import BidsEventsJsonReader
from XBrainLab.backend.load_data.bids_subject_catalog import (
    inspect_bids_subject_catalog,
)
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
    build_interpretation_candidate,
    resolve_interpretation_resource_scope,
    selected_eeg_paths,
)
from XBrainLab.backend.load_data.path_identity import CanonicalPathIdentityScope
from XBrainLab.backend.load_data.recipe import (
    ImportRecipe,
    choices_from_import_recipe,
)
from XBrainLab.backend.load_data.resource_reader import AdmittedResourceReader
from XBrainLab.backend.load_data.review import (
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

from . import data_interpretation_resources as resources
from .commands import (
    CommandName,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from .data_interpretation_discovery_preparation import (
    DiscoveryCommand,
    _AdmissionKey,
    _PreviewResourceAdmission,
)
from .data_interpretation_state import DataInterpretationSessionState
from .errors import PreconditionError
from .owned_work import owned_work_checkpoint
from .resource_guard import ResourceRiskLevel
from .resource_receipt import PreflightReceiptAuthority

_BIDS_STRUCTURE_CHANGED = (
    "The BIDS dataset structure changed after preview; preview and "
    "review the source again before import."
)


def stale_bids_review(reason: str) -> PreconditionError:
    return PreconditionError(
        reason,
        diagnostics={
            "code": "bids_dataset_structure_changed_after_review",
            "state_preserved": True,
            "next_action": "preview_and_review_again",
        },
    )


def reviewed_bids_index_change_reason(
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


@dataclass(slots=True)
class ReviewPreparation:
    """Build a review without access to the dataset or pipeline transaction."""

    state: DataInterpretationSessionState
    receipts: Mapping[CommandName, PreflightReceiptAuthority]
    admissions: dict[_AdmissionKey, _PreviewResourceAdmission]

    def prepare(self, command: DiscoveryCommand) -> tuple[str, dict[str, Any]]:
        if isinstance(command, ScanSourceCommand):
            return (
                self._catalog(command)
                if command.catalog_only
                else self._prepare_scan_source(command)
            )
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
        preflight = resources.check_import_resource_preflight(paths)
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
            resources.remember_safe_admission(
                self.admissions,
                resources.preview_key(scan, preview_scope.paths),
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
            request=resources.PreviewRequest(command, command.choices),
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
        request = resources.PreviewRequest(command, command.choices, scan.scan_id)
        replace_scan = False
        selected_eeg_files = resources.resolved_paths(
            selected_eeg_paths(command.choices).values()
        )
        scanned_eeg_files = resources.resolved_paths(scan.eeg_files)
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
            admission = resources.admit_preview(
                self.admissions,
                self.receipts[request.command.name],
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

    def _build_review_candidate(
        self,
        scan: ScanResult,
        admission: _PreviewResourceAdmission,
        choices: dict[str, Any],
        *,
        candidate_id: str,
        recipe: ImportRecipe | None,
    ) -> InterpretationCandidate:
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
        if recipe is None and resources.stat_change_time_is_reliable():
            resources.remember_safe_admission(
                self.admissions,
                resources.apply_key(
                    candidate, resources.candidate_resource_paths(candidate)
                ),
                admission,
            )
        return candidate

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
        candidate = self._build_review_candidate(
            scan, admission, choices, candidate_id=candidate_id, recipe=recipe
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
        if bids_index_reason := reviewed_bids_index_change_reason(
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
        admission = resources.reusable_safe_admission(
            self.admissions,
            cache_key=resources.preview_key(scan, scope.paths),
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
        if not resources.stat_change_time_is_reliable():
            return {}
        try:
            candidate = self.state.resolve_candidate(None)
        except PreconditionError:
            return {}
        if candidate.scan_id != expected_scan_id:
            return {}
        return admission.admitted_identities(candidate)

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
        request: resources.PreviewRequest,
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
            raise stale_bids_review(_BIDS_STRUCTURE_CHANGED)
        provisional_scan_id = scan_id or "resource-preflight"
        selection_scan = scope.selection_scan_result(scan_id=provisional_scan_id)
        selection_resource_scope = resolve_interpretation_resource_scope(
            selection_scan,
            choices,
            bids_events_json_by_carrier=scope.bids_events_json_by_carrier,
        )
        admission = resources.admit_preview(
            self.admissions,
            self.receipts[request.command.name],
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
            resources.remember_safe_admission(
                self.admissions,
                resources.preview_key(scan, admission.resource_scope.paths),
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
    ) -> tuple[str, dict[str, Any]]:
        recipe, recipe_path, digest = resources.read_admitted_recipe(
            command.recipe_path
        )
        choices = choices_from_import_recipe(recipe)
        scan, admission = self._scan_after_resource_preflight(
            source_path=recipe.source_path,
            source_hint=recipe.source_kind or "recipe",
            label_sources=recipe.label_sources,
            request=resources.PreviewRequest(
                command,
                choices,
                candidate_id=recipe.recipe_id,
                recipe_path=recipe_path,
                recipe_scope={
                    "stage": "source_preview",
                    "recipe_content_sha256": digest,
                    "recipe": recipe.to_dict(),
                },
            ),
        )
        return self._finish_review(
            scan, admission, choices, recipe=recipe, recipe_path=recipe_path
        )

    def _catalog(self, command: ScanSourceCommand) -> tuple[str, dict[str, Any]]:
        source_hint = str(command.source_hint).strip().casefold()
        if source_hint not in {"auto", "bids"}:
            raise ValueError("Catalog-only discovery requires an auto or BIDS source.")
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
