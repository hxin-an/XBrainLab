"""Match BIDS tables and JSON metadata within an already bounded inventory."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from .path_identity import absolute_path_value


def is_bids_events_json_sidecar(path: Path) -> bool:
    """Return whether a path is named like a BIDS events JSON sidecar."""
    name = path.name.lower()
    return name == "events.json" or name.endswith("_events.json")


def _is_bids_eeg_json_sidecar(path: Path) -> bool:
    name = path.name.casefold()
    return name == "eeg.json" or name.endswith("_eeg.json")


def filename_entities(name: str) -> dict[str, str]:
    stem = name
    lowered = stem.casefold()
    for extension in (
        ".fif.gz",
        ".json",
        ".tsv",
        ".fif",
        ".set",
        ".edf",
        ".bdf",
        ".cnt",
        ".vhdr",
        ".eeg",
    ):
        if lowered.endswith(extension):
            stem = stem[: -len(extension)]
            break
    if stem.casefold().endswith("_eeg"):
        stem = stem[: -len("_eeg")]
    result: dict[str, str] = {}
    for part in stem.split("_"):
        if "-" not in part:
            continue
        key, value = part.split("-", 1)
        if key and value:
            result[key.casefold()] = value
    return result


JsonSidecarIndex = dict[str, list[tuple[Path, dict[str, str]]]]


def index_json(paths: Iterable[Path], *, eeg: bool = False) -> JsonSidecarIndex:
    """Group an already bounded inventory once per selection, never across scans."""
    result: JsonSidecarIndex = {}
    is_sidecar = _is_bids_eeg_json_sidecar if eeg else is_bids_events_json_sidecar
    for path in paths:
        if not is_sidecar(path):
            continue
        result.setdefault(absolute_path_value(path.parent), []).append(
            (path, filename_entities(path.name))
        )
    for entries in result.values():
        entries.sort(
            key=lambda row: (len(row[1]) if eeg else 0, row[0].name.casefold())
        )
    return result


def matching_sidecars(
    path: Path, directories: Iterable[Path], index: JsonSidecarIndex
) -> Iterator[Path]:
    """Match entities within each level, in the caller's inheritance order."""
    entities = filename_entities(path.name)
    for key in dict.fromkeys(map(absolute_path_value, directories)):
        for candidate, required in index.get(key, []):
            if required.items() <= entities.items():
                yield candidate


def indexed_events_json_by_carrier(
    root: Path, carriers: list[str], sidecars: list[str]
) -> dict[str, tuple[str, ...]]:
    root_key = absolute_path_value(root)
    index = index_json(map(Path, sidecars))
    result = {}
    for carrier in carriers:
        path = Path(carrier)
        directories = _bids_inheritance_directories(path.parent, root_key)
        matches = matching_sidecars(path, directories or [], index)
        result[carrier] = tuple(map(str, dict.fromkeys(matches)))
    return result


def bids_eeg_json_resources_by_recording(
    bids: dict[str, Any],
    selected_eeg_files: Iterable[str],
) -> dict[str, tuple[str, ...]]:
    """Return indexed inherited EEG JSON sidecars for selected recordings.

    The index has already bounded discovery to the selected BIDS root.  This
    function only matches that retained catalog against BIDS inheritance and
    does not walk directories or discover new paths during preview.
    """
    root_text = str(bids.get("root") or "").strip()
    if not root_text:
        return {}
    root = Path(root_text)
    root_key = absolute_path_value(root)
    available_by_directory = index_json(
        (Path(str(item)) for item in bids.get("json_sidecar_files", []) or []), eeg=True
    )
    result: dict[str, tuple[str, ...]] = {}
    for eeg_file in selected_eeg_files:
        recording = Path(eeg_file)
        if not recording.is_relative_to(root):
            continue
        directories = _bids_inheritance_directories(recording.parent, root_key)
        if directories is None:
            continue
        # The index groups each sidecar under exactly one directory.
        # Apply broader levels first, retaining same-level duplicates.
        matches = matching_sidecars(
            recording, reversed(directories), available_by_directory
        )
        result[str(recording)] = tuple(map(str, matches))
    return result


def _bids_inheritance_directories(
    local_directory: Path,
    root_key: str,
) -> list[Path] | None:
    """Return retained ancestor paths without reopening or resolving them."""
    directories: list[Path] = []
    directory = local_directory
    while True:
        directories.append(directory)
        if absolute_path_value(directory) == root_key:
            return directories
        parent = directory.parent
        if parent == directory:
            return None
        directory = parent


_Tables = dict[str, list[tuple[str, str, dict[str, str]]]]


def inherited_tables(
    path: Path, root: Path, tables: _Tables
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Bind nearest whole TSVs and reject ambiguity at any applicable level."""
    entities = filename_entities(path.name)
    selected: dict[str, str] = {}
    issues: dict[str, list[str]] = {"events.tsv": [], "channels.tsv": []}
    for directory in path.parents:
        matches: dict[str, list[str]] = {}
        for kind, text, required in tables.get(str(directory), []):
            if required.items() <= entities.items():
                matches.setdefault(kind, []).append(text)
        for kind, paths in matches.items():
            if len(paths) > 1:
                issues[kind].append(
                    f"BIDS {kind} inheritance is ambiguous for {path.name}: "
                    + ", ".join(str(Path(item).relative_to(root)) for item in paths)
                    + ". Keep one applicable file per directory level."
                )
            else:
                selected.setdefault(kind, paths[0])
        if directory == root:
            break
    for kind, conflicts in issues.items():
        if conflicts:
            selected.pop(kind, None)
    return selected, issues


def is_projected_bids_eeg_resource(path: Path, root: Path) -> bool:
    """Keep raw EEG resources and their inherited EEG/events JSON sidecars."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    if len(parts) < 2 or not parts[0].startswith("sub-"):
        return False
    directories = parts[:-1]
    if "eeg" in directories:
        return True
    if any(datatype in directories for datatype in ("beh", "ieeg", "meg")):
        return False
    name = path.name.casefold()
    return name.rsplit("_", 1)[-1] in {
        "events.tsv",
        "channels.tsv",
        "electrodes.tsv",
        "events.json",
        "eeg.json",
        "coordsystem.json",
    }
