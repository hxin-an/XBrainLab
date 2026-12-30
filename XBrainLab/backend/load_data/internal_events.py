"""Internal EEG event evidence for Data Interpretation previews."""

from __future__ import annotations

import contextlib
import importlib
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.event_semantics import (
    decimal_event_code,
    event_code_sort_key,
    gdf_event_semantic,
    nonblank_class_map,
)

from .metadata import FileMetadataResolution
from .path_identity import (
    normalized_path_identity,
    path_basename,
    resolved_path_identity,
)
from .resource_reader import AdmittedResourceReader

INTERNAL_EVENT_EXTENSIONS = (
    ".gdf",
    ".edf",
    ".bdf",
    ".set",
    ".vhdr",
    ".fif",
    ".fif.gz",
    ".cnt",
)

_PATTERN_MIN_COUNT_PER_FILE = 5
_PATTERN_MIN_LABEL_CODES = 2
_PATTERN_MAX_LABEL_CODES = 12
_CLASS_LIKE_TOKENS = {
    "left",
    "right",
    "hand",
    "foot",
    "feet",
    "tongue",
    "target",
    "non-target",
    "nontarget",
    "standard",
    "deviant",
    "rest",
}
_NUMBER_RE = re.compile(r"\b\d+\b")


def build_internal_event_preview(
    selected_files: list[str],
    *,
    resource_reader: AdmittedResourceReader | None = None,
) -> dict[str, Any]:
    """Build UI/agent-readable evidence from events embedded in EEG files."""
    event_files = [
        str(item) for item in selected_files if _has_internal_event_extension(str(item))
    ]
    if not event_files:
        return {}

    file_identities = [resolved_path_identity(item) for item in event_files]
    file_names = [Path(item).name or str(item) for item in event_files]
    display_names = dict(zip(file_identities, file_names, strict=True))
    aggregates, scan_warnings = _collect_event_counts(
        event_files, file_identities, resource_reader
    )
    candidate_rows: list[dict[str, Any]] = []
    not_used_rows: list[dict[str, Any]] = []
    semantics_by_code = {
        str(stats["code"]): _semantic_for_event(stats) for stats in aggregates.values()
    }
    _apply_count_pattern_evidence(
        aggregates,
        semantics_by_code,
        file_identities,
    )
    for stats in sorted(aggregates.values(), key=_event_sort_key):
        semantic = semantics_by_code[str(stats["code"])]
        row = _preview_row(
            stats,
            semantic,
            file_identities,
            display_names=display_names,
        )
        if semantic["bucket"] == "candidate":
            candidate_rows.append(row)
        else:
            not_used_rows.append(row)

    result: dict[str, Any] = {
        "source": "mne_internal_events",
        "file_count": len(event_files),
        "scanned_files": file_identities,
        "scanned_file_names": file_names,
        "event_count": sum(int(item["total_count"]) for item in aggregates.values()),
        "candidate_label_events": candidate_rows,
        "not_used_events": not_used_rows,
        "names_reliable": _names_reliable(candidate_rows),
        "pattern_status": _pattern_status(candidate_rows, not_used_rows),
    }
    if scan_warnings:
        result["scan_warnings"] = scan_warnings
    return result


def _read_internal_events_for_file(path: str) -> dict[str, Any]:
    """Read embedded events from one EEG file using MNE without preloading data."""
    mne = importlib.import_module("mne")

    mne_object = _read_mne_object(path, mne)
    try:
        return {"events": _events_from_mne_object(mne_object)}
    finally:
        with contextlib.suppress(Exception):
            close = getattr(mne_object, "close", None)
            if callable(close):
                close()


def _read_mne_object(path: str, mne: Any) -> Any:
    lower = str(path).lower()
    suffix = Path(lower).suffix
    if lower.endswith((".fif", ".fif.gz")):
        return mne.io.read_raw_fif(path, preload=False, verbose="ERROR")
    if suffix == ".gdf":
        return mne.io.read_raw_gdf(path, preload=False, verbose="ERROR")
    if suffix == ".edf":
        return mne.io.read_raw_edf(path, preload=False, verbose="ERROR")
    if suffix == ".bdf":
        return mne.io.read_raw_bdf(path, preload=False, verbose="ERROR")
    if suffix == ".vhdr":
        return mne.io.read_raw_brainvision(path, preload=False, verbose="ERROR")
    if suffix == ".cnt":
        return mne.io.read_raw_cnt(path, preload=False, verbose="ERROR")
    if suffix == ".set":
        try:
            return mne.io.read_raw_eeglab(
                path,
                uint16_codec="latin1",
                preload=False,
                verbose="ERROR",
            )
        except Exception:
            return mne.io.read_epochs_eeglab(
                path,
                uint16_codec="latin1",
                verbose="ERROR",
            )
    raise ValueError(f"Unsupported internal event source: {path}")


def reviewed_recording_events(mne_object: Any) -> tuple[Any, dict[int, str]]:
    """Read the same event stream during Preview and event-code Apply."""
    mne = importlib.import_module("mne")
    annotations = getattr(mne_object, "annotations", None)
    if annotations is not None and len(annotations):
        with contextlib.suppress(Exception):
            events, names = mne.events_from_annotations(mne_object, verbose="ERROR")
            if len(events):
                return events, {int(value): str(key) for key, value in names.items()}
    events = getattr(mne_object, "events", None)
    if events is not None and len(events):
        names = getattr(mne_object, "event_id", {}) or {}
        return events, {int(value): str(key) for key, value in names.items()}
    try:
        return mne.find_events(mne_object, shortest_event=1, verbose="ERROR"), {}
    except ValueError:
        # A recording without a stimulus channel has no embedded markers.
        return (), {}


def _events_from_mne_object(mne_object: Any) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    events, descriptions = reviewed_recording_events(mne_object)
    for event in events:
        value = int(event[2])
        description = descriptions.get(value, str(value))
        code = event_code_from_description(description, fallback=str(value))
        _increment_event_row(rows, code, description)
    return rows


def _increment_event_row(
    rows: dict[str, dict[str, Any]],
    code: str,
    description: str,
) -> None:
    if not code:
        return
    row = rows.setdefault(
        code,
        {"count": 0, "description": description or code},
    )
    row["count"] += 1


def event_code_from_description(description: str, *, fallback: str = "") -> str:
    text = str(description or "").strip()
    number = decimal_event_code(text)
    if number is not None:
        return str(number)
    fallback_text = str(fallback or "").strip()
    if text:
        return text
    return fallback_text


def _looks_like_coded_marker(text: str) -> bool:
    return bool(_NUMBER_RE.fullmatch(str(text or "").strip()))


def _semantic_for_event(stats: dict[str, Any]) -> dict[str, str]:
    format_semantic = gdf_event_semantic(
        str(stats.get("code") or ""),
        set(stats.get("suffixes") or set()),
    )
    if format_semantic is not None:
        return format_semantic
    descriptions = [str(item) for item in stats.get("descriptions", set())]
    if _description_has_any(descriptions, ("artifact", "artefact", "reject", "bad")):
        return {
            "bucket": "not_used",
            "use_as": "Exclude bad trials",
            "reason": "Rejected / artifact trial",
            "evidence": "Artifact text",
        }
    if _description_has_any(
        descriptions,
        ("boundary", "edge", "new segment", "sync", "system"),
    ):
        return {
            "bucket": "not_used",
            "use_as": "Ignore",
            "reason": "System / boundary marker",
            "evidence": "Boundary/system text",
        }
    if _description_has_any(descriptions, ("response", "button", "keypress")):
        return {
            "bucket": "not_used",
            "use_as": "Response",
            "reason": "Response marker",
            "evidence": "Response text",
        }
    if _description_has_any(descriptions, ("comment", "note")):
        return {
            "bucket": "not_used",
            "use_as": "Ignore",
            "reason": "Comment marker",
            "evidence": "Comment text",
        }
    if _description_has_any(descriptions, ("trial start", "starttrial", "start trial")):
        return {
            "bucket": "not_used",
            "use_as": "Trial timing",
            "reason": "Trial start marker",
            "evidence": "Trial-start text",
        }
    class_name = _class_like_description(descriptions)
    if class_name:
        return {
            "bucket": "candidate",
            "use_as": "Class label",
            "evidence": "Class-like text",
            "class_name": class_name,
        }
    return {
        "bucket": "not_used",
        "use_as": "Review",
        "reason": "Event role needs review",
        "evidence": "Needs review",
    }


def _apply_count_pattern_evidence(
    aggregates: dict[str, dict[str, Any]],
    semantics_by_code: dict[str, dict[str, str]],
    file_names: list[str],
) -> None:
    pattern = _repeated_event_group_pattern(
        aggregates,
        semantics_by_code,
        file_names,
    )
    if not pattern:
        return

    evidence = "Repeated count"
    if pattern.get("timing_code"):
        evidence += " + timing"
    for code in pattern["candidate_codes"]:
        semantic = semantics_by_code.get(code)
        if not semantic or semantic.get("bucket") == "candidate":
            continue
        semantic.pop("reason", None)
        semantic.update(
            {
                "bucket": "candidate",
                "use_as": "Class label",
                "evidence": evidence,
            }
        )

    timing_code = str(pattern.get("timing_code") or "").strip()
    semantic = semantics_by_code.get(timing_code)
    if semantic and semantic.get("use_as") == "Review":
        semantic.update(
            {
                "bucket": "not_used",
                "use_as": "Trial timing",
                "reason": "Count matches candidate label group",
                "evidence": "Matches class total",
            }
        )


def _repeated_event_group_pattern(
    aggregates: dict[str, dict[str, Any]],
    semantics_by_code: dict[str, dict[str, str]],
    file_names: list[str],
) -> dict[str, Any]:
    total_files = len(file_names)
    if total_files <= 0:
        return {}

    groups: dict[int, list[str]] = {}
    for code, stats in aggregates.items():
        semantic = semantics_by_code.get(code, {})
        if not _eligible_for_count_pattern(stats, semantic, total_files):
            continue
        nonzero_count = _stable_nonzero_count(stats)
        if nonzero_count:
            groups.setdefault(nonzero_count, []).append(code)

    candidates = [
        (count, sorted(codes, key=event_code_sort_key))
        for count, codes in groups.items()
        if _PATTERN_MIN_LABEL_CODES <= len(codes) <= _PATTERN_MAX_LABEL_CODES
    ]
    if not candidates:
        return {}

    candidate_count, candidate_codes = max(
        candidates,
        key=lambda item: (len(item[1]), item[0]),
    )
    timing_code = _timing_code_for_candidate_group(
        aggregates,
        candidate_codes,
        file_names,
    )
    return {
        "candidate_codes": candidate_codes,
        "candidate_count": candidate_count,
        "timing_code": timing_code,
    }


def _eligible_for_count_pattern(
    stats: dict[str, Any],
    semantic: dict[str, str],
    total_files: int,
) -> bool:
    if semantic.get("bucket") == "candidate":
        return False
    if semantic.get("use_as") != "Review":
        return False
    stable_count = _stable_nonzero_count(stats)
    if stable_count < _PATTERN_MIN_COUNT_PER_FILE:
        return False
    present_files = len(stats.get("file_counts", {}) or {})
    return present_files >= max(total_files - 1, 1)


def _stable_nonzero_count(stats: dict[str, Any]) -> int:
    counts = [
        int(value)
        for value in (stats.get("file_counts", {}) or {}).values()
        if isinstance(value, int) and value > 0
    ]
    if not counts or len(set(counts)) != 1:
        return 0
    return counts[0]


def _timing_code_for_candidate_group(
    aggregates: dict[str, dict[str, Any]],
    candidate_codes: list[str],
    file_names: list[str],
) -> str:
    expected_counts = {
        file_name: sum(
            int(
                (aggregates.get(code, {}).get("file_counts", {}) or {}).get(
                    file_name,
                    0,
                )
            )
            for code in candidate_codes
        )
        for file_name in file_names
    }
    if not any(expected_counts.values()):
        return ""
    for code, stats in sorted(
        aggregates.items(),
        key=lambda item: _event_sort_key(item[1]),
    ):
        if code in candidate_codes:
            continue
        file_counts = stats.get("file_counts", {}) or {}
        if all(
            int(file_counts.get(file_name, 0)) == expected
            for file_name, expected in expected_counts.items()
        ):
            return code
    return ""


def _preview_row(
    stats: dict[str, Any],
    semantic: dict[str, str],
    file_identities: list[str],
    *,
    display_names: dict[str, str],
) -> dict[str, Any]:
    file_counts = {
        str(key): int(value)
        for key, value in sorted(
            stats["file_counts"].items(),
            key=lambda item: item[0].casefold(),
        )
    }
    present_files = len(file_counts)
    total_files = len(file_identities)
    missing_file_paths = [
        identity for identity in file_identities if identity not in file_counts
    ]
    missing_files = [
        display_names.get(identity, identity) for identity in missing_file_paths
    ]
    row: dict[str, Any] = {
        "event_code": str(stats["code"]),
        "code": str(stats["code"]),
        "use_as": semantic["use_as"],
        "event_count": int(stats["total_count"]),
        "coverage": f"{present_files}/{total_files} files",
        "present_files": present_files,
        "total_files": total_files,
        "missing_files": missing_files,
        "missing_file_paths": missing_file_paths,
        "file_counts": file_counts,
        "evidence": _evidence_text(semantic["evidence"], file_counts, missing_files),
    }
    if semantic.get("reason"):
        row["reason"] = semantic["reason"]
    if semantic.get("class_name"):
        row["class_name"] = semantic["class_name"]
    return row


def _evidence_text(
    base: str,
    file_counts: dict[str, int],
    missing_files: list[str],
) -> str:
    details: list[str] = []
    counts = list(file_counts.values())
    if len(counts) > 1 and len(set(counts)) == 1:
        details.append("same count/file")
    elif len(counts) > 1:
        details.append("count varies/file")
    if missing_files:
        details.append("missing " + ", ".join(missing_files))
    return "; ".join([base, *details])


def _names_reliable(candidate_rows: list[dict[str, Any]]) -> bool:
    if not candidate_rows:
        return False
    return all(str(row.get("class_name") or "").strip() for row in candidate_rows)


def _pattern_status(
    candidate_rows: list[dict[str, Any]],
    not_used_rows: list[dict[str, Any]],
) -> str:
    if candidate_rows:
        return "Suggested label events found"
    if not_used_rows:
        return "Internal events found; choose labels"
    return "No internal events detected"


def _file_mapping_keys(mappings: Iterable[str]) -> dict[str, str | None]:
    """Index full paths only. Conflicting spellings still require an exact key."""
    keys: dict[str, str | None] = {}
    for key in mappings:
        if key != path_basename(key):
            identity = normalized_path_identity(key)
            keys[identity] = None if identity in keys else key
    return keys


def resolve_run_event_mappings(
    selected_files: list[str],
    mappings: dict[str, dict[str, str]],
    *,
    metadata: Iterable[FileMetadataResolution] = (),
    carrier_targets: dict[str, str] | None = None,
    label_carriers: Iterable[str] = (),
) -> dict[str, dict[str, str]]:
    """Resolve reviewed meanings with the same identities in preview and apply.

    Exact recording paths precede unique basenames, paired carriers, and unique
    run aliases. A basename or run shared by recordings is never an identity.
    """
    path_keys = _file_mapping_keys(mappings)

    def key_for(path: str) -> str:
        if path in mappings:
            return path
        return path_keys.get(normalized_path_identity(path)) or path

    names = Counter(path_basename(path).casefold() for path in selected_files)
    carrier_names = Counter(path_basename(path).casefold() for path in label_carriers)
    runs = _run_tokens_for_files(selected_files, metadata)
    run_counts = Counter(runs.values())
    result: dict[str, dict[str, str]] = {}
    for path in selected_files:
        keys = [key_for(path)]
        name = path_basename(path)
        if names[name.casefold()] == 1:
            keys.append(name)
        carrier = (carrier_targets or {}).get(path, "")
        if carrier:
            keys.append(key_for(carrier))
            carrier_name = path_basename(carrier)
            if carrier_names[carrier_name.casefold()] == 1:
                keys.append(carrier_name)
        run = runs[path]
        if run and run_counts[run] == 1:
            keys.extend([run, f"run-{run}"])
        mapping = next((mappings[key] for key in keys if key in mappings), {})
        result[path] = nonblank_class_map(mapping)
    return result


def _run_tokens_for_files(
    selected_files: list[str], metadata: Iterable[FileMetadataResolution]
) -> dict[str, str]:
    runs_by_identity = {
        normalized_path_identity(item.file): str(item.run.value or "").strip()
        for item in metadata
    }
    return {
        path: runs_by_identity.get(normalized_path_identity(path))
        or _run_token_for_file(path)
        for path in selected_files
    }


def _run_token_for_file(path: str) -> str:
    stem = Path(path).stem
    match = re.search(r"R(\d+)(?:[_-]|$)", stem, re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"(?:^|[_-])run-?(\d+)(?:[_-]|$)", stem, re.IGNORECASE)
    if match:
        return match.group(1)
    return ""


def _class_like_description(descriptions: Iterable[str]) -> str:
    for description in sorted(descriptions, key=str.casefold):
        text = " ".join(str(description).strip().split())
        if not text or text.isdigit() or _looks_like_coded_marker(text):
            continue
        normalized = text.casefold()
        if any(token in normalized for token in _CLASS_LIKE_TOKENS):
            return text
    return ""


def _description_has_any(descriptions: Iterable[str], tokens: Iterable[str]) -> bool:
    token_tuple = tuple(token.casefold() for token in tokens)
    return any(
        any(token in str(description).casefold() for token in token_tuple)
        for description in descriptions
    )


def _has_internal_event_extension(path: str) -> bool:
    lower = str(path).lower()
    return lower.endswith(INTERNAL_EVENT_EXTENSIONS)


def _file_suffix(path: str) -> str:
    lower = str(path).lower()
    if lower.endswith(".fif.gz"):
        return ".fif.gz"
    return Path(lower).suffix


def _event_sort_key(item: dict[str, Any]) -> tuple[int, int | str]:
    code = str(item.get("code") or item.get("event_code") or "").strip()
    return event_code_sort_key(code)


def _scan_warning(file_path: str, exc: Exception) -> str:
    return (
        "Could not inspect internal EEG events for "
        f"{Path(file_path).name}: {type(exc).__name__}: {exc}"
    )


def _collect_event_counts(
    event_files: list[str],
    file_identities: list[str],
    resource_reader: AdmittedResourceReader | None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    aggregates: dict[str, dict[str, Any]] = {}
    scan_warnings: list[str] = []
    for file_path, file_identity in zip(event_files, file_identities, strict=True):
        try:
            guard = (
                resource_reader.guard(
                    [file_path],
                    purpose="embedded EEG event preview",
                )
                if resource_reader is not None
                else contextlib.nullcontext()
            )
            with guard:
                payload = _read_internal_events_for_file(file_path)
        except PreconditionError:
            raise
        except Exception as exc:  # pragma: no cover - covered through caller payload
            scan_warnings.append(_scan_warning(file_path, exc))
            continue

        # Only the reader creates this mapping. Event names are data, even
        # when they happen to match a preview diagnostic key.
        for code, row in payload["events"].items():
            stats = aggregates.setdefault(
                code,
                {
                    "code": code,
                    "total_count": 0,
                    "file_counts": {},
                    "descriptions": set(),
                    "suffixes": set(),
                },
            )
            count = int(row["count"])
            stats["total_count"] += count
            stats["file_counts"][file_identity] = (
                int(stats["file_counts"].get(file_identity, 0)) + count
            )
            description = str(row.get("description") or "").strip()
            if description:
                stats["descriptions"].add(description)
            stats["suffixes"].add(_file_suffix(file_path))

    return aggregates, scan_warnings
