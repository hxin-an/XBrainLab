"""Project reviewed labels into epoch defaults without depending on a live session."""

from __future__ import annotations

from typing import Any

from XBrainLab.backend.event_semantics import sorted_event_codes
from XBrainLab.backend.load_data.applied import AppliedInterpretation
from XBrainLab.backend.load_data.candidate import InterpretationCandidate
from XBrainLab.backend.load_data.event_values import (
    build_event_catalog,
    class_targets_from_event_catalog,
    derive_class_views,
    unresolved_values_for_plan,
)
from XBrainLab.backend.load_data.internal_events import resolve_run_event_mappings
from XBrainLab.backend.load_data.public_projection import project_bids_review
from XBrainLab.backend.supervised_readiness import (
    has_minimum_usable_classes,
    insufficient_usable_classes_message,
    usable_class_labels,
)

from .epoch_handoff_blockers import (
    EpochHandoffBlocker,
    EpochHandoffBlockerCode,
    serialize_epoch_handoff_blockers,
)


def copy_run_event_mappings(
    source: InterpretationCandidate | AppliedInterpretation | None,
) -> dict[str, dict[str, str]]:
    if source is None:
        return {}
    return {str(key): dict(value) for key, value in source.run_event_mappings.items()}


def build_epoch_handoff(
    candidate: InterpretationCandidate | None,
    applied: AppliedInterpretation | None,
) -> dict[str, Any]:
    """Project the committed labels, falling back to a draft only before apply."""
    source = applied if applied is not None else candidate
    if source is None:
        return {}
    label_imports = [dict(item) for item in getattr(applied, "label_imports", []) or []]
    carrier_plan = [
        dict(item) for item in getattr(source, "label_carrier_plan", []) or []
    ]
    has_value_contract = any(
        isinstance(item.get("value_decisions"), dict) for item in carrier_plan
    )
    event_catalog = build_event_catalog(carrier_plan) if has_value_contract else []
    class_targets = (
        class_targets_from_event_catalog(event_catalog) if has_value_contract else []
    )
    placement_modes = sorted(
        {
            str(item.get("placement_method") or "").strip()
            for item in carrier_plan
            if str(item.get("placement_method") or "").strip()
        }
    )
    internal_event_selection = dict(
        getattr(source, "internal_event_selection", {}) or {}
    )
    internal_event_codes = sorted_event_codes(
        {
            str(name)
            for name in internal_event_selection.get("label_event_codes", [])
            if str(name).strip()
        }
    )
    selected_event_names = sorted_event_codes(
        {
            str(name)
            for item in label_imports
            for name in item.get("selected_event_names", [])
            if str(name).strip()
        }
        | set(internal_event_codes)
    )
    if has_value_contract:
        global_class_map, run_class_maps = derive_class_views(carrier_plan)
    else:
        global_class_map = {
            str(key): str(value) for key, value in source.class_map.items()
        }
        run_class_maps = _run_class_maps(carrier_plan)
    run_class_signatures = {
        tuple(sorted(mapping.items())) for mapping in run_class_maps.values()
    }
    run_dependent_carrier_mapping = len(run_class_signatures) > 1
    run_event_mappings = copy_run_event_mappings(source)
    resolved_internal_maps = (
        resolve_run_event_mappings(
            source.loaded_files
            if isinstance(source, AppliedInterpretation)
            else source.selected_eeg_files,
            run_event_mappings,
            metadata=source.metadata,
        )
        if not carrier_plan and run_event_mappings
        else {}
    )
    internal_class_maps = [
        {**global_class_map, **mapping} for mapping in resolved_internal_maps.values()
    ]
    internal_signatures = {
        tuple(sorted(mapping.items())) for mapping in internal_class_maps
    }
    run_dependent_internal_mapping = len(internal_signatures) > 1
    if internal_class_maps and not run_dependent_internal_mapping:
        global_class_map = internal_class_maps[0]
    run_dependent_mapping = (
        run_dependent_carrier_mapping or run_dependent_internal_mapping
    )
    class_map = {} if run_dependent_mapping else global_class_map
    event_label_aliases = (
        {}
        if run_dependent_internal_mapping
        else {
            event_code: str(class_map.get(event_code) or event_code).strip()
            for event_code in internal_event_codes
            if str(class_map.get(event_code) or event_code).strip()
        }
    )
    has_label_imports = bool(label_imports)
    has_internal_selection = _has_internal_label_selection(
        internal_event_selection,
    )
    label_source = _epoch_label_source(source)
    default_epoch_events = selected_event_names
    if has_value_contract:
        default_epoch_events = sorted_event_codes(
            {
                str(target.get("event") or "")
                for target in class_targets
                if str(target.get("event") or "").strip()
            }
        )
    elif applied is not None and run_class_maps and has_label_imports:
        default_epoch_events = sorted_event_codes(
            {
                str(name)
                for mapping in run_class_maps.values()
                for name in mapping.values()
                if str(name).strip()
            }
        )
    elif applied is not None and class_map and has_label_imports:
        default_epoch_events = _class_names_from_map(class_map)
    elif applied is not None and has_internal_selection:
        default_epoch_events = internal_event_codes
    usable_classes = _usable_epoch_classes(
        class_targets if has_value_contract else None,
        internal_event_selection,
        internal_event_codes,
        internal_class_maps,
        global_class_map,
        default_epoch_events,
    )
    supervised_blocker_records = _epoch_supervised_blockers(
        applied=applied,
        carrier_plan=carrier_plan,
        label_imports=label_imports,
        internal_event_selection=internal_event_selection,
        class_targets=class_targets if has_value_contract else None,
        usable_classes=usable_classes,
    )
    supervised_blockers, supervised_blocker_codes = serialize_epoch_handoff_blockers(
        supervised_blocker_records
    )
    supervised_ready = bool(default_epoch_events) and not supervised_blockers
    epoch_targets = _epoch_targets_from_events(
        default_epoch_events,
        label_source=label_source,
        event_label_aliases=event_label_aliases,
    )
    handoff: dict[str, Any] = {
        "ready": bool(applied is not None and not supervised_blockers),
        "supervised_ready": supervised_ready,
        "supervised_blockers": supervised_blockers,
        "supervised_blocker_codes": supervised_blocker_codes,
        "label_source": label_source,
        "source": "applied_interpretation" if applied is not None else "candidate",
        "placement_modes": placement_modes,
        "class_map": class_map,
        "usable_class_labels": list(usable_classes),
        "usable_class_count": len(usable_classes),
        "default_epoch_events": default_epoch_events,
        "epoch_targets": epoch_targets,
        "selected_event_names": selected_event_names,
        "run_event_mappings": run_event_mappings,
        "run_dependent_mapping": run_dependent_mapping,
    }
    if has_value_contract:
        handoff["event_catalog"] = event_catalog
        handoff["class_targets"] = class_targets
    if run_class_maps:
        handoff["run_class_maps"] = run_class_maps
    if event_label_aliases:
        handoff["event_label_aliases"] = event_label_aliases
    bids = getattr(source, "bids", {}) or {}
    if isinstance(bids, dict) and bids:
        handoff["bids"] = project_bids_review(bids)
    if internal_event_selection:
        handoff["internal_event_selection"] = internal_event_selection
    if label_imports:
        handoff["label_imports"] = label_imports
    if carrier_plan:
        handoff["label_carrier_plan"] = [
            {
                key: item.get(key)
                for key in (
                    "path",
                    "selected_target_file",
                    "selected_label_field",
                    "selected_anchor",
                    "selected_duration_field",
                    "placement_method",
                    "time_model",
                    "value_decisions",
                    "run_class_map",
                )
                if item.get(key) not in (None, "")
            }
            for item in carrier_plan
        ]
    return handoff


def _usable_epoch_classes(
    class_targets: list[dict[str, Any]] | None,
    internal_event_selection: dict[str, Any],
    internal_event_codes: list[str],
    internal_class_maps: list[dict[str, str]],
    global_class_map: dict[str, str],
    default_epoch_events: list[str],
) -> tuple[str, ...]:
    """Count only classes with evidence, preserving recording-specific aliases."""
    if class_targets is not None:
        return usable_class_labels(
            (
                target.get("class_name") or target.get("event"),
                target.get("count"),
            )
            for target in class_targets
        )
    if _has_internal_label_selection(internal_event_selection):
        internal_aliases = {
            str(code): str(global_class_map.get(str(code)) or code).strip()
            for code in internal_event_codes
        }
        internal_event_counts = internal_event_selection.get("label_event_counts")
        usable_internal_codes = set(internal_event_codes)
        if isinstance(internal_event_counts, dict):
            usable_internal_codes = set(
                usable_class_labels(
                    (code, internal_event_counts.get(code))
                    for code in internal_event_codes
                )
            )
        return tuple(
            sorted(
                {
                    str(label).strip()
                    for mapping in (internal_class_maps or [internal_aliases])
                    for code, label in mapping.items()
                    if code in usable_internal_codes and str(label).strip()
                },
                key=str.casefold,
            )
        )
    return tuple(default_epoch_events)


def _epoch_label_source(source: Any) -> str:
    if str(getattr(source, "source_kind", "") or "") == "bids":
        for item in getattr(source, "label_carrier_plan", []) or []:
            if str(item.get("format") or "") == "BIDS events":
                return "bids_events"
    if (
        getattr(source, "internal_event_selection", {})
        or str(getattr(source, "label_carrier", "") or "") == "embedded_events"
    ):
        return "internal_events"
    if getattr(source, "label_carrier_plan", []) or getattr(
        source,
        "label_imports",
        [],
    ):
        return "loaded_label_files"
    return "none"


def _epoch_supervised_blockers(
    *,
    applied: AppliedInterpretation | None,
    carrier_plan: list[dict[str, Any]],
    label_imports: list[dict[str, Any]],
    internal_event_selection: dict[str, Any],
    class_targets: list[dict[str, Any]] | None,
    usable_classes: tuple[str, ...],
) -> list[EpochHandoffBlocker]:
    if applied is None:
        return [
            EpochHandoffBlocker(
                EpochHandoffBlockerCode.IMPORT_NOT_APPLIED,
                "Apply the reviewed import before creating supervised EEG epochs.",
            )
        ]
    if class_targets is not None:
        unresolved = sorted(
            {
                raw_value
                for plan in carrier_plan
                for raw_value in unresolved_values_for_plan(plan)
            }
        )
        if unresolved:
            return [
                EpochHandoffBlocker(
                    EpochHandoffBlockerCode.UNRESOLVED_EXTERNAL_VALUES,
                    "External event values remain unresolved: "
                    + ", ".join(unresolved)
                    + ".",
                )
            ]
        if not class_targets:
            return [
                EpochHandoffBlocker(
                    EpochHandoffBlockerCode.MISSING_REVIEWED_TARGET,
                    "No reviewed class target is available for supervised "
                    "EEG epoch defaults.",
                )
            ]
    if not label_imports and (
        class_targets is not None
        or not _has_internal_label_selection(internal_event_selection)
    ):
        if carrier_plan:
            return [
                EpochHandoffBlocker(
                    EpochHandoffBlockerCode.LABELS_NOT_APPLIED,
                    "Reviewed labels were not applied to the loaded EEG data.",
                )
            ]
        return [
            EpochHandoffBlocker(
                EpochHandoffBlockerCode.MISSING_CLASS_LABELS,
                "No class labels are available for supervised EEG epoch defaults.",
            )
        ]
    if not has_minimum_usable_classes(usable_classes):
        return [
            EpochHandoffBlocker(
                EpochHandoffBlockerCode.INSUFFICIENT_USABLE_CLASSES,
                insufficient_usable_classes_message(usable_classes),
            )
        ]
    return []


def _has_internal_label_selection(
    internal_event_selection: dict[str, Any],
) -> bool:
    return bool(internal_event_selection.get("label_event_codes"))


def _class_names_from_map(class_map: dict[str, str]) -> list[str]:
    result: list[str] = []
    for key in sorted_event_codes(set(class_map)):
        value = str(class_map.get(key) or "").strip()
        if value and value not in result:
            result.append(value)
    return result


def _run_class_maps(
    carrier_plan: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for item in carrier_plan:
        mapping = item.get("run_class_map")
        if not isinstance(mapping, dict) or not mapping:
            continue
        target = str(item.get("selected_target_file") or item.get("path") or "").strip()
        if not target:
            continue
        result[target] = {
            str(code): str(label)
            for code, label in mapping.items()
            if str(code).strip() and str(label).strip()
        }
    return result


def _epoch_targets_from_events(
    events: list[str],
    *,
    label_source: str,
    event_label_aliases: dict[str, str],
) -> list[dict[str, str]]:
    targets: list[dict[str, str]] = []
    for event_name in events:
        target = {"event": event_name, "source": label_source}
        alias = str(event_label_aliases.get(event_name) or "").strip()
        if alias and alias != event_name:
            target["label"] = alias
        targets.append(target)
    return targets
