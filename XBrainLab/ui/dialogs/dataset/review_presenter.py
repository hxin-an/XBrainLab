"""Pure presenter helpers for the Data Import review step."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from XBrainLab.backend.load_data.metadata import RECORDING_ENTITIES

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
