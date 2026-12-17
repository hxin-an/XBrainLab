"""Immutable boundaries for two-phase source scan and interpretation review."""

from __future__ import annotations

from dataclasses import dataclass, replace
from json import dumps as json_dumps
from json import loads as json_loads
from types import MappingProxyType
from typing import Any

from XBrainLab.backend.load_data.bids_dataset_index import BidsDatasetIndex
from XBrainLab.backend.load_data.bids_resources import BidsEventsJsonReader
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
    InterpretationResourceScope,
)
from XBrainLab.backend.load_data.path_identity import normalized_path_identity
from XBrainLab.backend.load_data.resource_reader import AdmittedResourceReader
from XBrainLab.backend.load_data.scan import ScanPreflightScope

from .commands import (
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from .data_interpretation_state import (
    InterpretationSessionCheckpoint,
    InterpretationSessionIdentity,
    StagedInterpretationSessionState,
)
from .errors import ApplicationError
from .resource_guard import (
    RAM_WARNING_RATIO,
    ResourcePreflightResult,
    ResourceRiskLevel,
)
from .state import PreparedCommandBoundary

DiscoveryCommand = (
    ScanSourceCommand
    | ReviewInterpretationCommand
    | PreviewInterpretationCommand
    | ValidateInterpretationCommand
)


_AdmissionKey = tuple[str, str, tuple[str, ...]]


def _resource_keys(paths: list[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            identity for path in paths if (identity := normalized_path_identity(path))
        )
    )


@dataclass(frozen=True)
class _PreviewResourceAdmission:
    """Authoritative preview preflight plus its bounded sidecar reader."""

    preflight: ResourcePreflightResult
    resource_reader: AdmittedResourceReader
    bids_events_json_reader: BidsEventsJsonReader
    resource_scope: InterpretationResourceScope
    scan_preflight_scope: ScanPreflightScope | None = None
    confirmation_receipt_reused: bool = False
    admission_cache_reused: bool = False

    @property
    def known_label_carriers(self) -> list[str] | None:
        """Keep discovery identities available after narrowing materialization."""
        if self.scan_preflight_scope is None:
            return None
        return list(self.scan_preflight_scope.label_carriers)

    def to_diagnostics(self) -> dict[str, Any]:
        diagnostics = self.preflight.to_diagnostics()
        diagnostics["parser_admission"] = self.resource_reader.diagnostics()
        diagnostics["bids_events_json"] = self.bids_events_json_reader.diagnostics()
        diagnostics["confirmation_receipt_reused"] = self.confirmation_receipt_reused
        diagnostics["admission_cache_reused"] = self.admission_cache_reused
        return diagnostics

    def matches_apply_scope(self, paths: tuple[str, ...]) -> bool:
        """Check both the reader scope and the actual preflight on insert and reuse."""
        if _resource_keys(self.resource_scope.paths) != paths:
            return False
        rows = self.preflight.diagnostics.get("files")
        if not isinstance(rows, list):
            return not paths
        return (
            _resource_keys(
                [str(row.get("path") or "") for row in rows if isinstance(row, dict)]
            )
            == paths
        )

    def refreshed(
        self, scope: InterpretationResourceScope, available: int | None
    ) -> _PreviewResourceAdmission | None:
        """Recheck the SAFE memory budget and all resources with a fresh reader."""
        if self.preflight.risk_level is not ResourceRiskLevel.SAFE:
            return None
        if self.scan_preflight_scope is not None:
            index = self.scan_preflight_scope.bids_index
            if index is not None and not index.is_current():
                return None
        diagnostics = dict(self.preflight.diagnostics)
        required = diagnostics.get("required_memory_bytes")
        if (
            isinstance(required, bool)
            or not isinstance(required, int)
            or required < 0
            or available is None
            or required > available * RAM_WARNING_RATIO
        ):
            return None
        command_bids_reader = self.bids_events_json_reader.for_command()
        try:
            for path in self.resource_reader.admitted_files:
                self.resource_reader.assert_unchanged(
                    path,
                    purpose="cached Data Interpretation preview",
                )
            command_bids_reader.content_identities(scope.bids_events_json_files)
        except (ApplicationError, OSError):
            return None

        diagnostics["available_memory_bytes"] = available
        diagnostics["available_ram_bytes"] = available
        diagnostics["required_to_available_ratio"] = (
            float(required / available) if available else None
        )
        total = diagnostics.get("total_memory_bytes")
        if isinstance(total, int) and not isinstance(total, bool):
            diagnostics["used_memory_bytes"] = max(total - available, 0)
        return replace(
            self,
            preflight=replace(self.preflight, diagnostics=diagnostics),
            bids_events_json_reader=command_bids_reader,
            resource_scope=scope,
            admission_cache_reused=True,
        )

    def admitted_identities(
        self, candidate: InterpretationCandidate
    ) -> dict[str, dict[str, Any]]:
        """Keep only hashes for files still covered by this admission."""
        admitted_path_identities = {
            normalized_path_identity(path)
            for path in (
                *self.resource_reader.admitted_files,
                *self.bids_events_json_reader.admitted_files,
            )
        }
        identities: dict[str, dict[str, Any]] = {}
        for row in candidate.content_identity.get("files", []) or []:
            if not isinstance(row, dict):
                continue
            path = str(row.get("path") or "").strip()
            file_bytes = row.get("file_bytes")
            sha256 = str(row.get("sha256") or "").strip()
            if (
                normalized_path_identity(path) not in admitted_path_identities
                or isinstance(file_bytes, bool)
                or not isinstance(file_bytes, int)
                or file_bytes < 0
                or len(sha256) != 64
            ):
                continue
            identities[path] = {
                "file_bytes": file_bytes,
                "sha256": sha256,
            }
        return identities


@dataclass(frozen=True, slots=True)
class InterpretationDiscoveryPlan:
    """Session and cache inputs captured during short command admission."""

    command: DiscoveryCommand
    application: PreparedCommandBoundary
    interpretation_identity: InterpretationSessionIdentity
    staged_state: StagedInterpretationSessionState
    safe_preview_admissions: tuple[tuple[_AdmissionKey, _PreviewResourceAdmission], ...]
    bids_dataset_indexes: MappingProxyType[str, BidsDatasetIndex]


@dataclass(frozen=True, slots=True)
class PreparedInterpretationDiscovery:
    """Detached review state and caches ready for one guarded publication."""

    plan: InterpretationDiscoveryPlan
    message: str
    diagnostics_json: str
    safe_preview_admissions: tuple[tuple[_AdmissionKey, _PreviewResourceAdmission], ...]
    bids_dataset_indexes: MappingProxyType[str, BidsDatasetIndex]
    _staged_state: StagedInterpretationSessionState

    @classmethod
    def create(
        cls,
        *,
        plan: InterpretationDiscoveryPlan,
        staged_state: StagedInterpretationSessionState,
        message: str,
        diagnostics: dict[str, Any],
        safe_preview_admissions: dict[_AdmissionKey, _PreviewResourceAdmission],
        bids_dataset_indexes: MappingProxyType[str, BidsDatasetIndex],
    ) -> PreparedInterpretationDiscovery:
        normalized_message = str(message).strip()
        if not normalized_message:
            raise ValueError("prepared discovery message cannot be empty")
        return cls(
            plan=plan,
            message=normalized_message,
            diagnostics_json=json_dumps(
                diagnostics,
                sort_keys=True,
                separators=(",", ":"),
            ),
            safe_preview_admissions=tuple(safe_preview_admissions.items()),
            bids_dataset_indexes=bids_dataset_indexes,
            _staged_state=staged_state,
        )

    def handler_result(self) -> tuple[str, dict[str, Any]]:
        return self.message, json_loads(self.diagnostics_json)

    def take_staged_state(self) -> InterpretationSessionCheckpoint:
        """Transfer isolated publication ownership to the live session."""
        return self._staged_state.take()


__all__ = [
    "DiscoveryCommand",
    "InterpretationDiscoveryPlan",
    "PreparedInterpretationDiscovery",
]
