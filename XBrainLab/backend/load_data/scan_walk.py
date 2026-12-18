"""Bounded, substitution-aware filesystem traversal for EEG and BIDS discovery."""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field as dc_field
from pathlib import Path
from typing import Any

from XBrainLab.backend.application.owned_work import owned_work_checkpoint
from XBrainLab.backend.utils.filesystem_identity import filesystem_change_time_ns

from .path_identity import absolute_path_value

BIDS_METADATA_READ_BUDGET_BYTES = 1_048_576
_BIDS_DATATYPES = {"eeg", "ieeg", "meg", "beh"}
_MAX_SCAN_DEPTH = 8
_MAX_SCAN_FILES = 5000
_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT = getattr(
    stat,
    "FILE_ATTRIBUTE_REPARSE_POINT",
    0x0400,
)


@dataclass
class _ScanBudget:
    """Shared limits for one bounded filesystem scan."""

    max_depth: int = _MAX_SCAN_DEPTH
    max_files: int = _MAX_SCAN_FILES
    max_entries: int = _MAX_SCAN_FILES
    files_collected: int = 0
    entries_visited: int = 0
    metadata_candidate_bytes: int = 0
    metadata_budget_exhausted: bool = False
    warnings: list[str] = dc_field(default_factory=list)
    _warning_keys: set[str] = dc_field(default_factory=set)
    _counted_files: set[str] = dc_field(default_factory=set)
    _counted_metadata_files: set[str] = dc_field(default_factory=set)
    _directory_cache: dict[str, tuple[Path, ...]] = dc_field(default_factory=dict)
    _directory_identities: dict[str, tuple[int, ...]] = dc_field(default_factory=dict)

    @property
    def traversed_directories(self) -> tuple[str, ...]:
        """Return directory identities already visited by this bounded walk."""
        return tuple(sorted(self._directory_cache))

    def directory_memberships(self) -> dict[str, frozenset[str]]:
        """Keep names from the actual discovery pass for later freshness checks."""
        return {
            directory: frozenset(entry.name for entry in entries)
            for directory, entries in self._directory_cache.items()
        }

    @property
    def traversal_complete(self) -> bool:
        """Return whether file, entry, and depth bounds retained the full tree."""
        return not any(
            key in {"file-limit", "entry-limit"} or key.startswith("depth:")
            for key in self._warning_keys
        )

    def warn_once(self, key: str, message: str) -> None:
        if key in self._warning_keys:
            return
        self._warning_keys.add(key)
        self.warnings.append(message)

    def claim_file(self, path: Path) -> bool:
        """Count one unique file against the shared discovery budget."""
        resolved = absolute_path_value(path)
        if resolved in self._counted_files:
            return True
        if self.files_collected >= self.max_files:
            self.warn_once(
                "file-limit",
                (
                    "Shared source scan budget stopped after "
                    f"{self.max_files} files. Choose a narrower source or label "
                    "folder if expected files are missing."
                ),
            )
            return False
        self._counted_files.add(resolved)
        self.files_collected += 1
        return True

    def admitted_children(
        self, path: Path, *, scan_root: Path, report_progress: bool = False
    ) -> Iterator[Path]:
        """Check each child at use time, keeping early exits and scan limits intact."""
        for item in self.directory_entries(path):
            if report_progress:
                owned_work_checkpoint(
                    "Discovering source files", completed=self.entries_visited
                )
            admitted = _admit_discovered_child(item, scan_root=scan_root, budget=self)
            if admitted is not None:
                yield admitted

    def directory_entries(self, path: Path) -> list[Path]:
        """Return a sorted, bounded slice of one directory iterator."""
        cache_key = absolute_path_value(path)
        if not self.retains_directory_identity(path):
            return []
        cached = self._directory_cache.get(cache_key)
        if cached is not None:
            return list(cached)
        remaining = self.max_entries - self.entries_visited
        if remaining <= 0:
            self._warn_entry_limit()
            return []
        entries: list[Path] = []
        iterator: Any | None = None
        try:
            iterator = path.iterdir()
            while len(entries) < remaining:
                try:
                    entries.append(next(iterator))
                except StopIteration:
                    break
                self.entries_visited += 1
        except OSError as exc:
            self.warn_once(
                f"directory:{path}",
                f"Source scan could not inspect directory {path}: {exc}.",
            )
            self._directory_cache[cache_key] = ()
            return []
        finally:
            if iterator is not None:
                with contextlib.suppress(Exception):
                    close = getattr(iterator, "close", None)
                    if callable(close):
                        close()
        if self.entries_visited >= self.max_entries:
            self._warn_entry_limit()
        sorted_entries = tuple(sorted(entries, key=lambda value: value.name.lower()))
        self._directory_cache[cache_key] = sorted_entries
        return list(sorted_entries)

    def retains_directory_identity(self, path: Path) -> bool:
        """Retain one directory identity so children need no repeated realpath."""
        key = absolute_path_value(path)
        try:
            status = path.lstat()
            observed = (
                _filesystem_entry_identity(path, status)
                if stat.S_ISDIR(status.st_mode)
                else None
            )
        except OSError:
            observed = None
        if observed is None:
            self.warn_once(
                f"directory-identity:{path}",
                f"Source scan could not retain directory identity: {path}.",
            )
            return False
        retained = self._directory_identities.setdefault(key, observed)
        if retained == observed:
            return True
        self.warn_once(
            f"directory-identity-changed:{path}",
            f"Source scan stopped because directory identity changed: {path}.",
        )
        return False

    def retained_directory_identity_is_current(self, path: Path) -> bool:
        """Recheck a retained directory without silently retaining a new one."""
        key = absolute_path_value(path)
        retained = self._directory_identities.get(key)
        if retained is None:
            return False
        try:
            status = path.lstat()
            return retained == _filesystem_entry_identity(path, status)
        except OSError:
            return False

    def revalidate_traversed_directories(self) -> tuple[str, ...]:
        """Return every enumerated directory whose retained contents changed."""
        changed: list[str] = []
        for path_text in self.traversed_directories:
            path = Path(path_text)
            if self.retained_directory_identity_is_current(path):
                continue
            changed.append(path_text)
            self.warn_once(
                f"directory-identity-changed:{path_text}",
                (
                    "Source scan stopped because directory contents changed while "
                    f"the BIDS index was being built: {path_text}."
                ),
            )
        return tuple(changed)

    def observe_metadata_file(self, path: Path) -> int:
        """Account metadata size by stat without opening its payload."""
        resolved = str(path.resolve(strict=False))
        if resolved in self._counted_metadata_files:
            try:
                return max(int(path.stat().st_size), 0)
            except OSError:
                return 0
        self._counted_metadata_files.add(resolved)
        try:
            file_bytes = max(int(path.stat().st_size), 0)
        except OSError:
            file_bytes = 0
        self.metadata_candidate_bytes += file_bytes
        if self.metadata_candidate_bytes > BIDS_METADATA_READ_BUDGET_BYTES:
            self.metadata_budget_exhausted = True
            self.warn_once(
                "metadata-byte-budget",
                (
                    "The shared BIDS metadata byte budget of "
                    f"{BIDS_METADATA_READ_BUDGET_BYTES} bytes was exceeded "
                    "while identifying dataset_description.json paths. Metadata "
                    "payloads were not read during discovery."
                ),
            )
        return file_bytes

    def metadata_discovery_diagnostics(self) -> dict[str, Any]:
        return {
            "budget_bytes": BIDS_METADATA_READ_BUDGET_BYTES,
            "candidate_bytes": self.metadata_candidate_bytes,
            "bytes_read": 0,
            "budget_exhausted": self.metadata_budget_exhausted,
        }

    def _warn_entry_limit(self) -> None:
        self.warn_once(
            "entry-limit",
            (
                "Shared source scan budget stopped after inspecting "
                f"{self.max_entries} directory entries. Choose a narrower source "
                "or label folder if expected files are missing."
            ),
        )


def _path_substitution_kind(
    path: Path,
    *,
    status: os.stat_result | None = None,
) -> str | None:
    """Return the unsafe link-like kind without requiring Python 3.12 APIs."""
    if status is None:
        try:
            status = path.lstat()
        except OSError:
            return "uninspectable filesystem entry"
    if stat.S_ISLNK(status.st_mode):
        return "symbolic link"
    file_attributes = int(getattr(status, "st_file_attributes", 0) or 0)
    if (
        stat.S_ISDIR(status.st_mode)
        and file_attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return "directory junction or reparse point"
    return None


def _path_entry_exists(path: Path) -> bool:
    try:
        path.lstat()
    except OSError:
        return False
    return True


def _warn_skipped_substitution(
    path: Path,
    kind: str,
    budget: _ScanBudget,
) -> None:
    if kind == "symbolic link":
        message = f"Skipped symbolic link during source scan: {path}."
    elif kind == "directory junction or reparse point":
        message = (
            f"Skipped directory junction or reparse point during source scan: {path}."
        )
    else:
        message = (
            "Skipped path that could not be safely inspected for filesystem "
            f"substitutions during source scan: {path}."
        )
    budget.warn_once(f"substitution:{path}", message)


def _admit_discovered_child(
    path: Path,
    *,
    scan_root: Path,
    budget: _ScanBudget,
) -> Path | None:
    """Resolve one enumerated child only when it remains inside the scan root."""
    try:
        path.relative_to(scan_root)
    except ValueError:
        budget.warn_once(
            f"enumerated-outside-root:{path}",
            (
                "Skipped path outside the selected source root after directory "
                f"enumeration: {path}."
            ),
        )
        return None

    if not budget.retains_directory_identity(path.parent):
        return None

    try:
        initial_status = path.lstat()
    except OSError:
        initial_status = None
    substitution_kind = _path_substitution_kind(path, status=initial_status)
    if substitution_kind is not None:
        _warn_skipped_substitution(path, substitution_kind, budget)
        return None

    resolved = Path(os.path.abspath(os.fspath(path)))
    try:
        resolved.relative_to(scan_root)
    except ValueError:
        budget.warn_once(
            f"resolved-outside-root:{path}",
            (f"Skipped path that resolved outside the selected source root: {path}."),
        )
        return None

    try:
        retained_status = path.lstat()
    except OSError:
        retained_status = None
    if (
        not budget.retained_directory_identity_is_current(path.parent)
        or initial_status is None
        or retained_status is None
        or _entry_key(initial_status) != _entry_key(retained_status)
    ):
        substitution_kind = "uninspectable filesystem entry"
    else:
        substitution_kind = _path_substitution_kind(path, status=retained_status)
    if substitution_kind is not None:
        _warn_skipped_substitution(path, substitution_kind, budget)
        return None
    return resolved


def _entry_key(status: os.stat_result) -> tuple[int, ...]:
    return (
        int(status.st_dev),
        int(status.st_ino),
        int(status.st_mode),
        int(getattr(status, "st_file_attributes", 0) or 0),
    )


def _filesystem_entry_identity(path: Path, status: os.stat_result) -> tuple[int, ...]:
    """Capture substitution and entry-set signals before directory enumeration."""
    return (
        *_entry_key(status),
        int(status.st_size),
        _stat_time_ns(status, nanoseconds="st_mtime_ns", seconds="st_mtime"),
        filesystem_change_time_ns(path, status),
    )


def _stat_time_ns(
    status: os.stat_result,
    *,
    nanoseconds: str,
    seconds: str,
) -> int:
    value = getattr(status, nanoseconds, None)
    if value is not None:
        return int(value)
    return int(float(getattr(status, seconds)) * 1_000_000_000)


def _candidate_files(
    path: Path,
    *,
    budget: _ScanBudget,
    skipped_bids_roots: list[Path] | None = None,
    scan_root: Path | None = None,
) -> list[Path]:
    if scan_root is None:
        scan_root = (path.parent if path.is_file() else path).resolve(strict=True)
    files: list[Path] = []
    _walk_source_tree(
        path, scan_root, budget, files=files, nested_roots=skipped_bids_roots
    )
    return files


def _walk_source_tree(
    path: Path,
    scan_root: Path,
    budget: _ScanBudget,
    *,
    files: list[Path] | None,
    nested_roots: list[Path] | None,
    depth: int = 0,
) -> None:
    """Collect files and/or topmost BIDS roots under the same traversal limits.

    Resolving a container only collects roots, without claiming its files.
    Label sources collect files even inside nested datasets.
    """
    if files is not None and path.is_file():
        substitution_kind = _path_substitution_kind(path)
        if substitution_kind is not None:
            _warn_skipped_substitution(path, substitution_kind, budget)
        elif budget.claim_file(path):
            files.append(path.resolve())
        return
    if depth >= budget.max_depth:
        budget.warn_once(
            f"depth:{path}",
            "Source scan skipped folders deeper than "
            f"{budget.max_depth} levels: {path}.",
        )
        return
    owned_work_checkpoint(
        "Discovering source files"
        if files is not None
        else "Resolving nested BIDS root",
        completed=budget.entries_visited,
    )
    for child in budget.admitted_children(
        path, scan_root=scan_root, report_progress=files is not None
    ):
        if files is not None and child.is_file():
            if not budget.claim_file(child):
                break
            files.append(child)
            continue
        if not child.is_dir():
            continue
        if (
            nested_roots is not None
            and _provisional_bids_root(child, budget, scan_root=scan_root)[0]
        ):
            nested_roots.append(child)
            continue
        _walk_source_tree(
            child,
            scan_root,
            budget,
            files=files,
            nested_roots=nested_roots,
            depth=depth + 1,
        )


def _provisional_bids_root(
    path: Path,
    budget: _ScanBudget,
    *,
    scan_root: Path | None = None,
) -> tuple[bool, str]:
    """Identify a possible BIDS root using stat and directory structure only."""
    if not path.is_dir():
        return False, "The selected BIDS source is not a folder."
    containment_root = scan_root or path.resolve(strict=True)
    description_path = path / "dataset_description.json"
    try:
        description_path.lstat()
    except FileNotFoundError:
        return (
            False,
            "dataset_description.json is missing from the selected BIDS root.",
        )
    except OSError:
        pass
    admitted_description = _admit_discovered_child(
        description_path,
        scan_root=containment_root,
        budget=budget,
    )
    if admitted_description is None or not admitted_description.is_file():
        return (
            False,
            "dataset_description.json is not safely contained in the selected "
            "BIDS root.",
        )
    description_path = admitted_description
    description_bytes = budget.observe_metadata_file(description_path)
    if description_bytes > BIDS_METADATA_READ_BUDGET_BYTES:
        return False, (
            "dataset_description.json exceeds the bounded discovery limit of "
            f"{BIDS_METADATA_READ_BUDGET_BYTES} bytes (the shared BIDS "
            "metadata byte budget)."
        )
    if not _has_bids_subject_structure_on_disk(
        path,
        budget,
        scan_root=containment_root,
    ):
        return (
            False,
            "No BIDS subject/datatype structure was found under the selected root.",
        )
    return True, ""


def _has_bids_subject_structure_on_disk(
    path: Path,
    budget: _ScanBudget,
    *,
    scan_root: Path,
) -> bool:
    def has_datatype(parent: Path) -> bool:
        return any(
            child.is_dir() and child.name in _BIDS_DATATYPES
            for child in budget.admitted_children(parent, scan_root=scan_root)
        )

    for subject in budget.admitted_children(path, scan_root=scan_root):
        if not subject.is_dir() or not subject.name.startswith("sub-"):
            continue
        if has_datatype(subject):
            return True
        for session in budget.admitted_children(subject, scan_root=scan_root):
            if session.is_dir() and has_datatype(session):
                return True
    return False


def _has_bids_subject_structure(path: Path, files: list[Path]) -> bool:
    if not path.is_dir():
        return False
    root = path.resolve()
    for file_path in files:
        try:
            parts = file_path.relative_to(root).parts
        except ValueError:
            continue
        for index, part in enumerate(parts):
            if part.startswith("sub-"):
                if _BIDS_DATATYPES.intersection(parts[index + 1 :]):
                    return True
                break
    return False


def _nearby_label_candidates_for_file(
    source_path: Path,
    budget: _ScanBudget,
) -> list[Path]:
    candidates: dict[str, Path] = {}
    scan_root = source_path.parent.resolve(strict=True)

    def claim(path: Path) -> None:
        if budget.claim_file(path):
            candidates.setdefault(str(path), path)

    for admitted_item in budget.admitted_children(scan_root, scan_root=scan_root):
        if admitted_item.is_file():
            claim(admitted_item)
            continue
        if not admitted_item.is_dir():
            continue
        if admitted_item.name.lower() not in {"label", "labels", "event", "events"}:
            continue
        for child in budget.admitted_children(admitted_item, scan_root=scan_root):
            if child.is_file():
                claim(child)
    return list(candidates.values())
