"""Bounded admission and materialization for BIDS events JSON sidecars."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.utils.filesystem_identity import (
    FilesystemIdentityError,
    StableDirectoryIdentity,
    retain_directory_identity,
)

from . import scan_walk
from .bids_inheritance import (
    bids_eeg_json_resources_by_recording,
    filename_entities,
    index_json,
    is_bids_events_json_sidecar,
    matching_sidecars,
)
from .parsed_cache import default_parsed_content_cache
from .path_identity import absolute_path_value, resolved_path_value

if TYPE_CHECKING:
    from XBrainLab.backend.application.resource_guard import ResourcePreflightResult


__all__ = [
    "BIDS_EVENTS_JSON_READ_BUDGET_BYTES",
    "BidsEventsJsonReadBudget",
    "BidsEventsJsonReader",
    "bids_eeg_json_resources_by_recording",
    "bids_events_json_candidates",
    "bids_events_json_resource_paths",
    "bids_events_json_resources_by_carrier",
    "is_bids_events_file",
    "is_bids_events_json_sidecar",
    "is_bids_events_name",
]


BIDS_EVENTS_JSON_READ_BUDGET_BYTES = 1_048_576


def is_bids_events_file(path: Path) -> bool:
    """Return whether a path is a BIDS-style events TSV carrier."""
    return is_bids_events_name(path.name.lower())


def is_bids_events_name(name: str) -> bool:
    """Match exact names for BIDS timing. Discovery also probes lowercase names."""
    return name == "events.tsv" or name.endswith("_events.tsv")


def bids_events_json_candidates(
    path: Path,
    *,
    indexed_sidecars: Iterable[Path] | None = None,
) -> list[Path]:
    """Match applicable existing sidecars in local-to-dataset-root order."""
    if not is_bids_events_file(path):
        return []
    directories, _ = _bids_inheritance_scope(path)
    if indexed_sidecars is not None:
        matches = matching_sidecars(path, directories, index_json(indexed_sidecars))
        return list(dict.fromkeys(matches))
    return _bids_events_json_candidates_in_directories(
        path, directories, scan_budget=scan_walk._ScanBudget()
    )


def _bids_events_json_candidates_in_directories(
    path: Path,
    directories: Iterable[Path],
    *,
    scan_budget: scan_walk._ScanBudget,
) -> list[Path]:
    entities = filename_entities(path.name)
    candidates: list[Path] = []
    for directory in directories:
        entries = scan_budget.directory_entries(directory)
        for candidate in sorted(entries, key=lambda item: item.name.casefold()):
            if not is_bids_events_json_sidecar(candidate):
                continue
            required = filename_entities(candidate.name)
            if (
                required.items() <= entities.items()
                and _regular_sidecar(candidate)
                and candidate not in candidates
            ):
                candidates.append(candidate)
    scan_budget.revalidate_traversed_directories()
    if scan_budget.warnings:
        raise _resource_error(
            code="events_json_discovery_incomplete",
            message="BIDS events JSON discovery could not establish a complete scope.",
            path=path,
            parse_started=False,
            details={"warnings": list(scan_budget.warnings)},
        )
    return candidates


def _regular_sidecar(path: Path, *, allow_missing: bool = False) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except OSError as exc:
        if allow_missing and isinstance(exc, FileNotFoundError):
            return False
        raise _resource_error(
            code="events_json_sidecar_unavailable",
            message=f"BIDS events sidecar could not be inspected: {path}.",
            path=path,
            parse_started=False,
            details={"os_error": str(exc)},
        ) from exc


def bids_events_json_resource_paths(label_carriers: Iterable[str]) -> list[str]:
    """Return every existing events JSON candidate that preview may read."""
    catalog = bids_events_json_resources_by_carrier(label_carriers)
    return list(dict.fromkeys(path for paths in catalog.values() for path in paths))


def bids_events_json_resources_by_carrier(
    label_carriers: Iterable[str],
) -> dict[str, tuple[str, ...]]:
    """Discover contained existing sidecars once for an admitted scan scope."""
    scan_budget = scan_walk._ScanBudget()
    result: dict[str, tuple[str, ...]] = {}
    for carrier in label_carriers:
        carrier_path = Path(carrier)
        if not is_bids_events_file(carrier_path):
            continue
        directories, dataset_root = _bids_inheritance_scope(carrier_path)
        root_identity = (
            _retain_bids_root_identity(dataset_root)
            if dataset_root is not None
            else None
        )
        carrier_sidecars: dict[str, None] = {}
        try:
            if root_identity is not None:
                _canonical_bids_resource_path(
                    carrier_path,
                    root_identity=root_identity,
                    resource_kind="events_carrier",
                )
            for candidate in _bids_events_json_candidates_in_directories(
                carrier_path,
                directories,
                scan_budget=scan_budget,
            ):
                # Recheck after directory validation. A vanished candidate is
                # tolerated here only if it was present during discovery.
                if not _regular_sidecar(candidate, allow_missing=True):
                    continue
                canonical_candidate = (
                    _canonical_bids_resource_path(
                        candidate,
                        root_identity=root_identity,
                        resource_kind="events_json_sidecar",
                    )
                    if root_identity is not None
                    else candidate.expanduser().resolve(strict=False)
                )
                carrier_sidecars[str(canonical_candidate)] = None
        finally:
            if root_identity is not None:
                root_identity.close()
        result[str(carrier_path)] = tuple(carrier_sidecars)
    return result


@dataclass
class BidsEventsJsonReadBudget:
    """Track one workflow's aggregate events JSON payload reads."""

    limit_bytes: int = BIDS_EVENTS_JSON_READ_BUDGET_BYTES
    bytes_read: int = 0

    @property
    def remaining_bytes(self) -> int:
        return max(self.limit_bytes - self.bytes_read, 0)

    def record(self, payload_bytes: int) -> None:
        if payload_bytes > self.remaining_bytes:
            raise _resource_error(
                code="events_json_read_budget_exceeded",
                message=(
                    "BIDS events JSON reads exceeded the shared workflow byte limit."
                ),
                parse_started=False,
                details={
                    "payload_bytes": payload_bytes,
                    "bytes_read": self.bytes_read,
                    "read_limit_bytes": self.limit_bytes,
                },
            )
        self.bytes_read += payload_bytes


@dataclass(frozen=True, slots=True)
class _AdmittedFileIdentity:
    """Bounded sidecar content captured when a file is admitted."""

    file_bytes: int
    content_sha256: str


@dataclass
class BidsEventsJsonReader:
    """Read admitted sidecars once, with content checks and a shared budget."""

    admitted_files: dict[str, _AdmittedFileIdentity]
    budget: BidsEventsJsonReadBudget = field(default_factory=BidsEventsJsonReadBudget)
    candidates_by_carrier: dict[str, tuple[str, ...]] = field(default_factory=dict)
    canonical_path_aliases: dict[str, str] = field(default_factory=dict)
    _materialized_objects: dict[str, dict[str, Any]] = field(
        default_factory=dict,
        init=False,
    )
    _verified_cache_keys: set[str] = field(default_factory=set, init=False)

    def content_identities(
        self,
        paths: Iterable[str] | None = None,
    ) -> dict[str, dict[str, int | str]]:
        """Return exact digests captured by this parser's admission boundary."""
        expected = (
            sorted(self.admitted_files)
            if paths is None
            else sorted({self._path_key(Path(path)) for path in paths})
        )
        missing = [path for path in expected if path not in self.admitted_files]
        if missing:
            raise _resource_error(
                code="events_json_sidecar_not_admitted",
                message=(
                    "BIDS events sidecar identity was requested outside the "
                    "admitted parser scope."
                ),
                path=Path(missing[0]),
                parse_started=False,
                details={"missing_paths": missing},
            )
        # Re-enter the parser boundary before exporting an identity. Cached
        # objects recheck available filesystem identity without reopening the
        # file; uncached candidates are parsed once. Every parser read verifies
        # its bytes against the admission digest exported below.
        for path in expected:
            self._verified_object(Path(path))
        return {
            path: {
                "file_bytes": self.admitted_files[path].file_bytes,
                "sha256": self.admitted_files[path].content_sha256,
            }
            for path in expected
        }

    def for_command(self) -> BidsEventsJsonReader:
        """Start one bounded freshness round while retaining parsed objects."""
        reader = BidsEventsJsonReader(
            admitted_files=dict(self.admitted_files),
            budget=BidsEventsJsonReadBudget(limit_bytes=self.budget.limit_bytes),
            candidates_by_carrier=dict(self.candidates_by_carrier),
            canonical_path_aliases=dict(self.canonical_path_aliases),
        )
        reader._materialized_objects = dict(self._materialized_objects)
        return reader

    def __post_init__(self) -> None:
        _check_admission_budget(
            {key: item.file_bytes for key, item in self.admitted_files.items()},
            self.budget.limit_bytes,
        )

    @classmethod
    def from_paths(cls, paths: Iterable[str]) -> BidsEventsJsonReader:
        """Create a bounded standalone reader from current file identities."""
        keys = dict.fromkeys(map(resolved_path_value, paths))
        admitted = _admit_files(keys)
        return cls(
            admitted_files=admitted,
            canonical_path_aliases=_canonical_path_aliases(admitted),
        )

    @classmethod
    def from_resource_preflight(
        cls,
        paths: Iterable[str],
        preflight: ResourcePreflightResult,
        *,
        candidates_by_carrier: dict[str, tuple[str, ...]] | None = None,
    ) -> BidsEventsJsonReader:
        """Build a reader only from files recorded by authoritative preflight."""
        expected = {resolved_path_value(path) for path in paths}
        admitted_bytes = _preflight_sizes(preflight, expected)
        missing = sorted(expected - admitted_bytes.keys())
        if missing:
            raise _resource_error(
                code="events_json_sidecar_not_admitted",
                message=(
                    "BIDS events sidecar materialization was denied because the "
                    "authoritative resource preflight did not admit every sidecar."
                ),
                path=Path(missing[0]),
                parse_started=False,
                details={
                    "missing_paths": missing,
                    "expected_path_count": len(expected),
                    "admitted_path_count": len(admitted_bytes),
                    "read_limit_bytes": BIDS_EVENTS_JSON_READ_BUDGET_BYTES,
                },
            )
        admitted = _admit_files(admitted_bytes)
        candidate_catalog = _normalize_candidate_catalog(
            candidates_by_carrier,
            admitted=set(admitted),
        )
        return cls(
            admitted_files=admitted,
            candidates_by_carrier=candidate_catalog,
            canonical_path_aliases=_canonical_path_aliases(admitted),
        )

    def candidate_paths_for(self, carrier: Path) -> tuple[Path, ...]:
        """Return the admitted inheritance order captured during discovery."""
        carrier_key = absolute_path_value(carrier)
        cached = self.candidates_by_carrier.get(carrier_key)
        if cached is not None:
            candidates = tuple(Path(path) for path in cached)
        else:
            # Standalone readers must retain vanished admitted candidates while
            # still noticing newly discovered, unadmitted sidecars.
            known = {
                self._path_key(path): path
                for path in bids_events_json_candidates(carrier)
            }
            for path in self.admitted_files:
                known.setdefault(self._path_key(Path(path)), Path(path))
            candidates = tuple(
                bids_events_json_candidates(carrier, indexed_sidecars=known.values())
            )
        by_directory: dict[str, list[Path]] = {}
        for candidate in candidates:
            by_directory.setdefault(absolute_path_value(candidate.parent), []).append(
                candidate
            )
        for matching in by_directory.values():
            if len(matching) > 1:
                raise self._error(
                    code="events_json_inheritance_ambiguous",
                    message=(
                        "BIDS events JSON inheritance is ambiguous for "
                        f"{carrier.name}: "
                        + ", ".join(str(path) for path in matching)
                        + ". Keep one applicable file per directory level."
                    ),
                    path=carrier,
                    parse_started=False,
                    details={"matching_sidecars": [str(path) for path in matching]},
                )
        return candidates

    def has_candidate_for(self, carrier: Path) -> bool:
        """Return whether discovery admitted any existing sidecar for a carrier."""
        return any(
            self._path_key(path) in self.admitted_files
            for path in self.candidate_paths_for(carrier)
        )

    def read_object(self, path: Path, *, field: str | None = None) -> dict[str, Any]:
        """Detach just the requested field or the complete admitted JSON object."""
        payload = self._verified_object(path)
        if field is not None:
            key = field.casefold()
            payload = {
                name: value for name, value in payload.items() if name.casefold() == key
            }
        return copy.deepcopy(payload)

    def _verified_object(self, path: Path) -> dict[str, Any]:
        """Only the reader may retain this value. Each new command checks the bytes."""
        key = self._path_key(path)
        admitted = self.admitted_files.get(key)
        try:
            info = path.stat()
        except FileNotFoundError as exc:
            if admitted is None:
                return {}
            raise self._changed(path, admitted, None, "disappeared") from exc
        except OSError as exc:
            raise self._error(
                code="events_json_sidecar_unavailable",
                message=f"BIDS events sidecar could not be inspected: {path}.",
                path=path,
                parse_started=False,
                details={"os_error": str(exc)},
            ) from exc
        if admitted is None:
            if not stat.S_ISREG(info.st_mode):
                return {}
            raise self._error(
                code="events_json_sidecar_not_admitted",
                message=f"BIDS events sidecar was not admitted for reading: {path}.",
                path=path,
                parse_started=False,
                details={"observed_bytes": max(info.st_size, 0)},
            )
        self._check_file_stat(path, info, admitted)
        cached = self._materialized_objects.get(key)
        if cached is not None and key in self._verified_cache_keys:
            return cached
        encoded = self._read_verified_bytes(path, admitted)
        self._verified_cache_keys.add(key)
        if cached is not None:
            return cached
        payload = self._parse_object(path, encoded, admitted)
        self._materialized_objects[key] = payload
        return payload

    def _parse_object(
        self, path: Path, encoded: bytes, admitted: _AdmittedFileIdentity
    ) -> dict[str, Any]:
        try:
            payload, _parsed_key = (
                default_parsed_content_cache().json_value_from_verified_bytes(
                    encoded,
                    parser_id="bids-events-json",
                    schema_version=1,
                    expected_sha256=admitted.content_sha256,
                )
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise self._error(
                code="events_json_sidecar_invalid",
                message=f"BIDS events sidecar is not valid JSON: {path}.",
                path=path,
                parse_started=True,
                details={"parse_error": str(exc)},
            ) from exc
        if not isinstance(payload, dict):
            raise self._error(
                code="events_json_sidecar_not_object",
                message=f"BIDS events sidecar must contain a JSON object: {path}.",
                path=path,
                parse_started=True,
            )
        return payload

    def _check_file_stat(
        self,
        path: Path,
        info: os.stat_result,
        admitted: _AdmittedFileIdentity,
    ) -> None:
        # Check both the path and the open handle to catch replacement during open.
        size = max(int(info.st_size), 0)
        if not stat.S_ISREG(info.st_mode):
            raise self._changed(path, admitted, size, "is no longer a regular file")
        if size != admitted.file_bytes:
            raise self._changed(path, admitted, size, bytes_read=0)

    def _read_verified_bytes(
        self, path: Path, admitted: _AdmittedFileIdentity
    ) -> bytes:
        try:
            with path.open("rb") as handle:
                self._check_file_stat(path, os.fstat(handle.fileno()), admitted)
                # A matching prefix is insufficient if the file grew after fstat.
                encoded = handle.read(admitted.file_bytes + 1)
        except OSError as exc:
            raise self._error(
                code="events_json_sidecar_unavailable",
                message=f"BIDS events sidecar could not be read: {path}.",
                path=path,
                parse_started=False,
                details={"os_error": str(exc)},
            ) from exc
        if len(encoded) != admitted.file_bytes:
            raise self._changed(path, admitted, len(encoded), bytes_read=len(encoded))
        if hashlib.sha256(encoded).hexdigest() != admitted.content_sha256:
            raise self._changed(
                path,
                admitted,
                len(encoded),
                bytes_read=0,
                changed_identity_fields=["content_sha256"],
            )
        self.budget.record(len(encoded))
        return encoded

    def _changed(
        self,
        path: Path,
        admitted: _AdmittedFileIdentity,
        observed: int | None,
        change: str = "changed",
        **details: Any,
    ) -> PreconditionError:
        return self._error(
            code="events_json_sidecar_changed_after_admission",
            message=f"BIDS events sidecar {change} after resource admission: {path}.",
            path=path,
            parse_started=False,
            details={
                "admitted_bytes": admitted.file_bytes,
                "observed_bytes": observed,
                **details,
            },
        )

    def _path_key(self, path: Path) -> str:
        lexical = absolute_path_value(path)
        return self.canonical_path_aliases.get(lexical) or resolved_path_value(path)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "read_limit_bytes": self.budget.limit_bytes,
            "bytes_read": self.budget.bytes_read,
            "admitted_path_count": len(self.admitted_files),
            "cached_path_count": len(self._materialized_objects),
        }

    def _error(
        self,
        *,
        code: str,
        message: str,
        parse_started: bool,
        path: Path | None = None,
        details: dict[str, Any] | None = None,
    ) -> PreconditionError:
        return _resource_error(
            code=code,
            message=message,
            parse_started=parse_started,
            path=path,
            details={**self.diagnostics(), **dict(details or {})},
        )


def _bids_inheritance_scope(path: Path) -> tuple[list[Path], Path | None]:
    """Return inheritance directories and the nearest lexical dataset root."""
    local_directory = path.parent
    directories: list[Path] = []
    for directory in [local_directory, *local_directory.parents]:
        directories.append(directory)
        marker = directory / "dataset_description.json"
        try:
            marker.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return [local_directory], None
        return directories, directory
    return [local_directory], None


def _retain_bids_root_identity(dataset_root: Path) -> StableDirectoryIdentity:
    try:
        return retain_directory_identity(dataset_root)
    except (FilesystemIdentityError, OSError, RuntimeError) as exc:
        raise _resource_error(
            code="bids_dataset_root_identity_unavailable",
            message=(
                "The selected BIDS dataset root identity could not be verified "
                f"safely: {dataset_root}."
            ),
            path=dataset_root,
            parse_started=False,
            details={
                "content_loading_started": False,
                "os_error": str(exc),
            },
        ) from exc


def _canonical_bids_resource_path(
    path: Path,
    *,
    root_identity: StableDirectoryIdentity,
    resource_kind: str,
) -> Path:
    requested_path = str(path.expanduser().absolute())
    try:
        root_identity.assert_matches()
        resolved_path = path.expanduser().resolve(strict=True)
        with retain_directory_identity(resolved_path.parent) as parent_identity:
            root_identity.assert_matches()
            root_entry = root_identity.entries[-1]
            is_within_root = root_entry in parent_identity.entries
    except (FilesystemIdentityError, OSError, RuntimeError) as exc:
        raise _resource_error(
            code="bids_resource_identity_unavailable",
            message=f"BIDS resource identity could not be verified safely: {path}.",
            path=path,
            parse_started=False,
            details={
                "resource_kind": resource_kind,
                "requested_path": requested_path,
                "dataset_root": root_identity.path,
                "content_loading_started": False,
                "os_error": str(exc),
            },
        ) from exc
    if not is_within_root:
        raise _resource_error(
            code="bids_resource_outside_dataset_root",
            message=(
                f"BIDS {resource_kind.replace('_', ' ')} resolves outside the "
                f"selected dataset root: {path}."
            ),
            path=resolved_path,
            parse_started=False,
            details={
                "resource_kind": resource_kind,
                "requested_path": requested_path,
                "resolved_path": str(resolved_path),
                "dataset_root": root_identity.path,
                "content_loading_started": False,
            },
        )
    return resolved_path


def _preflight_sizes(
    preflight: ResourcePreflightResult, expected: set[str]
) -> dict[str, int]:
    """Limit materialization to admitted files with a recorded size."""
    admitted_bytes: dict[str, int] = {}
    file_rows = preflight.to_diagnostics().get("files")
    for row in file_rows if isinstance(file_rows, list) else ():
        if not isinstance(row, dict):
            continue
        raw_path = str(row.get("path") or "").strip()
        if not raw_path:
            continue
        key = resolved_path_value(raw_path)
        size = row.get("file_bytes")
        if key in expected and isinstance(size, int) and size >= 0:
            admitted_bytes[key] = size
    return admitted_bytes


def _check_admission_budget(sizes: dict[str, int], limit: int) -> None:
    total = sum(sizes.values())
    for path, size in sizes.items():
        if size > limit:
            raise _resource_error(
                code="events_json_sidecar_too_large",
                message=(
                    f"BIDS events sidecar exceeds the {limit}-byte read limit: {path}."
                ),
                path=Path(path),
                parse_started=False,
                details={
                    "admitted_bytes": size,
                    "admitted_total_bytes": total,
                    "read_limit_bytes": limit,
                },
            )
    if total > limit:
        raise _resource_error(
            code="events_json_read_budget_exceeded",
            message=(
                "BIDS events sidecars exceed the shared workflow read limit of "
                f"{limit} bytes."
            ),
            parse_started=False,
            details={
                "admitted_total_bytes": total,
                "admitted_path_count": len(sizes),
                "read_limit_bytes": limit,
            },
        )


def _checked_size(path: Path, info: os.stat_result, expected: int | None) -> int:
    if not stat.S_ISREG(info.st_mode):
        raise _resource_error(
            code="events_json_sidecar_unavailable",
            message=f"BIDS events sidecar is not a regular file: {path}.",
            path=path,
            parse_started=False,
        )
    size = max(int(info.st_size), 0)
    if expected is not None and size != expected:
        raise _resource_error(
            code="events_json_sidecar_changed_after_admission",
            message=f"BIDS events sidecar changed after resource admission: {path}.",
            path=path,
            parse_started=False,
            details={
                "admitted_bytes": expected,
                "observed_bytes": size,
                "bytes_read": 0,
                "read_limit_bytes": BIDS_EVENTS_JSON_READ_BUDGET_BYTES,
            },
        )
    return size


def _admit_files(
    expected: Mapping[str, int | None],
) -> dict[str, _AdmittedFileIdentity]:
    """Check the entire scope before opening any file, then verify each handle."""
    sizes: dict[str, int] = {}
    admitted: dict[str, _AdmittedFileIdentity] = {}
    try:
        for key, expected_size in expected.items():
            path = Path(key)
            sizes[key] = _checked_size(path, path.stat(), expected_size)
        _check_admission_budget(sizes, BIDS_EVENTS_JSON_READ_BUDGET_BYTES)
        for key, size in sizes.items():
            path = Path(key)
            with path.open("rb", buffering=0) as handle:
                _checked_size(path, os.fstat(handle.fileno()), size)
                encoded = handle.read(size)
                _checked_size(path, os.fstat(handle.fileno()), size)
            if len(encoded) != size:
                raise _resource_error(
                    code="events_json_sidecar_changed_after_admission",
                    message=(
                        "BIDS events sidecar changed while it was being admitted: "
                        f"{path}."
                    ),
                    path=path,
                    parse_started=False,
                    details={
                        "admitted_bytes": size,
                        "observed_bytes": len(encoded),
                        "bytes_read": 0,
                    },
                )
            admitted[key] = _AdmittedFileIdentity(
                size, hashlib.sha256(encoded).hexdigest()
            )
    except OSError as exc:
        raise _resource_error(
            code="events_json_sidecar_unavailable",
            message=f"BIDS events sidecar could not be admitted: {path}.",
            path=path,
            parse_started=False,
            details={"os_error": str(exc)},
        ) from exc
    return admitted


def _canonical_path_aliases(paths: Iterable[str]) -> dict[str, str]:
    return {absolute_path_value(Path(path)): path for path in paths}


def _normalize_candidate_catalog(
    candidates_by_carrier: dict[str, tuple[str, ...]] | None,
    *,
    admitted: set[str],
) -> dict[str, tuple[str, ...]]:
    result: dict[str, tuple[str, ...]] = {}
    for carrier, candidates in (candidates_by_carrier or {}).items():
        normalized = tuple(
            candidate for candidate in candidates if candidate in admitted
        )
        result[absolute_path_value(Path(carrier))] = normalized
    return result


def _resource_error(
    *,
    code: str,
    message: str,
    parse_started: bool,
    path: Path | None = None,
    details: dict[str, Any] | None = None,
) -> PreconditionError:
    diagnostics: dict[str, Any] = {
        "risk_level": "blocking",
        "code": code,
        "message": message,
        "json_parsing_started": parse_started,
        "state_preserved": True,
        **dict(details or {}),
    }
    if path is not None:
        diagnostics["path"] = resolved_path_value(path)
    return PreconditionError(
        message,
        diagnostics={"bids_events_json": diagnostics},
    )
