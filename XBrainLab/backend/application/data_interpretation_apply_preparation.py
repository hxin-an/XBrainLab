"""Immutable admission and prepared payloads for two-phase interpretation apply."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any

from XBrainLab.backend.dataset.state import PreparedDatasetImport
from XBrainLab.backend.load_data.applied import AppliedInterpretation
from XBrainLab.backend.load_data.brainvision_preflight import (
    brainvision_dependency_links,
)
from XBrainLab.backend.load_data.candidate import InterpretationCandidate
from XBrainLab.backend.load_data.eeglab_set_preflight import eeglab_dependency_links
from XBrainLab.backend.load_data.label_resource_reader import (
    AdmittedLabelResourceReader,
)
from XBrainLab.backend.load_data.review import ValidationDecision
from XBrainLab.backend.training.state import TrainingPipelineMutationBoundary
from XBrainLab.backend.utils.filesystem_identity import (
    FilesystemIdentityError,
    entry_version,
    filesystem_change_time_ns,
    guard_source_directories,
)

from .commands import ApplyInterpretationCommand
from .data_interpretation_apply import DataInterpretationApplyService
from .data_interpretation_state import (
    DataInterpretationSessionState,
    InterpretationSessionCheckpoint,
    InterpretationSessionIdentity,
    StagedInterpretationSessionState,
)
from .errors import ApplicationError, PreconditionError
from .owned_work import owned_work_checkpoint
from .pipeline_transaction import PipelineStateIdentity, PipelineStateSnapshot
from .results import ErrorType
from .state import PreparedCommandBoundary


@dataclass(frozen=True, slots=True)
class SourceFileBoundary:
    """Reviewed digest and the file identity that must survive through commit."""

    path: str
    role: str
    sha256: str
    device: int
    inode: int
    file_bytes: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def capture(
        cls,
        raw_path: str,
        *,
        role: str,
        sha256: str,
        file_bytes: int,
    ) -> SourceFileBoundary:
        path = Path(raw_path).expanduser().resolve(strict=True)
        stat = path.stat()
        normalized_digest = str(sha256 or "").strip().lower()
        if len(normalized_digest) != 64 or any(
            character not in "0123456789abcdef" for character in normalized_digest
        ):
            raise ValueError("Verified source SHA-256 identity is invalid.")
        if type(file_bytes) is not int or file_bytes < 0:
            raise ValueError("Verified source byte count is invalid.")
        if int(stat.st_size) != file_bytes:
            raise OSError("Verified source size changed before admission.")
        return cls(
            path=str(path),
            role=str(role),
            sha256=normalized_digest,
            device=int(stat.st_dev),
            inode=int(stat.st_ino),
            file_bytes=file_bytes,
            modified_ns=int(stat.st_mtime_ns),
            changed_ns=filesystem_change_time_ns(
                path, stat, require_native_change_time=True
            ),
        )


@dataclass(frozen=True, slots=True)
class InterpretationApplyPlan:
    """Immutable identities captured under the short initial command admission."""

    command: ApplyInterpretationCommand
    candidate_id: str
    content_scope_sha256: str
    application: PreparedCommandBoundary
    training: TrainingPipelineMutationBoundary
    training_startup_snapshot: Any
    pipeline_snapshot: PipelineStateSnapshot
    pipeline_identity: PipelineStateIdentity
    interpretation_identity: InterpretationSessionIdentity
    staged_state: StagedInterpretationSessionState


@dataclass(frozen=True, slots=True)
class PreparedInterpretationApply:
    """Detached Raw and interpretation state ready for one guarded commit."""

    plan: InterpretationApplyPlan
    dataset: PreparedDatasetImport
    candidate: InterpretationCandidate
    decision: ValidationDecision
    staged_state: StagedInterpretationSessionState
    source_files: tuple[SourceFileBoundary, ...]
    message: str
    diagnostics: dict[str, Any]
    verified_scope_sha256: str | None = None

    def take_staged_state(self) -> InterpretationSessionCheckpoint:
        """Transfer prepared interpretation dictionaries to the live session."""
        return self.staged_state.take()


def apply_to_detached_recordings(
    data_filepath: Callable[[Any], str],
    prepared_dataset: PreparedDatasetImport,
    detached_state: DataInterpretationSessionState,
    candidate: InterpretationCandidate,
    decision: ValidationDecision,
    label_resources: AdmittedLabelResourceReader | None,
) -> tuple[str, dict[str, Any]]:
    """Annotate the detached recordings and describe the resulting review."""
    detached_apply = DataInterpretationApplyService(
        prepared_dataset.loaded_data,
        data_filepath=data_filepath,
        record_label_import=detached_state.record_label_import_for_recipe,
    )
    loaded_files = list(map(data_filepath, prepared_dataset.loaded_data))
    owned_work_checkpoint("Binding reviewed source identity")
    source_identity_apply = detached_apply.bind_source_content_identity(candidate)
    owned_work_checkpoint("Applying reviewed channel metadata")
    channels_apply = detached_apply.apply_bids_channels(candidate)
    owned_work_checkpoint("Recording interpreted dataset state")
    detached_state.record_applied(
        AppliedInterpretation.from_candidate(
            interpretation_id=detached_state.next_id("interpretation"),
            candidate=candidate,
            decision=decision,
            loaded_files=loaded_files,
        )
    )
    owned_work_checkpoint("Applying reviewed recording metadata")
    metadata_apply = detached_apply.apply_candidate_metadata_to_loaded_data(candidate)
    owned_work_checkpoint("Applying reviewed label carriers")
    label_apply = detached_apply.apply_label_carriers(candidate, label_resources)
    owned_work_checkpoint("Recording reviewed epoch hints")
    internal_epoch_hints = detached_apply.record_internal_epoch_hints(candidate)
    ensure_label_apply_succeeded(candidate, label_apply)
    owned_work_checkpoint("Interpretation apply prepared")
    # Build the response before publication. A conversion failure here
    # must leave the previous dataset and its training history intact.
    message = (
        f"Applied interpretation and loaded {prepared_dataset.success_count} file(s)."
    )
    if label_apply.get("status") == "applied":
        message += (
            " Imported reviewed labels for "
            f"{label_apply.get('success_count', 0)} file(s)."
        )
    applied = detached_state.resolve_applied_interpretation()
    return message, {
        "payload_type": "applied_interpretation",
        "success_count": prepared_dataset.success_count,
        "errors": list(prepared_dataset.errors),
        "applied_interpretation": applied.to_dict(),
        "metadata_apply": deepcopy(metadata_apply),
        "source_identity_apply": deepcopy(source_identity_apply),
        "channels_apply": deepcopy(channels_apply),
        "label_carriers_pending": list(candidate.label_carriers),
        "label_apply": deepcopy(label_apply),
        "internal_epoch_hints": deepcopy(internal_epoch_hints),
    }


def ensure_complete_import(
    prepared_dataset: PreparedDatasetImport, expected_count: int
) -> None:
    if prepared_dataset.errors or prepared_dataset.success_count != expected_count:
        errors = list(prepared_dataset.errors)
        raise ApplicationError(
            message=(
                "Failed to apply interpretation without changing the active "
                f"dataset: loaded {prepared_dataset.success_count}/"
                f"{expected_count} file(s)" + (f"; errors: {errors}" if errors else ".")
            ),
            error_type=ErrorType.RUNTIME,
            recoverable=True,
            diagnostics={
                "errors": errors,
                "success_count": prepared_dataset.success_count,
                "expected_count": expected_count,
                "state_preserved": True,
            },
        )


def ensure_label_apply_succeeded(
    candidate: InterpretationCandidate,
    label_apply: dict[str, Any],
) -> None:
    if (
        not candidate.label_carrier_plan
        or candidate.choices.get("skip_labels")
        or label_apply.get("status") == "applied"
    ):
        return
    # A rewritten payload may fail materialization before the final hash.
    # Report changed bytes before interpreting this as a placement error.
    candidate.verify_content()
    raise ApplicationError(
        message=(
            "Failed to apply interpretation without changing the active "
            "dataset: " + str(label_apply.get("reason") or "label application failed")
        ),
        error_type=ErrorType.VALIDATION,
        recoverable=True,
        diagnostics={
            "label_apply": dict(label_apply),
            "state_preserved": True,
        },
    )


def _source_folders(rows: list[Mapping[str, object]]) -> Iterator[str]:
    # Include parser dependencies and label files outside the recording folder.
    folders = dict.fromkeys(str(Path(str(row["path"])).parent) for row in rows)
    for folder in folders:
        owned_work_checkpoint("Preparing EEG import")
        yield folder


def _parser_links(header: Path, reviewed: list[str]) -> dict[str, tuple[int, int, int]]:
    suffix = header.suffix.casefold()
    if suffix == ".vhdr":
        return brainvision_dependency_links(header, reviewed)
    if suffix != ".set":
        return {}

    return eeglab_dependency_links(header, reviewed)


def capture_source_file_boundaries(
    content_identity: Mapping[str, Any], parents: ExitStack
) -> tuple[tuple[SourceFileBoundary, ...], Callable[[], None]]:
    """Bind reviewed digests to file identities before loading any recordings."""
    files = content_identity.get("files")
    if not isinstance(files, list):
        return (), lambda: None
    rows = sorted(
        (
            item
            for item in files
            if isinstance(item, Mapping) and str(item.get("path") or "").strip()
        ),
        key=lambda item: str(item.get("path") or ""),
    )
    try:
        # A restored parent leaves file timestamps and digests intact.
        # String keys preserve distinct names on case-sensitive Windows shares.
        links: dict[str, tuple[int, int, int]] = {}
        for binding in content_identity.get("parser_dependencies", ()):
            owned_work_checkpoint("Preparing EEG import")
            aliases = _parser_links(Path(binding["path"]), binding["dependencies"])
            for link, version in aliases.items():
                links.setdefault(link, version)

        folders = chain(
            _source_folders(rows), (str(Path(link).parent) for link in links)
        )
        moved = guard_source_directories(folders, parents, links=map(Path, links))
        boundaries = tuple(_capture_source_identity_row(item) for item in rows)
    except (OSError, FilesystemIdentityError, TypeError, ValueError) as exc:
        raise PreconditionError(
            "A reviewed import resource became unavailable before apply commit.",
            diagnostics={
                "code": "interpretation_apply_resource_unavailable",
                "state_preserved": True,
            },
        ) from exc

    def ensure_current() -> None:
        try:
            if moved() or any(entry_version(Path(p)) != v for p, v in links.items()):
                raise _source_resource_changed()
        except OSError as exc:
            raise _source_resource_changed() from exc

    return boundaries, ensure_current


def _capture_source_identity_row(
    item: Mapping[str, Any],
) -> SourceFileBoundary:
    file_bytes = item.get("file_bytes")
    if type(file_bytes) is not int:
        raise ValueError("Verified source byte count is invalid.")
    return SourceFileBoundary.capture(
        str(item.get("path") or ""),
        role=str(item.get("role") or ""),
        sha256=str(item.get("sha256") or ""),
        file_bytes=file_bytes,
    )


def _source_resource_changed() -> PreconditionError:
    return PreconditionError(
        "A reviewed import resource changed before apply commit. Review again.",
        diagnostics={
            "code": "interpretation_apply_resource_changed",
            "state_preserved": True,
        },
    )


def assert_source_file_boundaries_current(
    expected: tuple[SourceFileBoundary, ...],
) -> None:
    """Reject file changes during loading or hashing and up to commit."""
    try:
        observed = tuple(
            SourceFileBoundary.capture(
                item.path,
                role=item.role,
                sha256=item.sha256,
                file_bytes=item.file_bytes,
            )
            for item in expected
        )
    except (OSError, TypeError, ValueError) as exc:
        raise _source_resource_changed() from exc
    if observed != expected:
        raise _source_resource_changed()


def assert_source_content_boundaries_match(
    expected_identity: Mapping[str, Any],
    observed: tuple[SourceFileBoundary, ...],
) -> None:
    """Reject a prepared payload not bound to every reviewed SHA-256 digest."""
    files = expected_identity.get("files")
    expected = (
        sorted(
            (
                str(item.get("path") or ""),
                str(item.get("role") or ""),
                str(item.get("sha256") or "").strip().lower(),
                item.get("file_bytes"),
            )
            for item in files
            if isinstance(item, Mapping) and str(item.get("path") or "").strip()
        )
        if isinstance(files, list)
        else []
    )
    actual = sorted(
        (item.path, item.role, item.sha256, item.file_bytes) for item in observed
    )
    if actual != expected:
        raise PreconditionError(
            "Prepared import content identity is incomplete. Review again.",
            diagnostics={
                "code": "interpretation_apply_content_identity_incomplete",
                "state_preserved": True,
            },
        )
