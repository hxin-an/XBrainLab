"""Resource boundaries shared by scanning, review, recipe reload and Apply."""

from __future__ import annotations

import hashlib
import os
import stat as stat_module
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from XBrainLab.backend.load_data.bids_resources import BidsEventsJsonReader
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
    InterpretationResourceScope,
    resolve_interpretation_resource_scope,
)
from XBrainLab.backend.load_data.content_identity import identity_paths
from XBrainLab.backend.load_data.file_observation import (
    FileChangedDuringReadError,
    open_stable_file,
)
from XBrainLab.backend.load_data.path_identity import (
    CanonicalPathIdentityScope,
    normalized_path_identity,
)
from XBrainLab.backend.load_data.recipe import (
    IMPORT_RECIPE_MAX_BYTES,
    ImportRecipe,
    ImportRecipeTooLargeError,
    parse_import_recipe,
    read_import_recipe_bytes,
)
from XBrainLab.backend.load_data.resource_reader import AdmittedResourceReader
from XBrainLab.backend.load_data.scan import ScanPreflightScope, ScanResult
from XBrainLab.backend.utils.filesystem_identity import filesystem_change_time_ns

from .commands import (
    CommandName,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
)
from .data_interpretation_discovery_preparation import (
    _AdmissionKey,
    _PreviewResourceAdmission,
    _resource_keys,
)
from .errors import PreconditionError
from .resource_guard import (
    ResourcePreflightResult,
    ResourceRiskLevel,
    available_ram_bytes,
    check_import_resource_preflight,
    enforce_resource_preflight,
)
from .resource_receipt import (
    PreflightReceiptAuthority,
    fingerprint_resource_preflight,
    fingerprint_resource_scope,
)


def _deduplicate_resource_paths(paths: list[str]) -> list[str]:
    """Preserve display spelling while collapsing filesystem-equivalent paths."""
    first_spelling: dict[str, str] = {}
    for path in paths:
        if identity := normalized_path_identity(path):
            first_spelling.setdefault(identity, path)
    return list(first_spelling.values())


def stat_change_time_is_reliable() -> bool:
    """Return whether ``st_ctime`` tracks content-changing metadata updates."""
    # Native Windows exposes creation time as st_ctime. A same-size rewrite can
    # therefore restore mtime and evade a stat-only cache check. In that
    # environment candidate content digests must be recomputed instead of reused.
    return os.name != "nt"


@dataclass(frozen=True, slots=True)
class PreviewRequest:
    """Keep review choices, confirmation and recipe identity together."""

    command: (
        ReviewInterpretationCommand
        | PreviewInterpretationCommand
        | ReloadInterpretationRecipeCommand
    )
    choices: dict[str, Any]
    candidate_id: str | None = None
    recipe_path: str | None = None
    recipe_scope: dict[str, Any] | None = None


def apply_key(candidate: InterpretationCandidate, paths: list[str]) -> _AdmissionKey:
    return (
        CommandName.APPLY_INTERPRETATION.value,
        candidate.candidate_id,
        _resource_keys(paths),
    )


def reusable_safe_admission(
    admissions: Mapping[_AdmissionKey, _PreviewResourceAdmission],
    *,
    cache_key: _AdmissionKey,
    scope: InterpretationResourceScope | None = None,
) -> _PreviewResourceAdmission | None:
    cached = admissions.get(cache_key)
    if cached is None:
        return None
    if cache_key[0] == CommandName.APPLY_INTERPRETATION.value and (
        not stat_change_time_is_reliable()
        or not cached.matches_apply_scope(cache_key[2])
    ):
        return None
    # Detached Apply may read, but never evict from, the live review cache.
    return cached.refreshed(scope or cached.resource_scope, available_ram_bytes())


def candidate_resource_paths(candidate: InterpretationCandidate) -> list[str]:
    """Return the deduplicated EEG and external-label apply scope."""
    return _deduplicate_resource_paths(
        [
            *candidate.selected_eeg_files,
            *candidate.label_carriers,
            *identity_paths(candidate.content_identity),
        ]
    )


def resource_scope_entries(paths: list[str]) -> list[dict[str, Any]]:
    """Return deterministic file identities without reading EEG payloads."""
    entries: list[dict[str, Any]] = []
    normalized_paths = sorted(resolved_paths(paths))
    for resolved in normalized_paths:
        path = Path(resolved)
        try:
            stat = path.stat()
            changed_ns = filesystem_change_time_ns(path, stat)
        except OSError as exc:
            entries.append(
                {
                    "path": resolved,
                    "status": "unavailable",
                    "error": exc.__class__.__name__,
                },
            )
            continue
        entries.append(
            {
                "path": resolved,
                "status": "available",
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "ctime_ns": changed_ns,
                "device": stat.st_dev,
                "inode": stat.st_ino,
            },
        )
    return entries


def preview_key(
    scan: ScanResult,
    paths: list[str],
    command_name: str = CommandName.PREVIEW_INTERPRETATION.value,
) -> _AdmissionKey:
    return command_name, scan.scan_id, tuple(sorted(set(_resource_keys(paths))))


def remember_safe_admission(
    admissions: dict[_AdmissionKey, _PreviewResourceAdmission],
    cache_key: _AdmissionKey,
    admission: _PreviewResourceAdmission,
) -> None:
    if admission.preflight.risk_level is not ResourceRiskLevel.SAFE:
        return
    command, _, paths = cache_key
    if (
        command == CommandName.APPLY_INTERPRETATION.value
        and not admission.matches_apply_scope(paths)
    ):
        return
    admissions[cache_key] = admission
    while len(admissions) > 8:
        admissions.pop(next(iter(admissions)))


def _confirmation_fingerprints(
    command_name: str,
    scan: ScanResult,
    request: PreviewRequest,
    resource_paths: list[str],
    preflight: ResourcePreflightResult,
) -> dict[str, str] | None:
    if not preflight.requires_confirmation:
        return None
    return {
        "scope_fingerprint": fingerprint_resource_scope(
            {
                "command": command_name,
                "context": {
                    "scan_id": scan.scan_id,
                    "source_path": scan.source_path,
                    "source_hint": scan.source_hint,
                    "source_kind": scan.source_kind,
                    "label_sources": list(scan.label_sources),
                },
                "resources": resource_scope_entries(resource_paths),
            }
        ),
        "configuration_fingerprint": fingerprint_resource_scope(
            {"choices": request.choices, **(request.recipe_scope or {})}
        ),
        "preflight_fingerprint": fingerprint_resource_preflight(preflight),
    }


def _events_reader(
    scope: InterpretationResourceScope, preflight: ResourcePreflightResult
) -> BidsEventsJsonReader:
    return BidsEventsJsonReader.from_resource_preflight(
        scope.bids_events_json_files,
        preflight,
        candidates_by_carrier=scope.bids_events_json_by_carrier,
    )


def _preview_reader(
    resource_paths: list[str],
    scope: InterpretationResourceScope,
    preflight: ResourcePreflightResult,
) -> AdmittedResourceReader:
    sidecar_paths = {
        normalized_path_identity(path) for path in scope.bids_events_json_files
    }
    path_identity_scope = CanonicalPathIdentityScope.from_admitted_paths(resource_paths)
    return AdmittedResourceReader.from_resource_preflight(
        [
            path
            for path in resource_paths
            if normalized_path_identity(path) not in sidecar_paths
        ],
        preflight,
        dependent_files=scope.eeg_dependencies_by_file,
        path_identity_scope=path_identity_scope,
    )


def cache_scanned_preview(
    admissions: dict[_AdmissionKey, _PreviewResourceAdmission],
    scan: ScanResult,
    scope: ScanPreflightScope,
    preflight: ResourcePreflightResult,
    resource_reader: AdmittedResourceReader,
) -> None:
    # Resolve parser dependencies for every format. A malformed .vhdr
    # or .set must still fail here even if no BIDS admission can be cached.
    preview_scope = resolve_interpretation_resource_scope(
        scan,
        {},
        bids_events_json_by_carrier=scope.bids_events_json_by_carrier,
    )
    if (
        preflight.risk_level is ResourceRiskLevel.SAFE
        and scan.bids.get("is_bids")
        and all(resource_reader.admits(path) for path in preview_scope.paths)
    ):
        preview_admission = _PreviewResourceAdmission(
            preflight=preflight,
            resource_reader=resource_reader,
            bids_events_json_reader=_events_reader(preview_scope, preflight),
            resource_scope=preview_scope,
            scan_preflight_scope=scope,
        )
        remember_safe_admission(
            admissions,
            preview_key(scan, preview_scope.paths),
            preview_admission,
        )


def admit_preview(
    admissions: dict[_AdmissionKey, _PreviewResourceAdmission],
    receipt_authority: PreflightReceiptAuthority,
    *,
    scan: ScanResult,
    request: PreviewRequest,
    scope: InterpretationResourceScope,
    metadata_files: list[str] | None = None,
) -> _PreviewResourceAdmission:
    """Check all payloads before candidate preview may materialize labels."""
    paths = [*scope.paths, *(metadata_files or [])]
    if request.recipe_path:
        paths.append(request.recipe_path)
    resource_paths = _deduplicate_resource_paths(paths)
    # A new participants.tsv must invalidate an earlier SAFE review.
    cache_key = preview_key(scan, resource_paths, receipt_authority.command_name)
    cached_admission = reusable_safe_admission(
        admissions,
        cache_key=cache_key,
        scope=scope,
    )
    preflight = (
        cached_admission.preflight
        if cached_admission is not None
        else check_import_resource_preflight(resource_paths)
    )
    receipt_reused = receipt_authority.authorize_preflight(
        preflight,
        confirmed=request.command.resource_preflight_confirmed,
        token=request.command.resource_preflight_token,
        reuse_pending=not request.command.resource_preflight_confirmed,
        candidate_id=request.candidate_id,
        fingerprints=_confirmation_fingerprints(
            receipt_authority.command_name, scan, request, resource_paths, preflight
        ),
    )
    if cached_admission is not None:
        # Only SAFE admissions are reused, so no confirmation was consumed.
        return cached_admission
    events_reader = _events_reader(scope, preflight)
    resource_reader = _preview_reader(resource_paths, scope, preflight)
    admission = _PreviewResourceAdmission(
        preflight=preflight,
        resource_reader=resource_reader,
        bids_events_json_reader=events_reader,
        resource_scope=scope,
        confirmation_receipt_reused=receipt_reused,
    )
    remember_safe_admission(admissions, cache_key, admission)
    return admission


def read_admitted_recipe(path: str) -> tuple[ImportRecipe, str, str]:
    """Return the parsed recipe and the digest of the same admitted bytes."""
    recipe_path = _validate_recipe_input(path)
    recipe_preflight = check_import_resource_preflight([recipe_path])
    # Recipe JSON is hard-capped at 1 MiB. Enforce a blocking result before
    # parsing, then include the recipe in the one authoritative combined
    # preview check below so one UI consent never has to cross two challenges.
    if recipe_preflight.blocking:
        enforce_resource_preflight(recipe_preflight, confirmed=False)
    recipe_reader = AdmittedResourceReader.from_resource_preflight(
        [recipe_path],
        recipe_preflight,
    )
    try:
        with recipe_reader.guard(
            [recipe_path],
            purpose="import recipe reload",
        ):
            encoded = _read_stable_recipe(Path(recipe_path))
            recipe = parse_import_recipe(encoded)
    except ImportRecipeTooLargeError as exc:
        raise _oversized_recipe_error(
            path=Path(recipe_path),
            file_bytes=exc.file_bytes_at_least,
            file_bytes_is_lower_bound=True,
        ) from exc
    return recipe, recipe_path, hashlib.sha256(encoded).hexdigest()


def _read_stable_recipe(path: Path) -> bytes:
    """Bind the bounded recipe to both the admitted path and open file."""
    try:
        with open_stable_file(path) as (handle, _, _):
            return read_import_recipe_bytes(path, handle)
    except FileChangedDuringReadError as exc:
        raise PreconditionError(
            f"Import recipe changed while it was being identified: {path}.",
            diagnostics={
                "code": "interpretation_recipe_changed_during_fingerprint",
                "path": str(path),
            },
        ) from exc
    except OSError as exc:
        raise _unavailable_recipe_error(path, exc) from exc


def _validate_recipe_input(recipe_path: str) -> str:
    """Resolve a recipe whose size is safe for the existing JSON loader."""
    path = Path(recipe_path).expanduser()
    try:
        stat = path.stat()
    except OSError as exc:
        raise _unavailable_recipe_error(path, exc) from exc
    if not stat_module.S_ISREG(stat.st_mode):
        raise PreconditionError(
            f"Import recipe must be a JSON file: {path}.",
            diagnostics={
                "recipe_input": {
                    "risk_level": "blocking",
                    "path": str(path),
                    "message": "The selected recipe path is not a file.",
                },
            },
        )
    resolved = path.resolve()
    file_bytes = max(int(stat.st_size), 0)
    if file_bytes > IMPORT_RECIPE_MAX_BYTES:
        raise _oversized_recipe_error(
            path=resolved,
            file_bytes=file_bytes,
        )
    return str(resolved)


def _unavailable_recipe_error(path: Path, exc: OSError) -> PreconditionError:
    return PreconditionError(
        f"Import recipe is unavailable: {path}.",
        diagnostics={
            "recipe_input": {
                "risk_level": "blocking",
                "path": str(path),
                "message": str(exc),
            }
        },
    )


def _oversized_recipe_error(
    *,
    path: Path,
    file_bytes: int,
    file_bytes_is_lower_bound: bool = False,
) -> PreconditionError:
    qualifier = "at least " if file_bytes_is_lower_bound else ""
    message = (
        f"Import recipe is {qualifier}{file_bytes} bytes, above the bounded "
        f"{IMPORT_RECIPE_MAX_BYTES}-byte input limit. Choose a smaller recipe "
        "JSON file."
    )
    diagnostics: dict[str, Any] = {
        "risk_level": "blocking",
        "path": str(path),
        "max_bytes": IMPORT_RECIPE_MAX_BYTES,
        "message": message,
    }
    size_key = "file_bytes_at_least" if file_bytes_is_lower_bound else "file_bytes"
    diagnostics[size_key] = file_bytes
    return PreconditionError(
        message,
        diagnostics={"recipe_input": diagnostics},
    )


def resolved_paths(paths: Iterable[str]) -> set[str]:
    return {str(Path(path).expanduser().resolve(strict=False)) for path in paths}
