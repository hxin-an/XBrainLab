"""Label-carrier planning for Data Interpretation sources."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from XBrainLab.backend.application.errors import PreconditionError

from .bids_label_fields import bids_event_level_labels, recommend_label_field
from .bids_resources import (
    BidsEventsJsonReader,
    bids_events_json_candidates,
    is_bids_events_name,
)
from .choices import (
    CARRIER_CHOICE_FIELDS,
    VALUE_DECISION_FIELDS,
    carrier_targets,
    target_event_codes,
)
from .event_values import (
    RESOLVED,
    EventValueReview,
    EventValueRules,
    class_map_from_value_decisions,
)
from .formats import label_carrier_format
from .label_observations import (
    CarrierFields,
    CarrierObservations,
    CarrierSelection,
    TimingIssues,
    open_carrier,
)
from .pairing import LabelPairingResult, resolve_label_file_pairing
from .path_identity import path_basename, resolve_scan_paths, resolved_path_identity
from .resource_reader import AdmittedRecordingBounds, AdmittedResourceReader

NEEDS_CONFIRMATION = "needs_confirmation"


def review_label_carriers(
    label_carriers: list[str],
    choices_payload: dict[str, dict[str, Any]],
    *,
    known_carriers: list[str] | None = None,
    carrier_sources: dict[str, str] | None = None,
    sidecar_reader: BidsEventsJsonReader | None = None,
    resource_reader: AdmittedResourceReader | None = None,
    recommend_bids_label_field: bool = False,
    selected_recordings: list[str] | None = None,
) -> tuple[list[dict[str, Any]], LabelPairingResult | None, dict[str, str]]:
    """Bind normalized, remapped choices and inspect each carrier under one guard."""
    if not label_carriers:
        return [], None, {}
    choices = _bind_label_carrier_choices(
        choices_payload,
        known_carriers if known_carriers is not None else label_carriers,
    )
    targets, pairing, paired_bounds = _pair_recordings(
        label_carriers, choices, selected_recordings, resource_reader
    )
    recommendation, details = (
        recommend_label_field(
            label_carriers,
            choices,
            sidecar_reader=sidecar_reader,
            resource_reader=resource_reader,
        )
        if recommend_bids_label_field
        else ({}, {})
    )
    sources = carrier_sources or {}
    rows: list[dict[str, Any]] = []
    timing_errors: dict[str, str] = {}
    for carrier in label_carriers:
        guard = (
            resource_reader.guard([Path(carrier)], purpose="label carrier preview")
            if resource_reader is not None
            else contextlib.nullcontext()
        )
        with guard:
            plan, error = _carrier_plan(
                targets[carrier],
                choices.get(carrier, {}),
                bounds=paired_bounds.get(carrier, set())
                if pairing is not None
                else None,
                source_location=sources.get(str(carrier), ""),
                sidecar_reader=sidecar_reader,
                recommendation=recommendation,
            )
        if error is not None:
            timing_errors[carrier] = error
        # Keep full evidence only on the first automatically recommended row.
        if details and plan.get("label_field_recommendation") == recommendation:
            plan["label_field_recommendation_details"] = details
            details = {}
        rows.append(plan)
    return rows, pairing, timing_errors


def _pair_recordings(
    label_carriers: list[str],
    choices: dict[str, dict[str, Any]],
    selected_recordings: list[str] | None,
    resource_reader: AdmittedResourceReader | None,
) -> tuple[
    dict[str, dict[str, Any]],
    LabelPairingResult | None,
    dict[str, set[AdmittedRecordingBounds]],
]:
    targets = {
        carrier: {
            "path": carrier,
            "selected_target_file": choices.get(carrier, {}).get("target_file", ""),
            "selected_target_files": choices.get(carrier, {}).get("target_files", []),
        }
        for carrier in label_carriers
    }
    pairing = (
        resolve_label_file_pairing(list(targets.values()), selected_recordings)
        if selected_recordings
        else None
    )
    paired_bounds: dict[str, set[AdmittedRecordingBounds]] = {}
    if pairing is not None and resource_reader is not None:
        for recording, carrier in pairing.file_mapping.items():
            bounds = resource_reader.recording_bounds_for(recording)
            if bounds is not None:
                paired_bounds.setdefault(carrier, set()).add(bounds)
    return targets, pairing, paired_bounds


def normalize_label_carrier_choices(payload: Any) -> dict[str, dict[str, Any]]:
    """Return cleaned wizard choices keyed by carrier path or file name."""
    if not isinstance(payload, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for carrier_key, carrier_choices in payload.items():
        if not isinstance(carrier_choices, dict):
            continue
        cleaned: dict[str, Any] = {}
        for key, value in carrier_choices.items():
            key_text = str(key)
            if key_text in {"target_event_codes", "target_files"}:
                cleaned_value: Any = carrier_targets(value)
            elif key_text == "value_decisions":
                cleaned_value = _normalize_value_decision_choices(value)
            elif key_text in CARRIER_CHOICE_FIELDS:
                cleaned_value = str(value).strip()
            else:
                continue
            if cleaned_value:
                cleaned[key_text] = cleaned_value
        if cleaned:
            result[str(carrier_key)] = cleaned
    return result


def _bind_label_carrier_choices(
    choices: dict[str, dict[str, Any]],
    known_carriers: list[str],
) -> dict[str, dict[str, Any]]:
    """Bind explicit choices to scanned identities before selected-scope review."""
    if not choices:
        return {}
    known = list(dict.fromkeys(known_carriers))
    names = [key.strip() for key in choices if key.strip() == path_basename(key)]
    bare = {
        match.requested: list(match.candidates)
        for match in resolve_scan_paths(names, known)
    }
    # Full paths can refer to aliases but cannot match by basename.
    paths_by_identity: dict[str, list[str]] = {}
    if len(names) != len(choices):
        for carrier in known:
            paths_by_identity.setdefault(resolved_path_identity(carrier), []).append(
                carrier
            )

    result: dict[str, dict[str, Any]] = {}
    for raw_key, choice in choices.items():
        key = raw_key.strip()
        matches = bare.get(key)
        if matches is None:
            matches = paths_by_identity.get(resolved_path_identity(key), [])
        code = ""
        message = ""
        if not matches:
            code = "unbound_choice"
            message = "Label carrier choices do not identify a scanned carrier."
        elif len(matches) > 1:
            code = "ambiguous_choice"
            message = "Label carrier choices require an unambiguous full path."
        elif matches[0] in result and result[matches[0]] != choice:
            code = "conflicting_choices"
            message = "Multiple path aliases specify conflicting label carrier choices."
        if code:
            raise PreconditionError(
                message,
                diagnostics={
                    "label_carrier_choices": {
                        "code": code,
                        "path": raw_key,
                        "matching_paths": matches,
                    }
                },
            )
        result[matches[0]] = choice
    return result


def _normalize_value_decision_choices(payload: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for raw_value, raw_decision in payload.items():
        value = str(raw_value).strip()
        if not value or not isinstance(raw_decision, dict):
            continue
        if decision := _decision_fields(raw_decision):
            result[value] = decision
    return result


def _decision_fields(payload: dict[Any, Any]) -> dict[str, Any]:
    decision: dict[str, Any] = {}
    for raw_key, value in payload.items():
        key = str(raw_key)
        if key not in VALUE_DECISION_FIELDS:
            continue
        if key in {"keep_event", "use_as_class"}:
            if isinstance(value, bool):
                decision[key] = value
        elif key == "count":
            if isinstance(value, int) and not isinstance(value, bool):
                decision[key] = max(value, 0)
        elif text := str(value).strip():
            decision[key] = text
    return decision


def _selected_fields(
    path: Path,
    fields: CarrierFields,
    choice: dict[str, Any],
    recommendation: dict[str, Any],
) -> CarrierSelection:
    recommended = str(recommendation.get("field") or "").strip()
    label = choice.get("label_field") or (
        recommended if recommended in fields.labels else next(iter(fields.labels), "")
    )
    time_model = choice.get("time_model") or _default_time_model(path, fields.anchors)
    granularity = choice.get("granularity") or _default_granularity(path)
    duration = choice.get("duration_field") or _default_duration_field(fields.durations)
    method = choice.get("placement_method") or _default_placement_method(
        fields, time_model, granularity, duration
    )
    anchor = choice.get("anchor") or _default_anchor_for_placement(fields, method)
    codes = (
        target_event_codes(choice.get("target_event_codes"), anchor)
        if method == "eeg_event"
        else []
    )
    if codes and anchor in {"", "trial order"}:
        anchor = codes[0]
    return CarrierSelection(
        label=label,
        anchor=anchor,
        duration=duration,
        event_codes=codes,
        time_model=time_model,
        granularity=granularity,
        placement_method=method,
        sample_index_base=str(choice.get("sample_index_base") or "").strip(),
        sample_index_origin=str(choice.get("sample_index_origin") or "").strip(),
    )


def _carrier_plan(
    target: dict[str, Any],
    choice: dict[str, Any],
    *,
    bounds: set[AdmittedRecordingBounds] | None,
    source_location: str,
    sidecar_reader: BidsEventsJsonReader | None,
    recommendation: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    path = Path(target["path"])
    carrier_format = label_carrier_format(path)
    role = choice.get("role") or "external labels"
    overrides = choice.get("value_decisions")
    if not isinstance(overrides, dict):
        overrides = {}
    with open_carrier(path) as source:
        fields = source.fields
        selected = _selected_fields(path, fields, choice, recommendation)
        rules = EventValueRules(selected.label, carrier_format, str(role), overrides)
        observations, issues = source.observe(selected, bounds, rules)
    bids = is_bids_events_name(path.name)
    levels = (
        bids_event_level_labels(path, selected.label, sidecar_reader=sidecar_reader)
        if bids
        else {}
    )
    review = rules.review(observations.labels["value_counts"], levels)
    classes = class_map_from_value_decisions(review.decisions)
    sidecar_present, warnings = _sidecar_status(
        path, fields, selected.label, sidecar_reader, has_levels=bool(levels)
    )
    plan = {
        **target,
        "name": path.name,
        "format": carrier_format,
        "source_kind": "auto_discovered"
        if source_location in {"", "auto"}
        else "user_added",
        "source_location": "" if source_location == "auto" else source_location,
        **_plan_fields(fields, selected, observations, review),
        "bids_event_columns": fields.bids_columns,
        "events_json_sidecar_present": sidecar_present,
        "selected_label_field_levels_available": bool(levels),
        "warnings": warnings + review.warnings,
        "time_model": selected.time_model,
        "sample_index_base": selected.sample_index_base,
        "sample_index_origin": selected.sample_index_origin,
        "granularity": selected.granularity,
        "placement_method": selected.placement_method,
        "role": role,
        "decision": NEEDS_CONFIRMATION,
        "reason": _label_carrier_reason(carrier_format, fields),
        "time_label_preview": observations.preview,
    }
    error = _retained_timing_error(issues, review.decisions)
    if bids:
        _add_recommendation(plan, choice, recommendation)
    if classes:
        plan["run_class_map"] = classes
    return plan, error


def _plan_fields(
    fields: CarrierFields,
    selected: CarrierSelection,
    observations: CarrierObservations,
    review: EventValueReview,
) -> dict[str, Any]:
    return {
        "label_candidates": fields.labels,
        "anchor_candidates": fields.anchors,
        "time_field_candidates": fields.times,
        "interval_start_candidates": list(fields.times),
        "event_code_candidates": fields.event_codes,
        "duration_candidates": fields.durations,
        "selected_label_field": selected.label,
        "selected_anchor": selected.anchor,
        "selected_target_event_codes": selected.event_codes,
        "selected_duration_field": selected.duration,
        "label_row_count": observations.labels["row_count"],
        "label_value_counts": observations.labels["value_counts"],
        "value_decisions": review.decisions,
        "unresolved_values": review.unresolved_values,
        "missing_value_decisions": review.missing_values,
        "selected_anchor_stats": observations.anchor,
        "selected_duration_stats": observations.duration,
        "event_code_label_counts": observations.event_codes,
    }


def _retained_timing_error(
    issues: TimingIssues, decisions: dict[str, dict[str, Any]]
) -> str | None:
    """Only flag the first invalid time for events kept after value review."""
    if not issues:
        return None
    kept = {
        key
        for key, decision in decisions.items()
        if decision.get("decision") == RESOLVED and decision.get("keep_event") is True
    }
    for value, error in issues.items():
        if kept and (value is None or value in kept):
            if isinstance(error, OverflowError):
                raise error
            return error
    return None


def _add_recommendation(
    plan: dict[str, Any], choice: dict[str, Any], recommendation: dict[str, Any]
) -> None:
    explicit = str(choice.get("label_field") or "").strip()
    if explicit:
        plan["label_field_recommendation"] = {
            "field": explicit,
            "source": "explicit_selection",
            "reason_code": "explicit_selection",
            "facts": {},
        }
    elif recommendation:
        plan["label_field_recommendation"] = dict(recommendation)


def _default_time_model(path: Path, anchor_candidates: list[str]) -> str:
    if is_bids_events_name(path.name):
        return "seconds"
    names = [candidate.lower() for candidate in anchor_candidates]
    if any("sample" in name for name in names):
        return "sample_index"
    if any("time" in name or "onset" in name for name in names):
        return "relative_time"
    return "trial_order"


def _default_granularity(path: Path) -> str:
    if is_bids_events_name(path.name):
        return "event"
    if path.suffix.lower() in {".csv", ".tsv", ".mat", ".txt"}:
        return "trial"
    return "unknown"


def _default_duration_field(duration_candidates: list[str]) -> str:
    for candidate in duration_candidates:
        if candidate.lower() == "duration":
            return candidate
    return duration_candidates[0] if duration_candidates else ""


def _default_placement_method(
    fields: CarrierFields, time_model: str, granularity: str, duration_field: str
) -> str:
    if (granularity == "segment" or duration_field) and fields.times:
        return "interval"
    if fields.event_codes and not fields.times:
        return "event_code"
    if time_model in {"seconds", "relative_time", "sample_index"}:
        return "time_field"
    return "eeg_event"


def _default_anchor_for_placement(fields: CarrierFields, method: str) -> str:
    if method == "event_code" and fields.event_codes:
        return fields.event_codes[0]
    if method in {"interval", "time_field"} and fields.times:
        return fields.times[0]
    if method == "eeg_event":
        return "trial order"
    return fields.anchors[0] if fields.anchors else ""


def _label_carrier_reason(carrier_format: str, fields: CarrierFields) -> str:
    if fields.labels and fields.anchors:
        return (
            f"{carrier_format} carrier has candidate label fields and anchors; "
            "review the selected alignment before applying."
        )
    if fields.labels:
        return (
            f"{carrier_format} carrier has candidate label fields; choose the "
            "trial anchor or confirm trial-order alignment."
        )
    return (
        f"{carrier_format} carrier was detected, but its label field could not "
        "be inferred automatically."
    )


def _sidecar_status(
    path: Path,
    fields: CarrierFields,
    selected_label_field: str,
    sidecar_reader: BidsEventsJsonReader | None,
    *,
    has_levels: bool,
) -> tuple[bool, list[str]]:
    sidecar_present = (
        sidecar_reader.has_candidate_for(path)
        if sidecar_reader is not None
        else any(candidate.exists() for candidate in bids_events_json_candidates(path))
    )
    if not is_bids_events_name(path.name):
        return sidecar_present, []
    warnings: list[str] = []
    if not sidecar_present:
        warnings.append(
            f"{path.name} events.json sidecar is missing; class names and event "
            "semantics need confirmation."
        )
    elif selected_label_field and not has_levels:
        warnings.append(
            f"{path.name} events.json does not define Levels for "
            f"{selected_label_field}; class names need confirmation."
        )
    if not fields.times:
        warnings.append(
            f"{path.name} onset column is missing; event timing cannot be "
            "confirmed from BIDS-style event time."
        )
    if not fields.durations:
        warnings.append(
            f"{path.name} duration column is missing; EEG epoch windows will need "
            "manual review after import."
        )
    return sidecar_present, warnings
