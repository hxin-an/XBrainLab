"""Format-level EEG event semantics shared by import paths."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

# Prefer specific event counts over generic source totals.
EVENT_COUNT_KEYS = (
    "event_count",
    "total_events",
    "occurrence_count",
    "occurrences",
    "count",
    "total_count",
)

_GDF_EVENT_SEMANTICS: dict[str, dict[str, str]] = {
    "1023": {
        "bucket": "not_used",
        "use_as": "Exclude bad trials",
        "reason": "Rejected / artifact trial",
        "evidence": "GDF event semantics",
    },
    "32766": {
        "bucket": "not_used",
        "use_as": "Ignore",
        "reason": "System / boundary marker",
        "evidence": "GDF event semantics",
    },
}


def decimal_event_code(code: str) -> int | None:
    """Keep nondecimal markers and overlong labels as opaque EEG event names."""
    if not code.isdecimal():
        return None
    try:
        return int(code)
    except ValueError:
        # Python limits decimal integer conversion for unusually long input.
        return None


def event_code_sort_key(code: str) -> tuple[int, int | str]:
    """Order decimal codes numerically, then named markers case-insensitively."""
    number = decimal_event_code(code)
    return (0, number) if number is not None else (1, code.casefold())


def sorted_event_codes(values: Iterable[Any]) -> list[str]:
    """Normalize and deduplicate event names for import and epoch handoff."""
    codes = {str(item).strip() for item in values if str(item).strip()}
    return sorted(codes, key=event_code_sort_key)


def nonblank_class_map(mapping: Mapping[Any, Any]) -> dict[str, str]:
    """Discard blank pairs without changing the spelling of reviewed labels."""
    return {
        str(code): str(label)
        for code, label in mapping.items()
        if str(code).strip() and str(label).strip()
    }


def internal_event_aliases(
    codes: Iterable[str], class_map: Mapping[str, str]
) -> dict[str, str]:
    """Use the event code itself when no internal class alias is mapped."""
    return {
        code: alias
        for code in codes
        if (alias := str(class_map.get(code) or code).strip())
    }


def internal_event_code_from_row(row: dict[str, Any]) -> str:
    """Read a preview row using the import format's event-code field precedence."""
    for key in (
        "event_code",
        "original_event_code",
        "original_code",
        "original_label",
        "value",
        "raw_value",
        "code",
        "label",
        "event_label",
    ):
        value = str(row.get(key) or "").strip()
        if value:
            return value
    return ""


def gdf_event_semantic(code: str, suffixes: set[str]) -> dict[str, str] | None:
    """Return a standard GDF event role when every source is a GDF file."""
    normalized_suffixes = {str(suffix).casefold() for suffix in suffixes}
    if normalized_suffixes != {".gdf"}:
        return None
    semantic = _GDF_EVENT_SEMANTICS.get(str(code).strip())
    return dict(semantic) if semantic is not None else None


def mark_gdf_rejected_trials(data: Any) -> bool:
    """Convert GDF rejected-trial code 1023 to an MNE BAD annotation."""
    if _data_suffix(data) != ".gdf":
        return False
    mne_data = data.get_mne()
    annotations = getattr(mne_data, "annotations", None)
    if annotations is None or len(annotations) == 0:
        return False
    rename_map = {
        str(description): "BAD_rejected_trial"
        for description in annotations.description
        if _normalized_event_code(description) == "1023"
    }
    if not rename_map:
        return False
    # Rename the already-attached annotations in place. Re-attaching an
    # ``orig_time=None`` annotation snapshot makes MNE add ``first_time`` a
    # second time for cropped/non-zero-first-sample recordings.
    annotations.rename(rename_map)
    return True


def _data_suffix(data: Any) -> str:
    for name in ("get_filepath", "get_filename"):
        getter = getattr(data, name, None)
        if not callable(getter):
            continue
        value = getter()
        if value:
            return Path(str(value)).suffix.casefold()
    return ""


def _normalized_event_code(description: Any) -> str:
    normalized = " ".join(str(description).strip().split()).casefold()
    aliases = {
        "1023": "1023",
        "stimulus/s 1023": "1023",
        "event/e 1023": "1023",
    }
    return aliases.get(normalized, normalized)
