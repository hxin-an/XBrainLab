"""Project reviewed labels into epoch defaults without depending on a live session."""

from __future__ import annotations

import contextlib
import math
from collections import Counter
from collections.abc import Iterable
from itertools import chain
from typing import Any, NotRequired, TypedDict, cast

from XBrainLab.backend.event_semantics import (
    internal_event_aliases,
    nonblank_class_map,
    sorted_event_codes,
)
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
    plans = [dict(item) for item in source.label_carrier_plan or []]
    imports = (
        [dict(item) for item in applied.label_imports or []]
        if applied is not None
        else []
    )
    selection = dict(source.internal_event_selection or {})
    events = _epoch_events(source, plans, imports, selection)
    defaults = events["default_epoch_events"]
    usable = events["usable_class_labels"]
    blockers = _epoch_supervised_blockers(
        applied=applied,
        carrier_plan=plans,
        label_imports=imports,
        internal_event_selection=selection,
        class_targets=events.get("class_targets"),
        usable_classes=usable,
    )
    messages, blocker_codes = serialize_epoch_handoff_blockers(blockers)
    label_source = _epoch_label_source(source)
    handoff: dict[str, Any] = {
        "ready": applied is not None and not messages,
        "supervised_ready": bool(defaults) and not messages,
        "supervised_blockers": messages,
        "supervised_blocker_codes": blocker_codes,
        "label_source": label_source,
        "source": "applied_interpretation" if applied is not None else "candidate",
        "placement_modes": sorted(
            {
                method
                for plan in plans
                if (method := str(plan.get("placement_method") or "").strip())
            }
        ),
        "usable_class_count": len(usable),
        "epoch_targets": _epoch_targets_from_events(
            defaults,
            label_source=label_source,
            event_label_aliases=events.get("event_label_aliases", {}),
        ),
        **events,
    }
    if isinstance(source.bids, dict) and source.bids:
        handoff["bids"] = project_bids_review(source.bids)
    if selection:
        handoff["internal_event_selection"] = selection
    if imports:
        handoff["label_imports"] = imports
    if plans:
        handoff["label_carrier_plan"] = _epoch_carriers(plans)
    return handoff


class _EpochEvents(TypedDict):
    class_map: dict[str, str]
    usable_class_labels: list[str]
    default_epoch_events: list[str]
    selected_event_names: list[str]
    run_event_mappings: dict[str, dict[str, str]]
    run_dependent_mapping: bool
    event_catalog: NotRequired[list[dict[str, Any]]]
    class_targets: NotRequired[list[dict[str, Any]]]
    run_class_maps: NotRequired[dict[str, dict[str, str]]]
    event_label_aliases: NotRequired[dict[str, str]]


def _epoch_events(
    source: InterpretationCandidate | AppliedInterpretation,
    plans: list[dict[str, Any]],
    imports: list[dict[str, Any]],
    selection: dict[str, Any],
) -> _EpochEvents:
    # Empty reviewed targets still disallow fallback to unreviewed labels.
    catalog = targets = None
    if any(isinstance(item.get("value_decisions"), dict) for item in plans):
        catalog = build_event_catalog(plans)
        targets = class_targets_from_event_catalog(catalog)
        global_map, carrier_maps = derive_class_views(plans)
    else:
        global_map = {str(key): str(value) for key, value in source.class_map.items()}
        carrier_maps = _run_class_maps(plans)
    mappings = copy_run_event_mappings(source)
    internal_maps = _internal_class_maps(source, mappings, global_map)
    # Only recordings without carriers resolve internal per-run aliases.
    dependent = _class_maps_differ(internal_maps or carrier_maps.values())
    if internal_maps and not dependent:
        global_map = internal_maps[0]
    class_map = {} if dependent else global_map
    codes = sorted_event_codes(selection.get("label_event_codes", []))
    names = (name for item in imports for name in item.get("selected_event_names", []))
    selected = sorted_event_codes(chain(codes, names))
    use_internal = isinstance(
        source, AppliedInterpretation
    ) and _has_internal_label_selection(selection)
    defaults = _default_epoch_events(
        targets, imports, carrier_maps, class_map, codes if use_internal else selected
    )
    usable = _usable_epoch_classes(
        targets, selection, codes, internal_maps, global_map, defaults
    )
    events: _EpochEvents = {
        "class_map": class_map,
        "usable_class_labels": list(usable),
        "default_epoch_events": defaults,
        "selected_event_names": selected,
        "run_event_mappings": mappings,
        "run_dependent_mapping": dependent,
    }
    if catalog is not None and targets is not None:
        events["event_catalog"] = catalog
        events["class_targets"] = targets
    if carrier_maps:
        events["run_class_maps"] = carrier_maps
    aliases = (
        {} if internal_maps and dependent else internal_event_aliases(codes, class_map)
    )
    if aliases:
        events["event_label_aliases"] = aliases
    return events


def _internal_class_maps(
    source: InterpretationCandidate | AppliedInterpretation,
    mappings: dict[str, dict[str, str]],
    global_map: dict[str, str],
) -> list[dict[str, str]]:
    if source.label_carrier_plan or not mappings:
        return []
    files = (
        source.loaded_files
        if isinstance(source, AppliedInterpretation)
        else source.selected_eeg_files
    )
    resolved = resolve_run_event_mappings(files, mappings, metadata=source.metadata)
    return [{**global_map, **mapping} for mapping in resolved.values()]


def _default_epoch_events(
    targets: list[dict[str, Any]] | None,
    imports: list[dict[str, Any]],
    carrier_maps: dict[str, dict[str, str]],
    class_map: dict[str, str],
    fallback: list[str],
) -> list[str]:
    if targets is not None:
        return sorted_event_codes(target["event"] for target in targets)
    if imports and carrier_maps:
        return sorted_event_codes(
            name for mapping in carrier_maps.values() for name in mapping.values()
        )
    if imports and class_map:
        return _class_names_from_map(class_map)
    return fallback


def _epoch_carriers(plans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    fields = (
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
    return [
        {key: plan[key] for key in fields if plan.get(key) not in (None, "")}
        for plan in plans
    ]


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
        maps = internal_class_maps or [
            internal_event_aliases(internal_event_codes, global_class_map)
        ]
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
                    for mapping in maps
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
    usable_classes: list[str],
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


def _class_maps_differ(mappings: Iterable[dict[str, str]]) -> bool:
    remaining = iter(mappings)
    first = next(remaining, None)
    return any(mapping != first for mapping in remaining)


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
        result[target] = nonblank_class_map(mapping)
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


def label_epoch_hint(
    plan: dict[str, Any],
    *,
    candidate: InterpretationCandidate,
    class_map: dict[str, str],
    labels: Any,
    mode: str,
) -> dict[str, Any]:
    bids_duration_evidence = bids_duration_epoch_evidence(plan)
    hint: dict[str, Any] = {
        "source": _epoch_hint_source(plan, candidate=candidate),
        "placement_method": str(plan.get("placement_method") or "").strip(),
        "label_field": str(plan.get("selected_label_field") or "").strip(),
        "time_field": str(plan.get("selected_anchor") or "").strip(),
        "duration_field": str(plan.get("selected_duration_field") or "").strip(),
        "time_model": str(plan.get("time_model") or "").strip(),
        "granularity": str(plan.get("granularity") or "").strip(),
        "class_map": class_map,
        "event_roles": dict(candidate.event_roles),
        "recommended_events": [str(value) for value in class_map.values()],
        "duration_stats": (
            bids_duration_evidence["duration_stats"]
            if bids_duration_evidence is not None
            else _duration_stats_from_loaded_labels(labels)
            or dict(plan.get("selected_duration_stats") or {})
        ),
        "label_import_mode": mode,
    }
    bids_review = plan.get("bids_event_review")
    if not isinstance(bids_review, dict):
        return hint
    placement = bids_review.get("placement")
    if not isinstance(placement, dict):
        return hint
    if bids_duration_evidence is not None:
        hint.update(bids_duration_evidence)
    hint["excluded_event_count"] = int(placement.get("excluded_event_count", 0))
    return hint


def _epoch_hint_source(
    plan: dict[str, Any],
    *,
    candidate: InterpretationCandidate,
) -> str:
    if (
        candidate.source_kind == "bids"
        and str(plan.get("format") or "") == "BIDS events"
    ):
        return "BIDS events.tsv"
    return "Loaded label file"


def _duration_stats_from_loaded_labels(labels: Any) -> dict[str, Any]:
    if not isinstance(labels, list):
        return {}
    values: list[float] = []
    for item in labels:
        if not isinstance(item, dict) or "duration" not in item:
            continue
        try:
            value = float(item["duration"])
        except (TypeError, ValueError):
            continue
        values.append(value)
    return _duration_stats_from_values(values)


def bids_duration_epoch_evidence(
    plan: dict[str, Any],
) -> dict[str, Any] | None:
    """Build internally consistent duration evidence for selected class rows."""
    review = plan.get("bids_event_review")
    if not isinstance(review, dict):
        return None
    row_evidence = review.get("row_evidence")
    if not isinstance(row_evidence, list):
        row_evidence = []
    values: list[float] = []
    selected_count = 0
    unknown_rows: list[int] = []
    for row in row_evidence:
        if not isinstance(row, dict) or row.get("placement_status") != "usable":
            continue
        value_decision = row.get("value_decision")
        if (
            not isinstance(value_decision, dict)
            or value_decision.get("use_as_class") is not True
        ):
            continue
        selected_count += 1
        if row.get("duration_provenance") == "known":
            raw = row.get("placement_duration_seconds", row.get("raw_duration"))
            with contextlib.suppress(TypeError, ValueError):
                value = float(cast(Any, raw))
                if math.isfinite(value):
                    values.append(value)
                    continue
        if row.get("row") is not None:
            unknown_rows.append(int(row["row"]))
    return {
        "duration_stats": (_duration_stats_from_values(values)),
        "placement_event_count": selected_count,
        "unknown_duration_count": selected_count - len(values),
        "unknown_duration_rows": unknown_rows,
    }


def _duration_stats_from_values(values: list[float]) -> dict[str, Any]:
    if not values:
        return {}
    counts = Counter(f"{value:g}" for value in values)
    return {
        "row_count": len(values),
        "value_counts": dict(sorted(counts.items())),
        "numeric_count": len(values),
        "min": min(values),
        "max": max(values),
    }
