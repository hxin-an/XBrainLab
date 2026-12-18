"""Candidate building boundary for Data Interpretation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from dataclasses import field as dc_field
from dataclasses import fields as dc_fields
from pathlib import Path
from typing import Any, Literal

from XBrainLab.backend.application.errors import PreconditionError

from . import internal_events as _internal_events
from .bids import review_strict_bids_event_runs
from .bids_channels import review_bids_channel_sidecars
from .bids_resources import (
    BidsEventsJsonReader,
    bids_eeg_json_resources_by_recording,
    bids_events_json_resource_paths,
)
from .brainvision_preflight import brainvision_parser_dependencies
from .choices import (
    choice_recipe_trace,
    choice_strings,
    remapped_per_file_choices,
    review_event_selection,
    selected_event_roles,
    string_mapping,
)
from .content_identity import (
    assert_review_content_unchanged,
    build_review_content_identity,
)
from .eeglab_set_preflight import eeglab_external_data_dependency
from .event_values import derive_class_views
from .label_carriers import (
    normalize_label_carrier_choices as _normalize_label_carrier_choices,
)
from .label_carriers import review_label_carriers
from .metadata import (
    NEEDS_CONFIRMATION,
    FileMetadataResolution,
    bids_scope_summary,
)
from .pairing import LabelPairingResult, resolve_label_file_pairing
from .path_identity import (
    ScanPathMatch,
    bind_file_choices,
    describe_unresolved_matches,
    exclude_paths,
    file_choice_keys,
    normalized_path_identity,
    remap_paths,
    resolve_required_paths,
    unresolved_scan_path_descriptions,
)
from .placement import annotate_label_carrier_placements, placement_messages
from .public_projection import project_interpretation_candidate
from .resource_reader import AdmittedResourceReader
from .scan import ScanResult

_LabelMode = Literal["skip", "embedded", "external"]


@dataclass(frozen=True)
class InterpretationCandidate:
    """Candidate data interpretation built from a scan result."""

    candidate_id: str
    scan_id: str
    source_path: str
    source_kind: str
    selected_eeg_files: list[str] = dc_field(default_factory=list)
    label_sources: list[str] = dc_field(default_factory=list)
    label_carriers: list[str] = dc_field(default_factory=list)
    bids: dict[str, Any] = dc_field(default_factory=dict)
    label_carrier_plan: list[dict[str, Any]] = dc_field(default_factory=list)
    event_roles: dict[str, str] = dc_field(default_factory=dict)
    class_map: dict[str, str] = dc_field(default_factory=dict)
    class_map_source: str = ""
    internal_event_preview: dict[str, Any] = dc_field(default_factory=dict)
    internal_event_selection: dict[str, Any] = dc_field(default_factory=dict)
    run_event_mappings: dict[str, dict[str, str]] = dc_field(default_factory=dict)
    time_model: str = "unknown"
    granularity: str = "unknown"
    metadata: list[FileMetadataResolution] = dc_field(default_factory=list)
    format_capabilities: list[dict[str, Any]] = dc_field(default_factory=list)
    warnings: list[str] = dc_field(default_factory=list)
    confirmation_items: list[str] = dc_field(default_factory=list)
    blocked_reasons: list[str] = dc_field(default_factory=list)
    choices: dict[str, Any] = dc_field(default_factory=dict)
    content_identity: dict[str, Any] = dc_field(default_factory=dict)
    recipe_trace: list[str] = dc_field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def verify_content(self) -> dict[str, Any]:
        """Verify the selected files together with the decisions interpreting them."""
        return assert_review_content_unchanged(
            expected=self.content_identity,
            label_carrier_plan=self.label_carrier_plan,
            selected_eeg_files=self.selected_eeg_files,
            class_map=self.class_map,
            event_roles=self.event_roles,
            run_event_mappings=self.run_event_mappings,
            candidate_id=self.candidate_id or None,
        )

    def to_public_dict(self) -> dict[str, Any]:
        """Return a bounded projection for UI, agent, and diagnostics clients."""
        return project_interpretation_candidate(
            {field.name: getattr(self, field.name) for field in dc_fields(self)}
        )


@dataclass(frozen=True)
class InterpretationResourceScope:
    """EEG and external label paths that one preview may materialize."""

    selected_eeg_files: list[str] = dc_field(default_factory=list)
    materializable_eeg_files: list[str] = dc_field(default_factory=list)
    selection: dict[str, str] = dc_field(default_factory=dict)
    eeg_matches: list[ScanPathMatch] = dc_field(default_factory=list)
    eeg_dependencies_by_file: dict[str, list[str]] = dc_field(default_factory=dict)
    label_carriers: list[str] = dc_field(default_factory=list)
    bids_events_json_files: list[str] = dc_field(default_factory=list)
    bids_channels_files: list[str] = dc_field(default_factory=list)
    bids_eeg_json_files: list[str] = dc_field(default_factory=list)
    bids_events_json_by_carrier: dict[str, tuple[str, ...]] = dc_field(
        default_factory=dict
    )
    bids: dict[str, Any] = dc_field(default_factory=dict)

    @property
    def eeg_dependency_files(self) -> list[str]:
        return [
            dependency
            for dependencies in self.eeg_dependencies_by_file.values()
            for dependency in dependencies
        ]

    @property
    def paths(self) -> list[str]:
        return list(
            dict.fromkeys(
                [
                    *self.materializable_eeg_files,
                    *self.eeg_dependency_files,
                    *self.label_carriers,
                    *self.bids_events_json_files,
                    *self.bids_channels_files,
                    *self.bids_eeg_json_files,
                ]
            )
        )


def selected_eeg_paths(choices: dict[str, Any]) -> dict[str, str]:
    """Keep original recording identities through preflight and recipe remapping."""
    raw = choices.get("eeg_files", choices.get("selected_eeg_files", []))
    if not isinstance(raw, (list, tuple)):
        raise PreconditionError("No EEG files were selected for interpretation.")
    paths = [str(value).strip() for value in raw if str(value).strip()]
    if raw and not paths:
        raise PreconditionError("No EEG files were selected for interpretation.")
    remap = string_mapping(choices.get("eeg_file_remap"))
    return remap_paths(paths, remap)


def _label_mode(choices: dict[str, Any]) -> _LabelMode:
    if choices.get("skip_labels"):
        return "skip"
    if str(choices.get("label_carrier") or "").strip() == "embedded_events":
        return "embedded"
    return "external"


def resolve_interpretation_resource_scope(
    scan: ScanResult,
    choices: dict[str, Any] | None = None,
    *,
    bids_events_json_by_carrier: dict[str, tuple[str, ...]] | None = None,
) -> InterpretationResourceScope:
    """Resolve preview paths without reading EEG or label payloads."""
    choices = dict(choices or {})
    selection = selected_eeg_paths(choices)
    matches = resolve_required_paths(
        list(selection) or scan.eeg_files, scan.eeg_files, remapped=selection
    )
    selected_files = list(
        dict.fromkeys(
            match.resolved if match.accepted else match.requested for match in matches
        )
    )
    materializable_files = list(
        dict.fromkeys(match.resolved for match in matches if match.accepted)
    )
    eeg_dependencies_by_file = _eeg_dependencies_by_file(materializable_files)
    active_label_carriers = (
        exclude_paths(
            scan.label_carriers, choice_strings(choices.get("excluded_label_carriers"))
        )
        if _label_mode(choices) == "external"
        else []
    )
    bids = _bids_for_selected_scope(scan.bids, selected_files)
    eeg_json_by_recording = bids_eeg_json_resources_by_recording(
        bids, materializable_files
    )
    if bids.get("is_bids"):
        bids["eeg_json_by_recording"] = eeg_json_by_recording
    active_label_carriers = _filter_bids_label_carriers_for_selected_scope(
        active_label_carriers,
        scan.bids,
        bids,
    )
    sidecars_by_carrier = _bids_events_json_catalog_for_scope(
        active_label_carriers,
        bids_events_json_by_carrier,
    )
    return InterpretationResourceScope(
        selected_eeg_files=selected_files,
        materializable_eeg_files=materializable_files,
        selection=selection,
        eeg_matches=matches,
        eeg_dependencies_by_file=eeg_dependencies_by_file,
        label_carriers=active_label_carriers,
        bids_events_json_files=_sidecar_paths(sidecars_by_carrier),
        bids_channels_files=_selected_bids_channels_files(bids),
        bids_eeg_json_files=_sidecar_paths(eeg_json_by_recording),
        bids_events_json_by_carrier=sidecars_by_carrier,
        bids=bids,
    )


def _sidecar_paths(catalog: dict[str, tuple[str, ...]]) -> list[str]:
    """Include inherited sidecars once in first-use order across recordings."""
    return list(dict.fromkeys(path for paths in catalog.values() for path in paths))


def _bids_events_json_catalog_for_scope(
    label_carriers: list[str],
    catalog: dict[str, tuple[str, ...]] | None,
) -> dict[str, tuple[str, ...]]:
    available_by_identity = {
        normalized_path_identity(carrier): tuple(paths)
        for carrier, paths in (catalog or {}).items()
    }
    result: dict[str, tuple[str, ...]] = {}
    missing: list[str] = []
    for carrier in label_carriers:
        paths = available_by_identity.get(normalized_path_identity(carrier))
        if paths is None:
            missing.append(carrier)
        else:
            result[carrier] = paths
    for carrier in missing:
        result[carrier] = tuple(bids_events_json_resource_paths([carrier]))
    return result


def build_interpretation_candidate(
    *,
    candidate_id: str,
    scan: ScanResult,
    choices: dict[str, Any] | None = None,
    known_label_carriers: list[str] | None = None,
    bids_events_json_reader: BidsEventsJsonReader | None = None,
    resource_reader: AdmittedResourceReader | None = None,
    resource_scope: InterpretationResourceScope | None = None,
    admitted_content_identities: dict[str, dict[str, Any]] | None = None,
) -> InterpretationCandidate:
    """Build a candidate interpretation from a scan result and user choices."""
    choices = dict(choices or {})
    scope = resource_scope or resolve_interpretation_resource_scope(scan, choices)
    reader = resource_reader
    if reader is not None:
        reader = reader.with_dependent_files(scope.eeg_dependencies_by_file)
    # Keep the same recording and carrier lists through I/O and identity binding.
    scope = replace(
        scope,
        selected_eeg_files=list(scope.selected_eeg_files),
        materializable_eeg_files=list(scope.materializable_eeg_files),
        label_carriers=list(scope.label_carriers),
        bids=dict(scope.bids),
    )
    review = _CandidateReview(
        scan=scan,
        scope=scope,
        missing_files=describe_unresolved_matches(scope.eeg_matches),
        choices=choices,
        mode=_label_mode(choices),
        reader=reader,
        sidecars=bids_events_json_reader
        or BidsEventsJsonReader.from_paths(scope.bids_events_json_files),
        warnings=list(scan.warnings),
        blockers=list(scan.blocked_reasons),
    )
    if known_label_carriers is None:
        known_label_carriers = scan.label_carriers
    bound = review.bind_choices(known_label_carriers)
    # Ordinary pairings supply recording bounds for timing checks. BIDS targets
    # are assigned later by strict run review, after placement is known.
    pair_now = review.mode == "external" and not review.formal_bids
    plans, pairing, timing_errors = review_label_carriers(
        scope.label_carriers,
        bound.carriers,
        known_carriers=known_label_carriers,
        carrier_sources=scan.label_carrier_sources,
        sidecar_reader=review.sidecars,
        resource_reader=review.reader,
        recommend_bids_label_field=review.formal_bids,
        selected_recordings=scope.selected_eeg_files if pair_now else None,
    )
    events = review.events(plans)
    plans = review.placements(plans, events.preview, pairing, timing_errors)
    return review.candidate(
        candidate_id, bound, plans, events, admitted_content_identities
    )


@dataclass(frozen=True)
class _BoundChoices:
    metadata: list[FileMetadataResolution]
    run_event_mappings: dict[str, dict[str, str]]
    carriers: dict[str, dict[str, Any]]
    had_carrier_choices: bool


@dataclass(frozen=True)
class _ReviewedEvents:
    preview: dict[str, Any]
    selection: dict[str, Any]
    roles: dict[str, str]
    class_map: dict[str, str]
    class_map_source: str


@dataclass(frozen=True)
class _CandidateReview:
    """Inputs and diagnostics shared only within one candidate build."""

    scan: ScanResult
    scope: InterpretationResourceScope
    choices: dict[str, Any]
    missing_files: list[str]
    mode: _LabelMode
    reader: AdmittedResourceReader | None
    sidecars: BidsEventsJsonReader
    warnings: list[str]
    blockers: list[str]
    prompts: list[str] = dc_field(default_factory=list)

    @property
    def formal_bids(self) -> bool:
        return self.scan.source_kind == "bids" and bool(self.scope.bids.get("is_bids"))

    def bind_choices(self, known_carriers: list[str]) -> _BoundChoices:
        """A deselected or missing recording cannot move its metadata or labels."""
        scope = self.scope
        known = list(scope.selection) or self.scan.eeg_files
        remap = {src: dst for src, dst in scope.selection.items() if src != dst}
        # Keep failed remaps from before deduplication, using the admitted matches.
        unavailable = {
            path
            for path, match in zip(known, scope.eeg_matches, strict=True)
            if not match.accepted
        }
        required = choice_strings(self.choices.get("required_label_carriers"))
        carrier_remap = string_mapping(self.choices.get("label_carrier_remap"))
        mappings = {}
        if self.mode != "skip":
            mappings = remapped_per_file_choices(
                self.choices.get("run_event_mappings"),
                {**remap, **carrier_remap},
                unavailable=unavailable,
                known_paths=[*known, *(required or self.scan.label_carriers)],
            )
        overrides = remapped_per_file_choices(
            self.choices.get("metadata_overrides"),
            remap,
            unavailable=unavailable,
            known_paths=known,
        )
        metadata = _selected_metadata(
            self.scan.metadata,
            scope.selected_eeg_files if scope.selection else None,
            overrides,
        )
        self.blockers.extend(
            _selection_issues(
                self.scan,
                scope,
                self.missing_files,
                external_labels=self.mode == "external",
            )
        )
        carriers, missing, had_choices = _reviewable_carrier_choices(
            self.choices.get("label_carrier_choices"),
            remap=carrier_remap,
            required=required,
            active=scope.label_carriers,
            known=known_carriers,
            use_external=self.mode == "external",
        )
        if missing:
            self.blockers.append(
                "Saved label/event carrier(s) were not found in the current scan: "
                + ", ".join(missing)
                + "."
            )
        return _BoundChoices(metadata, mappings, carriers, had_choices)

    def events(self, plans: list[dict[str, Any]]) -> _ReviewedEvents:
        carrier_warnings, carrier_blockers = _label_carrier_plan_messages(plans)
        self.warnings.extend(carrier_warnings)
        is_bids = bool(self.scan.bids.get("is_bids"))
        preview, roles, needs_review = _event_evidence(
            self.scope.materializable_eeg_files,
            self.choices,
            self.reader,
            has_carriers=bool(self.scope.label_carriers),
            is_bids=is_bids,
            label_mode=self.mode,
        )
        scan_warnings = preview.get("scan_warnings")
        if isinstance(scan_warnings, list):
            self.warnings.extend(map(str, scan_warnings))
        selection, complete = review_event_selection(
            preview, self.choices, roles, embedded=self.mode == "embedded"
        )
        if needs_review and not self.scope.label_carriers and not complete:
            self.prompts.append(
                "Confirm which events are trial anchors, class cues, responses, "
                "artifacts, or boundaries."
            )

        class_map: dict[str, str] = {}
        source = ""
        if self.mode == "external":
            self.blockers.extend(carrier_blockers)
            class_map, run_class_maps = derive_class_views(plans)
            source = "value_decisions" if run_class_maps else ""
        elif self.mode == "embedded":
            class_map, source = _review_embedded_classes(
                self.choices,
                selection,
                roles,
                self.blockers,
                is_bids=is_bids,
                complete=complete,
            )
        return _ReviewedEvents(preview, selection, roles, class_map, source)

    def placements(
        self,
        plans: list[dict[str, Any]],
        preview: dict[str, Any],
        pairing: LabelPairingResult | None,
        timing_errors: dict[str, str],
    ) -> list[dict[str, Any]]:
        files = self.scope.selected_eeg_files
        bids = self.scope.bids
        plans = annotate_label_carrier_placements(plans, preview, files)
        for plan in plans:
            if error := timing_errors.get(plan["path"]):
                plan["placement_review"].update(status="blocked", summary=error)
        if self.formal_bids and self.mode == "external":
            runs = review_strict_bids_event_runs(
                bids=bids,
                selected_eeg_files=files,
                label_carrier_plan=plans,
                resource_reader=self.reader,
            )
            plans = runs.label_carrier_plan
            if plans and files:
                pairing = resolve_label_file_pairing(plans, files)
            if runs.evidence:
                bids["event_validation"] = runs.evidence
            self.blockers.extend(runs.blocked_reasons)
            self.warnings.extend(runs.warnings)
        if self.formal_bids:
            channels = review_bids_channel_sidecars(
                bids=bids, selected_eeg_files=files, resource_reader=self.reader
            )
            bids["channel_review"] = channels.to_dict()
            self.blockers.extend(channels.blocked_reasons)
            self.warnings.extend(channels.warnings)
        blockers, prompts = placement_messages(plans)
        self.blockers.extend(blockers)
        self.prompts.extend(prompts)
        if not self.missing_files and pairing and not pairing.complete:
            self.blockers.append(pairing.blocking_reason())
        return plans

    def content_identity(
        self,
        plans: list[dict[str, Any]],
        events: _ReviewedEvents,
        bound: _BoundChoices,
        admitted: dict[str, dict[str, Any]] | None,
    ) -> dict[str, Any]:
        scope = self.scope
        return build_review_content_identity(
            label_carrier_plan=plans,
            selected_eeg_files=[
                path for path in scope.materializable_eeg_files if Path(path).is_file()
            ],
            eeg_parser_dependencies=scope.eeg_dependencies_by_file,
            bids_events_json_files=scope.bids_events_json_files,
            bids_channels_files=scope.bids_channels_files,
            bids_eeg_json_files=scope.bids_eeg_json_files,
            admitted_file_identities={
                **(admitted or {}),
                **self.sidecars.content_identities(scope.bids_events_json_files),
            },
            class_map=events.class_map,
            event_roles=events.roles,
            run_event_mappings=bound.run_event_mappings,
            resource_reader=self.reader,
        )

    def candidate(
        self,
        candidate_id: str,
        bound: _BoundChoices,
        plans: list[dict[str, Any]],
        events: _ReviewedEvents,
        admitted: dict[str, dict[str, Any]] | None,
    ) -> InterpretationCandidate:
        identity = self.content_identity(plans, events, bound, admitted)
        # Only subject is required by the generic import contract.
        self.prompts.extend(
            f"Confirm {item.subject.field} metadata for {Path(item.file).name}."
            for item in bound.metadata
            if item.subject.decision == NEEDS_CONFIRMATION
        )
        trace = [
            f"scan:{self.scan.scan_id}",
            f"candidate:{candidate_id}",
            *choice_recipe_trace(
                self.choices, bound.had_carrier_choices, skip=self.mode == "skip"
            ),
        ]
        if identity.get("files"):
            trace.append(f"content:{identity['scope_sha256']}")
        return InterpretationCandidate(
            candidate_id=candidate_id,
            scan_id=self.scan.scan_id,
            source_path=self.scan.source_path,
            source_kind=self.scan.source_kind,
            selected_eeg_files=self.scope.selected_eeg_files,
            label_sources=list(self.scan.label_sources),
            label_carriers=self.scope.label_carriers,
            bids=self.scope.bids,
            label_carrier_plan=plans,
            event_roles=events.roles,
            class_map=events.class_map,
            class_map_source=events.class_map_source,
            internal_event_preview=events.preview,
            internal_event_selection=events.selection,
            run_event_mappings=bound.run_event_mappings,
            time_model="sample_index_or_annotation_time"
            if events.roles
            else "file_native_time",
            granularity="trial_or_event" if events.roles else "recording",
            metadata=bound.metadata,
            format_capabilities=[dict(item) for item in self.scan.format_capabilities],
            warnings=self.warnings,
            confirmation_items=sorted(set(self.prompts)),
            blocked_reasons=sorted(set(self.blockers)),
            choices=self.choices,
            content_identity=identity,
            recipe_trace=trace,
        )


def _selected_metadata(
    metadata: list[FileMetadataResolution],
    selected_files: list[str] | None,
    overrides_payload: dict[str, dict[str, str]],
) -> list[FileMetadataResolution]:
    """Bind overrides only after restricting metadata to selected recordings."""
    if selected_files is not None:
        selected = {normalized_path_identity(path) for path in selected_files}
        short_keys = set(file_choice_keys(selected_files).values())
        metadata = [
            item
            for item in metadata
            if normalized_path_identity(item.file) in selected
            or item.file in short_keys
        ]
    overrides = bind_file_choices(overrides_payload, (item.file for item in metadata))
    return [
        item.with_overrides(overrides[item.file]) if item.file in overrides else item
        for item in metadata
    ]


def _bids_for_selected_scope(
    bids: dict[str, Any],
    selected_files: list[str],
) -> dict[str, Any]:
    """Return BIDS summary scoped to the candidate's selected EEG files."""
    result = dict(bids)
    layout = result.get("layout")
    if isinstance(layout, list):
        rows = [dict(item) for item in layout if isinstance(item, dict)]
        result["selected_scope"] = bids_scope_summary(selected_files, rows)
    return result


def _selected_bids_channels_files(bids: dict[str, Any]) -> list[str]:
    selected_scope = bids.get("selected_scope")
    if not isinstance(selected_scope, dict):
        return []
    return [
        str(path)
        for path in selected_scope.get("channels_files", [])
        if str(path).strip() and Path(str(path)).is_file()
    ]


def _eeg_dependencies_by_file(eeg_files: list[str]) -> dict[str, list[str]]:
    dependencies_by_file: dict[str, list[str]] = {}
    for eeg_file in eeg_files:
        eeg_path = Path(eeg_file)
        if not eeg_path.is_file():
            continue
        suffix = eeg_path.suffix.casefold()
        if suffix == ".set":
            dependency = eeglab_external_data_dependency(eeg_file)
            dependencies = [dependency] if dependency else []
        elif suffix == ".vhdr":
            dependencies = brainvision_parser_dependencies(eeg_file)
        else:
            dependencies = []
        if dependencies:
            dependencies_by_file[str(Path(eeg_file).resolve(strict=False))] = list(
                dict.fromkeys(dependencies)
            )
    return dependencies_by_file


def _filter_bids_label_carriers_for_selected_scope(
    label_carriers: list[str],
    scan_bids: dict[str, Any],
    candidate_bids: dict[str, Any],
) -> list[str]:
    if not scan_bids.get("is_bids"):
        return list(label_carriers)
    all_bids_events = {str(item) for item in scan_bids.get("events_files", []) or []}
    selected_scope = candidate_bids.get("selected_scope")
    if not all_bids_events or not isinstance(selected_scope, dict):
        return list(label_carriers)
    selected_bids_events = {
        str(item) for item in selected_scope.get("events_files", []) or []
    }
    return [
        carrier
        for carrier in label_carriers
        if carrier not in all_bids_events or carrier in selected_bids_events
    ]


def _selection_issues(
    scan: ScanResult,
    scope: InterpretationResourceScope,
    missing_files: list[str],
    *,
    external_labels: bool,
) -> list[str]:
    """Only selected recordings may block review of EEG, channels and events."""
    selected_files = scope.selected_eeg_files
    bids = scope.bids
    issues: list[str] = []
    if not selected_files:
        issues.append("No EEG files were selected for interpretation.")
    if missing_files:
        issues.append(
            "Selected EEG file(s) were not found in the current scan: "
            + ", ".join(missing_files)
            + "."
        )
    if bids.get("is_bids"):
        selected_keys = {normalized_path_identity(path) for path in selected_files}
        for row in bids.get("layout", []):
            if normalized_path_identity(str(row.get("file") or "")) in selected_keys:
                issues.extend(row.get("channels_issues", []))
                if external_labels:
                    issues.extend(row.get("events_issues", []))
    if (
        scan.source_kind == "bids"
        and scan.bids.get("is_bids")
        and selected_files
        and external_labels
        and not _bids_selected_scope_has_events(bids)
    ):
        issues.append(
            "BIDS events.tsv was not found for the selected EEG file(s). "
            "Choose a BIDS run with events.tsv, or return to Import Data for non-BIDS "
            "labels."
        )
    return issues


def _bids_selected_scope_has_events(bids: dict[str, Any]) -> bool:
    selected_scope = bids.get("selected_scope")
    if not isinstance(selected_scope, dict):
        return bool(bids.get("events_files"))
    return bool(selected_scope.get("events_files"))


def _label_carrier_plan_messages(
    label_carrier_plan: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    warnings: dict[str, None] = {}
    blockers: list[str] = []
    for carrier in label_carrier_plan:
        for item in carrier.get("warnings", []) or []:
            text = str(item).strip()
            if text:
                warnings[text] = None
        unresolved = [
            str(value)
            for value in carrier.get("unresolved_values", [])
            if str(value).strip()
        ]
        if unresolved:
            blockers.append(
                "Observed event values require complete role/keep/class decisions "
                f"for {Path(str(carrier.get('path') or '')).name}: "
                + ", ".join(unresolved)
                + "."
            )
    return list(warnings), blockers


def _requires_event_review(files: list[str]) -> bool:
    return any(
        Path(path).suffix.lower() in {".gdf", ".edf", ".bdf", ".set", ".vhdr"}
        for path in files
    )


def external_event_roles(files: list[str], *, is_bids: bool) -> dict[str, str]:
    """Keep the initial and post-application evidence roles consistent."""
    roles = {"label_carrier": "external label or event source"}
    if is_bids:
        roles.update(
            onset="time anchor",
            duration="event duration",
            trial_type="class label candidate",
        )
    elif _requires_event_review(files):
        roles["internal_events"] = "event role candidates"
    return roles


def _event_evidence(
    files: list[str],
    choices: dict[str, Any],
    resource_reader: AdmittedResourceReader | None,
    *,
    has_carriers: bool,
    is_bids: bool,
    label_mode: _LabelMode,
) -> tuple[dict[str, Any], dict[str, str], bool]:
    """Scan embedded events only when the chosen source needs recording evidence."""
    roles = {"label_carrier": "external label or event source"} if has_carriers else {}
    if label_mode == "skip":
        return {}, roles, False
    preview: dict[str, Any] = {}
    needs_review = False
    if is_bids and has_carriers and label_mode == "external":
        roles = external_event_roles(files, is_bids=True)
    else:
        preview = _internal_events.build_internal_event_preview(
            files, resource_reader=resource_reader
        )
        # Some formats require review even if the file supplied no readable events.
        needs_review = bool(
            preview.get("candidate_label_events") or preview.get("not_used_events")
        ) or _requires_event_review(files)
        if needs_review:
            roles["internal_events"] = "event role candidates"
    roles.update(string_mapping(choices.get("event_roles")))
    return preview, roles, needs_review


def _review_embedded_classes(
    choices: dict[str, Any],
    selection: dict[str, Any],
    roles: dict[str, str],
    blockers: list[str],
    *,
    is_bids: bool,
    complete: bool,
) -> tuple[dict[str, str], str]:
    labels = string_mapping(choices.get("class_map"))
    reviewed = string_mapping(selection.get("class_map"))
    source = "user_choices" if labels else "internal_events"
    labels = labels or reviewed
    if is_bids:
        codes = selection.get("label_event_codes")
        if complete and codes and set(labels) == set(codes) and labels == reviewed:
            roles.update(selected_event_roles(selection))
        else:
            blockers.append(
                "Review all observed internal events and provide a class name "
                "for every selected label event before importing BIDS with "
                "embedded labels. Alternatively, choose Continue without labels."
            )
    return labels, source if labels else ""


def _reviewable_carrier_choices(
    payload: Any,
    *,
    remap: dict[str, str],
    required: list[str],
    active: list[str],
    known: list[str],
    use_external: bool,
) -> tuple[dict[str, dict[str, Any]], list[str], bool]:
    """Retain trace of explicit choices even when a saved carrier is missing."""
    if not use_external:
        return {}, [], False
    choices = _normalize_label_carrier_choices(payload)
    had_choices = bool(choices or required)
    chosen = (
        [str(key) for key in payload if str(key).strip()]
        if isinstance(payload, dict)
        else []
    )
    original_paths = list(dict.fromkeys([*required, *chosen]))
    mapped = remap_paths(original_paths, remap) if remap else {}

    # Optional choices can outlive their selection. Check collisions against
    # every saved identity, but require active membership only for required paths.
    matches = resolve_required_paths(required, known, active=active, remapped=mapped)
    missing = describe_unresolved_matches(matches)
    if mapped:
        bindings = resolve_required_paths(original_paths, known, remapped=mapped)
        missing.extend(describe_unresolved_matches(bindings))
        choices = {
            mapped[path]: choices[path]
            for path, match in zip(original_paths, bindings, strict=True)
            if path in choices and match.accepted
        }
    else:
        missing.extend(unresolved_scan_path_descriptions(chosen, known))
    for match in matches:
        if match.status == "missing":
            choices.pop(match.requested, None)
    return choices, list(dict.fromkeys(missing)), had_choices
