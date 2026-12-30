"""Pure presenter helpers for the Data Import review step."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from os.path import commonprefix
from pathlib import Path
from posixpath import splitext
from typing import Any

from XBrainLab.backend.application.resource_guard import ResourceChecker
from XBrainLab.backend.load_data.metadata import RECORDING_ENTITIES
from XBrainLab.backend.load_data.path_identity import (
    normalized_path_identity,
    path_basename,
)
from XBrainLab.backend.load_data.review import target_step_for_interpretation_text

from .review_import_presenter import recipe_note

ReviewRow = tuple[str, str, str, str]


def compact_review_rows(rows: list[ReviewRow]) -> list[ReviewRow]:
    compacted: list[ReviewRow] = []
    metadata: list[ReviewRow] = []
    needs_subject = False
    insert_at = 0
    for row in rows:
        target, issue, _, action = row
        if (
            target != "Review Metadata"
            and "metadata" not in " ".join((target, issue, action)).lower()
        ):
            compacted.append(row)
            continue
        fields = _metadata_fields(row)
        if fields and "subject" not in fields:
            continue
        if not metadata:
            insert_at = len(compacted)
        metadata.append(row)
        needs_subject |= "subject" in fields
    if metadata:
        impact = (
            "Required fields need review: subject."
            if needs_subject
            else "Metadata choices need review."
        )
        if files := review_group_files(metadata):
            impact += "\n" + review_grouped_impact_text(files, [])
        compacted.insert(
            insert_at,
            (
                "Review Metadata",
                "Review metadata",
                impact,
                "Review the metadata table.",
            ),
        )
    return compacted


_METADATA_FIELD = re.compile(
    r"\b(?:" + "|".join(map(re.escape, RECORDING_ENTITIES)) + r")\b"
)


def _metadata_fields(row: ReviewRow) -> set[str]:
    return set(_METADATA_FIELD.findall(" ".join(row).lower()))


def merge_review_rows(rows: list[ReviewRow]) -> list[ReviewRow]:
    grouped: dict[tuple[str, str, str, str], list[ReviewRow]] = {}
    for row in rows:
        target_step, issue, impact, next_action = row
        key = (
            target_step,
            review_text_without_file_refs(issue),
            review_text_without_file_refs(impact),
            review_text_without_file_refs(next_action),
        )
        grouped.setdefault(key, []).append(row)

    merged: list[ReviewRow] = []
    for group_rows in grouped.values():
        if len(group_rows) == 1 or len(files := review_group_files(group_rows)) <= 1:
            merged.extend(group_rows)
            continue
        first_target_step, first_issue, _first_impact, first_next_action = group_rows[0]
        merged.append(
            (
                first_target_step,
                review_grouped_issue_text(first_issue),
                review_grouped_impact_text(
                    files, review_group_shared_details(group_rows)
                ),
                review_grouped_next_action_text(first_next_action),
            )
        )
    return merged


def review_group_files(rows: list[ReviewRow]) -> list[str]:
    files: dict[str, None] = {}
    for row in rows:
        for value in row[1:]:
            for match in _FILE_REF.finditer(value):
                if name := Path(match.group().replace("\\", "/")).name:
                    files[name] = None
    return list(files)


def review_group_shared_details(rows: list[ReviewRow]) -> list[str]:
    details: list[str] = []
    for _, _, impact, _ in rows:
        detail = impact.strip()
        if not detail or _FILE_REF.search(impact):
            continue
        if detail.lower() in {"check", "confirm", "fix first", "no action needed."}:
            continue
        if detail not in details:
            details.append(detail)
            if len(details) == 2:
                break
    return details


def review_text_without_file_refs(text: str) -> str:
    normalized = _FILE_REF.sub("{file}", str(text).strip())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized.lower()


_FILE_REF = re.compile(
    r"(?<![\w.-])(?:[A-Za-z]:)?(?:[\\/][^\s:;,]+)*[\\/]*"
    r"[^\\/\s:;,]+\.(gdf|edf|set|fif|vhdr|mat|csv|tsv)(?![\w-])",
    re.IGNORECASE,
)


def review_grouped_issue_text(issue: str) -> str:
    text = issue.strip()
    text = _FILE_REF.sub("{file}", text)
    replacements = {
        "{file} needs": "Files need",
        "{file} requires": "Files require",
        "{file} has": "Files have",
        "{file} is": "Files are",
        "{file} was": "Files were",
        "{file}": "Files",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


def review_grouped_next_action_text(next_action: str) -> str:
    return _FILE_REF.sub("these files", next_action.strip())


def review_grouped_impact_text(files: list[str], details: list[str]) -> str:
    shown = files[:4]
    text = f"{len(files)} files affected: " + ", ".join(shown)
    extra_count = len(files) - len(shown)
    if extra_count > 0:
        text = f"{text}; +{extra_count} more"
    if details:
        text = f"{text}\n" + "\n".join(details)
    return text


def format_capability_notes(values: Any) -> list[tuple[str, str]]:
    if not isinstance(values, list):
        return []
    grouped: dict[tuple[str, str, str], int] = {}
    for value in values:
        if not isinstance(value, dict):
            continue
        format_name = str(value.get("format") or value.get("name") or "Source")
        status = str(value.get("status") or "review").replace("_", " ")
        message = str(value.get("message") or "").strip()
        grouped[(format_name, status, message)] = (
            grouped.get((format_name, status, message), 0) + 1
        )
    notes = []
    for (format_name, status, message), count in grouped.items():
        title = f"{format_name}: {status}"
        if count > 1:
            title += f" ({count} files)"
        # Format guidance is available on hover. Surface actual limits in the row.
        visible = title if status in {"limited", "blocked", "unsupported"} else ""
        notes.append((visible, f"{title}. {message}".strip()))
    return notes


def recipe_change_notes(value: Any) -> Iterator[tuple[str, str]]:
    """Only changed recipe entries contribute to the review summary."""
    if not isinstance(value, dict):
        return
    for row in value.get("diff_rows", []) or []:
        if not isinstance(row, dict) or str(row.get("status")).casefold() != "changed":
            continue
        if detail := str(row.get("detail") or "").strip():
            issue = str(row.get("item") or "Recipe reload")
            yield f"{issue} changed", f"{issue}: {detail}"


def recipe_file_labels(
    entries: list[dict[str, Any]], path_key: str, name_key: str
) -> dict[str, str]:
    labels = {}
    groups: dict[str, list[str]] = defaultdict(list)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get(path_key) or "").strip()
        if not path or path in labels:
            continue
        name = str(entry.get(name_key) or path_basename(path))
        labels[path] = name
        groups[name.casefold()].append(path)
    for paths in groups.values():
        if len(paths) > 1:
            normalized = [path.replace("\\", "/") for path in paths]
            prefix = commonprefix(normalized)
            start = prefix.rfind("/") + 1
            for path in paths:
                labels[path] = path[start:]
    return labels


def _review_action_detail_is_generic(text: str) -> bool:
    lowered = " ".join(str(text).strip().lower().split())
    if not lowered:
        return True
    generic_phrases = (
        "this choice affects imported metadata, labels, or downstream "
        "training readiness.",
        "this choice affects imported metadata, labels, and downstream "
        "training readiness.",
        "this choice affects training readiness.",
        "this import cannot be applied until the issue is fixed.",
        "fix this item before importing.",
        "review the target step and confirm the choice.",
        "review match labels.",
        "review metadata",
        "confirm label placement.",
        "confirm the choice.",
    )
    return lowered in generic_phrases


def _review_action_default_detail(target_step: str) -> str:
    return {
        "Choose EEG Data": "Confirm which EEG files belong in this import.",
        "Load Labels": ("Load or choose the label source before import can continue."),
        "Review Metadata": "Fill required metadata fields before import.",
        "Match Labels": (
            "Choose how label values align with EEG events before import."
        ),
    }.get(target_step, "Review this setting before import.")


def _review_action_issue_title(
    target_step: str,
    issue: str,
    impact: str,
    next_action: str,
) -> str:
    lowered = " ".join((issue, impact, next_action)).lower()
    if target_step == "Review Metadata":
        return "Required metadata is missing"
    if target_step == "Match Labels":
        if "alignment" in lowered or "pair" in lowered or "carrier" in lowered:
            return "Label alignment is unresolved"
        if "event role" in lowered or "event mapping" in lowered:
            return "EEG event mapping is incomplete"
        if "placement" in lowered or "class" in lowered or "event" in lowered:
            return "Label placement is ambiguous"
        return "Label matching is incomplete"
    if target_step == "Load Labels":
        return "Label source is incomplete"
    if target_step == "Choose EEG Data":
        return "EEG data is incomplete"
    return issue.removeprefix("Confirm ").removeprefix("Review ").strip() or issue


def action_button_text(target_step: str) -> str:
    return {
        "Match Labels": "Go to Match Labels",
        "Choose EEG Data": "Go to EEG Data",
        "Load Labels": "Go to Labels",
        "Review Metadata": "Go to Metadata",
    }.get(target_step, target_step)


def action_text(
    target_step: str, issue: str, impact: str, next_action: str
) -> tuple[str, list[str]]:
    title = _review_action_issue_title(target_step, issue, impact, next_action)
    details: list[str] = []
    is_local_review_item = target_step == "Review and Import"
    if (
        not is_local_review_item
        and issue not in (title, impact, next_action)
        and not _review_action_detail_is_generic(issue)
    ):
        details.append(issue)
    if impact and not _review_action_detail_is_generic(impact):
        details.append(impact)
    if (
        next_action
        and next_action not in details
        and not _review_action_detail_is_generic(next_action)
    ):
        details.append(next_action)
    if not details and not is_local_review_item:
        details.append(_review_action_default_detail(target_step))
    return title, details


def resource_status(preflight: object) -> dict[str, str]:
    preflight = preflight if isinstance(preflight, dict) else {}
    risk_level = resource_risk(preflight)
    action = "Go to EEG Data" if risk_level == "blocking" else ""
    return {
        "item": "Resource check",
        "status": risk_level.capitalize(),
        "summary": _review_resource_check_text(preflight),
        "action": action,
        "target_step": "Choose EEG Data",
    }


def _review_resource_check_text(preflight: dict[str, Any]) -> str:
    required = _format_resource_memory_size(
        preflight.get(
            "required_memory_bytes",
            preflight.get("estimated_ram_working_set_bytes"),
        )
    )
    available = _format_resource_memory_size(
        preflight.get(
            "available_memory_bytes",
            preflight.get("available_ram_bytes"),
        )
    )
    if required != "Unknown" and available != "Unknown":
        return f"Estimated RAM {required} / Available RAM {available}"

    message = str(preflight.get("message") or "").strip()
    if message:
        return message.splitlines()[0]
    return "Resource availability was not reported for this preview"


def resource_risk(preflight: object) -> str:
    if not isinstance(preflight, dict):
        return "unknown"
    risk_level = str(preflight.get("risk_level") or "unknown").casefold()
    if risk_level in {"safe", "warning", "blocking", "unknown"}:
        return risk_level
    return "unknown"


def _format_resource_memory_size(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return "Unknown"
    return ResourceChecker.format_memory_size(value)


def _review_note_detail_is_generic(text: str) -> bool:
    return _review_action_detail_is_generic(text) or text.casefold() in {
        "open the report for details.",
        "no action needed.",
        "no action is required unless the import summary is unexpected.",
        "import may still be usable, but downstream labels or "
        "metadata may need review.",
        "open the target step and resolve or confirm this item before import.",
    }


def decision_notes(
    notes: list[ReviewRow], *, skip_labels: bool
) -> Iterator[tuple[str, str, str]]:
    target_items = {
        "Choose EEG Data": "EEG data",
        "Review Metadata": "Metadata",
        "Load Labels": "Label source",
        "Match Labels": "Label placement",
    }
    for step, issue, impact, action in merge_review_rows(notes):
        target = (
            target_step_for_interpretation_text(issue)
            if step == "Review and Import"
            else step
        )
        item = target_items.get(
            target, "Recipe" if "recipe" in issue.casefold() else "EEG data"
        )
        if skip_labels and item in {
            "Label source",
            "Label placement",
        }:
            continue
        details = [issue]
        for text in (impact, action):
            if (
                text
                and text not in details
                and not _review_note_detail_is_generic(text)
            ):
                details.append(text)
        title = issue
        count, _, _ = impact.partition(":")
        if count.endswith(" files affected"):
            title = f"{issue.rstrip('.')} ({count})"
        yield item, title, " ".join(details)


def scoped_format_notes(
    capabilities: Iterable[object],
    *,
    scanned: Iterable[str],
    recordings: Iterable[str],
    label_files: Iterable[str] | None,
    skip_labels: bool,
    excluded: Callable[[str], bool],
) -> Iterator[tuple[str, str, str]]:
    """Include only format issues for the current recording and label selection."""
    eeg_paths = {normalized_path_identity(path) for path in recordings}
    narrowed_scope = any(
        normalized_path_identity(str(path)) not in eeg_paths for path in scanned
    )
    label_paths = {normalized_path_identity(path) for path in label_files or ()}
    associated_paths = eeg_paths | label_paths
    associated_stems = associated_paths | {
        splitext(path)[0] for path in associated_paths
    }
    by_item: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for capability in capabilities:
        if not isinstance(capability, dict) or capability.get("status") not in {
            "needs_review",
            "limited",
            "blocked",
            "unsupported",
        }:
            continue
        role = str(capability.get("role") or "")
        path = normalized_path_identity(str(capability.get("path") or ""))
        if role == "eeg" and path and path not in eeg_paths:
            continue
        if role == "external_labels" and (
            label_files is None or (path and path not in label_paths)
        ):
            continue
        if (
            role in {"sidecar", "device_export"}
            and narrowed_scope
            and path
            and path not in associated_paths
            and splitext(path)[0] not in associated_stems
        ):
            continue
        item = {
            "external_labels": "Label source",
            "sidecar": "Label source",
            "metadata": "Metadata",
        }.get(role, "EEG data")
        if item == "Label source" and (
            skip_labels or excluded(str(capability.get("path") or ""))
        ):
            continue
        by_item[item].append(capability)
    for item, group in by_item.items():
        for title, detail in format_capability_notes(group):
            yield item, title, detail


def recipe_action(checked: bool) -> str:
    return "Cancel save" if checked else "Save recipe"


def recipe_status(checked: bool, *, loaded: bool) -> dict[str, str]:
    if checked:
        status, text = "Will save", "After successful import"
    elif loaded:
        status, text = "Loaded", "Saved settings applied"
    else:
        status, text = "Not saved", recipe_note()
    return {
        "item": "Recipe",
        "status": status,
        "summary": text,
        "action": recipe_action(checked),
    }


def annotate_status_rows(
    rows: list[dict[str, str]], notes_by_row: dict[str, list[tuple[str, str]]]
) -> list[dict[str, str]]:
    for row in rows:
        notes = notes_by_row.get(row["item"], [])
        if notes:
            titles = list(dict.fromkeys(title for title, _ in notes if title))
            if titles:
                brief = titles[0]
                if len(titles) > 1:
                    brief += f" (+{len(titles) - 1} more)"
                row["summary"] = f"{row['summary']} · {brief}"
            row["detail"] = "\n".join(dict.fromkeys(detail for _, detail in notes))
    return rows
