"""Bounded multi-run BIDS label-field recommendation and per-field Levels."""

from __future__ import annotations

import contextlib
import csv
import io
import math
import re
from collections import Counter
from collections.abc import Mapping
from itertools import islice
from pathlib import Path
from typing import Any

from . import parsed_cache
from .bids_resources import (
    BidsEventsJsonReader,
    bids_events_json_resource_paths,
    is_bids_events_name,
)
from .event_values import normalized_raw_value
from .label_observations import mapping_value, numeric_value
from .public_projection import PUBLIC_BIDS_RECOMMENDATION_RUN_SAMPLE_LIMIT
from .resource_reader import AdmittedResourceReader

BIDS_LABEL_RECOMMENDATION_ROW_LIMIT_PER_RUN = 2048
BIDS_LABEL_RECOMMENDATION_TOTAL_ROW_LIMIT = 8192
BIDS_LABEL_RECOMMENDATION_BYTE_LIMIT_PER_RUN = 1024 * 1024
BIDS_LABEL_RECOMMENDATION_TOTAL_BYTE_LIMIT = 4 * 1024 * 1024
BIDS_LABEL_RECOMMENDATION_MIN_REFINEMENT_ROW_COVERAGE = 1.0

_GENERIC_BIDS_EVENT_ROLES = {
    "event",
    "events",
    "feedback",
    "fixation",
    "instruction",
    "instructions",
    "response",
    "responses",
    "stimuli",
    "stimulus",
}
_IDENTIFIER_DESCRIPTION_PATTERN = re.compile(
    r"^(?:(?:stimulus|event|marker|trigger|condition|hardware)\s+)?"
    r"(?:identifier|id|code)(?:\s+\d+)?$",
    re.IGNORECASE,
)


def recommend_label_field(
    carriers: list[str],
    choices: dict[str, dict[str, Any]],
    *,
    sidecar_reader: BidsEventsJsonReader | None,
    resource_reader: AdmittedResourceReader | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Contribute each automatic run only once and keep explicit choices separate."""
    automatic_paths = [
        Path(carrier)
        for carrier in carriers
        if is_bids_events_name(Path(carrier).name)
        and not str(choices.get(carrier, {}).get("label_field") or "").strip()
    ]
    if not automatic_paths:
        return {}, {}
    guard = (
        resource_reader.guard(
            automatic_paths, purpose="BIDS label-field recommendation preview"
        )
        if resource_reader is not None
        else contextlib.nullcontext()
    )
    with guard:
        reader = sidecar_reader or BidsEventsJsonReader.from_paths(
            bids_events_json_resource_paths(str(path) for path in automatic_paths),
        )
        row_limit = min(
            BIDS_LABEL_RECOMMENDATION_ROW_LIMIT_PER_RUN,
            BIDS_LABEL_RECOMMENDATION_TOTAL_ROW_LIMIT // len(automatic_paths),
        )
        byte_limit = min(
            BIDS_LABEL_RECOMMENDATION_BYTE_LIMIT_PER_RUN,
            BIDS_LABEL_RECOMMENDATION_TOTAL_BYTE_LIMIT // len(automatic_paths),
        )
        profiles = [
            _bids_label_field_profile(
                path, sidecar_reader=reader, row_limit=row_limit, byte_limit=byte_limit
            )
            for path in automatic_paths
        ]
    evidence = _aggregate_bids_label_field_evidence(profiles)
    if evidence["row_truncated_run_count"] or evidence["byte_truncated_run_count"]:
        return {}, {}
    selected = _recommended_field(evidence)
    if selected is None:
        return {}, {}
    field, reason = selected
    facts = _label_field_recommendation_facts(evidence)
    summary = {
        "field": field,
        "source": "bids_multi_run_evidence",
        "reason_code": reason,
        "facts": facts,
    }
    details = {"reason_code": reason, "facts": dict(facts), "evidence": evidence}
    return summary, details


def _recommended_field(evidence: dict[str, Any]) -> tuple[str, str] | None:
    """Prefer described class refinements, then coverage and task-specific labels."""
    trial_column_coverage = evidence["field_column_run_coverage"]["trial_type"]
    value_column_coverage = evidence["field_column_run_coverage"]["value"]
    trial_row_coverage = evidence["nonempty_row_coverage"]["trial_type"]
    value_row_coverage = evidence["nonempty_row_coverage"]["value"]
    value_is_strong_refinement = bool(
        evidence["value_refines_trial_type"]
        and evidence["nonempty_run_coverage"]["value"] == 1.0
        and value_row_coverage >= BIDS_LABEL_RECOMMENDATION_MIN_REFINEMENT_ROW_COVERAGE
        and value_row_coverage >= trial_row_coverage
        and evidence["multi_value_run_coverage"]["value"] == 1.0
        and evidence["sidecar_level_run_coverage"]["trial_type"] == 1.0
        and evidence["sidecar_level_run_coverage"]["value"] == 1.0
        and evidence["sidecar_level_cross_run_consistency"]["value"] == 1.0
        and evidence["sidecar_observed_value_run_coverage"]["value"] == 1.0
    )
    if value_is_strong_refinement:
        return "value", "value_has_described_classes"
    if (
        trial_column_coverage > 0
        and value_column_coverage > 0
        and trial_row_coverage >= BIDS_LABEL_RECOMMENDATION_MIN_REFINEMENT_ROW_COVERAGE
        and value_row_coverage < trial_row_coverage
    ):
        return "trial_type", "trial_type_has_more_complete_rows"
    if (
        trial_column_coverage > 0
        and evidence["nonempty_run_coverage"]["trial_type"] == 1.0
        and evidence["generic_trial_role_run_coverage"] < 1.0
    ):
        return "trial_type", (
            "trial_type_over_numeric_value"
            if evidence["numeric_only"]["value"] and value_column_coverage > 0
            else "trial_type_has_task_labels"
        )
    if (
        value_column_coverage > 0
        and evidence["nonempty_run_coverage"]["value"] == 1.0
        and (
            trial_column_coverage == 0
            or evidence["nonempty_run_coverage"]["trial_type"] < 1.0
        )
    ):
        return "value", "value_is_only_supported_field"
    return None


def _label_field_recommendation_facts(
    evidence: dict[str, Any],
) -> dict[str, Any]:
    return {
        "selected_run_count": evidence["selected_run_count"],
        "total_sampled_row_count": evidence["total_sampled_row_count"],
        "row_sample_limit_per_run": evidence["row_sample_limit_per_run"],
        "total_row_sample_limit": evidence["total_row_sample_limit"],
        "nonempty_row_coverage": dict(evidence["nonempty_row_coverage"]),
        "minimum_refinement_row_coverage": (
            BIDS_LABEL_RECOMMENDATION_MIN_REFINEMENT_ROW_COVERAGE
        ),
    }


def _bids_label_field_profile(
    path: Path,
    *,
    sidecar_reader: BidsEventsJsonReader,
    row_limit: int = BIDS_LABEL_RECOMMENDATION_ROW_LIMIT_PER_RUN,
    byte_limit: int = BIDS_LABEL_RECOMMENDATION_BYTE_LIMIT_PER_RUN,
) -> dict[str, Any]:
    row_limit = max(int(row_limit), 0)
    byte_limit = max(int(byte_limit), 0)
    counts: dict[str, Counter[str]] = {"trial_type": Counter(), "value": Counter()}
    sampled_row_count = 0
    sampled_byte_count = 0
    byte_truncated = False
    row_truncated = False
    try:
        file_bytes = max(int(path.stat().st_size), 0)
        table = None
        if file_bytes <= byte_limit:
            with contextlib.suppress(parsed_cache.ParsedContentTooLargeError):
                table = parsed_cache.parsed_delimited_table(path, delimiter="\t")
        if table is not None:
            sampled_byte_count = table.file_bytes
            columns = {str(column).strip() for column in table.fieldnames}
            sampled_rows = table.dict_rows(limit=row_limit)
            row_truncated = len(table.rows) > len(sampled_rows)
        else:
            text, sampled_byte_count, byte_truncated = _bounded_tsv_text(
                path,
                byte_limit=byte_limit,
            )
            with io.StringIO(text, newline="") as handle:
                reader = csv.DictReader(handle, delimiter="\t")
                columns = {str(column).strip() for column in reader.fieldnames or []}
                sampled_rows = list(islice(reader, row_limit))
                row_truncated = next(reader, None) is not None
        for row in sampled_rows:
            sampled_row_count += 1
            for field, frequencies in counts.items():
                if value := normalized_raw_value(row.get(field)):
                    frequencies[value] += 1
    except (OSError, UnicodeDecodeError, csv.Error):
        columns = set()
    return {
        "columns": columns,
        "sampled_row_count": sampled_row_count,
        "row_sample_limit": row_limit,
        "sampled_byte_count": sampled_byte_count,
        "byte_sample_limit": byte_limit,
        "byte_truncated": byte_truncated,
        "row_truncated": row_truncated,
        "counts": counts,
        "levels": {
            field: bids_event_level_labels(
                path,
                field,
                sidecar_reader=sidecar_reader,
            )
            for field in ("trial_type", "value")
        },
    }


def _bids_field_coverage(
    profiles: list[dict[str, Any]], field: str, sampled_rows: int
) -> dict[str, float | bool]:
    """Include empty runs in coverage, but only compare populated sets."""
    runs = len(profiles)
    populated = [p["counts"][field] for p in profiles if p["counts"][field]]
    levels = [p["levels"][field] for p in profiles if p["levels"][field]]
    return {
        "nonempty_run_coverage": _ratio(len(populated), runs),
        "nonempty_row_coverage": _ratio(
            sum(c.total() for c in populated), sampled_rows
        ),
        "field_column_run_coverage": _ratio(
            sum(field in p["columns"] for p in profiles), runs
        ),
        "categorical_run_coverage": _ratio(
            sum(_is_repeated_categorical(c) for c in populated), runs
        ),
        "multi_value_run_coverage": _ratio(sum(len(c) >= 2 for c in populated), runs),
        "cross_run_consistency": _cross_run_set_consistency(populated),
        "sidecar_level_run_coverage": _ratio(len(levels), runs),
        "sidecar_level_cross_run_consistency": _cross_run_set_consistency(levels),
        "sidecar_observed_value_run_coverage": _ratio(
            sum(_sidecar_levels_cover_observed(p, field) for p in profiles), runs
        ),
        "numeric_only": bool(populated)
        and all(numeric_value(value) is not None for c in populated for value in c),
    }


def _aggregate_bids_label_field_evidence(
    profiles: list[dict[str, Any]],
) -> dict[str, Any]:
    runs = len(profiles)
    row_counts = [p["sampled_row_count"] for p in profiles]
    sampled_rows = sum(row_counts)
    sample = row_counts[:PUBLIC_BIDS_RECOMMENDATION_RUN_SAMPLE_LIMIT]

    generic = refined = 0
    for profile in profiles:
        levels = profile["levels"]
        if _is_generic_event_role_taxonomy(levels["trial_type"]):
            generic += 1
            refined += _has_meaningful_value_refinement(
                levels["trial_type"], levels["value"]
            )
    generic_coverage = _ratio(generic, runs)
    refinement_coverage = _ratio(refined, runs)

    # Public evidence is keyed by metric, with both candidate fields under it.
    coverage: dict[str, dict[str, float | bool]] = {}
    for field in ("trial_type", "value"):
        for metric, value in _bids_field_coverage(
            profiles, field, sampled_rows
        ).items():
            coverage.setdefault(metric, {})[field] = value

    return {
        "selected_run_count": runs,
        "row_sample_limit_per_run": max(
            (p["row_sample_limit"] for p in profiles), default=0
        ),
        "total_row_sample_limit": BIDS_LABEL_RECOMMENDATION_TOTAL_ROW_LIMIT,
        "byte_sample_limit_per_run": max(
            (p["byte_sample_limit"] for p in profiles), default=0
        ),
        "total_byte_sample_limit": BIDS_LABEL_RECOMMENDATION_TOTAL_BYTE_LIMIT,
        "total_sampled_byte_count": sum(p["sampled_byte_count"] for p in profiles),
        "byte_truncated_run_count": sum(p["byte_truncated"] for p in profiles),
        "row_truncated_run_count": sum(p["row_truncated"] for p in profiles),
        "sampled_row_counts": sample,
        "sampled_row_counts_sample_limit": PUBLIC_BIDS_RECOMMENDATION_RUN_SAMPLE_LIMIT,
        "sampled_row_counts_total": runs,
        "sampled_row_counts_truncated": runs - len(sample),
        "total_sampled_row_count": sampled_rows,
        **coverage,
        "generic_trial_role_run_coverage": generic_coverage,
        "meaningful_value_refinement_run_coverage": refinement_coverage,
        "value_refines_trial_type": generic_coverage == refinement_coverage == 1.0,
    }


def _is_generic_event_role_taxonomy(levels: dict[str, str]) -> bool:
    if not levels:
        return False
    normalized = {
        re.sub(r"[\s_-]+", " ", str(value).strip().casefold()) for value in levels
    }
    return normalized <= _GENERIC_BIDS_EVENT_ROLES


def _has_meaningful_value_refinement(
    trial_levels: dict[str, str],
    value_levels: dict[str, str],
) -> bool:
    """Compare described values with an already verified generic role taxonomy."""
    if len(value_levels) <= len(trial_levels):
        return False
    meaningful_count = sum(
        _is_meaningful_class_level(code, description)
        for code, description in value_levels.items()
    )
    return meaningful_count >= 2 and meaningful_count / len(value_levels) >= 0.75


def _is_meaningful_class_level(code: str, description: str) -> bool:
    code_text = str(code).strip()
    description_text = str(description).strip()
    if not code_text or not description_text:
        return False
    normalized_code = re.sub(r"[\s_-]+", " ", code_text.casefold())
    normalized_description = re.sub(r"[\s_-]+", " ", description_text.casefold())
    if normalized_description == normalized_code:
        return False
    if normalized_description in _GENERIC_BIDS_EVENT_ROLES:
        return False
    if _IDENTIFIER_DESCRIPTION_PATTERN.fullmatch(normalized_description):
        return False
    return any(character.isalpha() for character in description_text)


def _sidecar_levels_cover_observed(
    profile: dict[str, Any],
    field: str,
) -> bool:
    observed = {str(value).strip() for value in profile["counts"][field]}
    levels = {str(value).strip() for value in profile["levels"][field]}
    return bool(observed and levels and observed <= levels)


def _bounded_tsv_text(path: Path, *, byte_limit: int) -> tuple[str, int, bool]:
    """Read complete TSV lines within a fixed byte budget."""
    if byte_limit <= 0:
        return "", 0, True
    with path.open("rb") as handle:
        payload = handle.read(byte_limit + 1)
    truncated = len(payload) > byte_limit
    payload = payload[:byte_limit]
    if truncated:
        line_end = max(payload.rfind(b"\n"), payload.rfind(b"\r"))
        payload = payload[: line_end + 1] if line_end >= 0 else b""
    return payload.decode("utf-8-sig"), len(payload), truncated


def _cross_run_set_consistency(groups: list[Mapping[str, object]]) -> float:
    """Compare observed keys without retaining another set for each recording."""
    if not groups:
        return 0.0
    if len(groups) == 1:
        return 1.0
    common = set(groups[0])
    union: set[str] = set()
    for group in groups:
        common.intersection_update(group)
        union.update(group)
    return _ratio(len(common), len(union))


def _is_repeated_categorical(counts: Counter[str]) -> bool:
    nonempty_count = counts.total()
    cardinality = len(counts)
    if nonempty_count < 2 or cardinality < 2:
        return False
    reasonable_cardinality = cardinality <= min(
        32,
        max(4, int(math.sqrt(nonempty_count)) * 4),
    )
    repeated_count = sum(count for count in counts.values() if count > 1)
    return reasonable_cardinality and repeated_count / nonempty_count >= 0.5


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def bids_event_level_labels(
    path: Path,
    label_field: str,
    *,
    sidecar_reader: BidsEventsJsonReader | None = None,
) -> dict[str, str]:
    if not label_field:
        return {}
    reader = sidecar_reader or BidsEventsJsonReader.from_paths(
        bids_events_json_resource_paths([str(path)]),
    )
    for sidecar in reader.candidate_paths_for(path):
        if payload := reader.read_object(sidecar, field=label_field):
            # A more local field replaces the entire inherited field object,
            # including the absence of Levels; its nested keys are not merged.
            return _levels_for_field(payload, label_field)
    return {}


def _levels_for_field(payload: dict[str, Any], label_field: str) -> dict[str, str]:
    field_payload = mapping_value(payload, label_field)
    if not isinstance(field_payload, dict):
        return {}
    levels = mapping_value(field_payload, "Levels")
    if not isinstance(levels, dict):
        return {}
    result: dict[str, str] = {}
    for key, value in levels.items():
        code = normalized_raw_value(key)
        label = _clean_level_label(value)
        if code and label:
            result[code] = label
    return result


def _clean_level_label(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("LongName", "Description", "description", "name"):
            text = normalized_raw_value(value.get(key))
            if text:
                return text
        return ""
    return normalized_raw_value(value)
