"""Admission policy and immutable payloads for two-phase preprocessing commands."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeGuard

from XBrainLab.backend.dataset.state import PreparedChannelSelection
from XBrainLab.backend.preprocessor.state import PreparedPreprocessData
from XBrainLab.backend.training.state import TrainingPipelineMutationBoundary

from .capabilities import build_capability_policy
from .commands import (
    CommandName,
    CreateEpochCommand,
    PreprocessCommand,
    PreprocessOperation,
)
from .pipeline_transaction import (
    PipelineStateIdentity,
    PipelineStateSnapshot,
)
from .state import (
    PreparedCommandBoundary,
    only_montage_preparation_status_changed,
)

if TYPE_CHECKING:
    from .view_publication import ApplicationViewPublication


@dataclass(frozen=True, slots=True)
class PreprocessMutationPlan:
    """Stable identities admitted under the short initial command lock."""

    command: PreprocessCommand | CreateEpochCommand
    application: PreparedCommandBoundary
    training: TrainingPipelineMutationBoundary
    training_startup_snapshot: Any
    pipeline_snapshot: PipelineStateSnapshot
    pipeline_identity: PipelineStateIdentity


@dataclass(frozen=True, slots=True)
class PreparedPreprocessCommand:
    """Detached transformed EEG data plus its immutable public result details."""

    plan: PreprocessMutationPlan
    prepared_data: PreparedPreprocessData | PreparedChannelSelection
    message: str
    diagnostics_json: str

    @classmethod
    def create(
        cls,
        *,
        plan: PreprocessMutationPlan,
        prepared_data: PreparedPreprocessData | PreparedChannelSelection,
        message: str,
        diagnostics: dict[str, Any] | None = None,
    ) -> PreparedPreprocessCommand:
        if not isinstance(plan, PreprocessMutationPlan):
            raise TypeError("plan must be PreprocessMutationPlan")
        if not isinstance(
            prepared_data,
            (PreparedPreprocessData, PreparedChannelSelection),
        ):
            raise TypeError("prepared_data has an invalid preprocessing type")
        normalized_message = str(message).strip()
        if not normalized_message:
            raise ValueError("prepared preprocessing message cannot be empty")
        return cls(
            plan=plan,
            prepared_data=prepared_data,
            message=normalized_message,
            diagnostics_json=json.dumps(
                diagnostics or {},
                sort_keys=True,
                separators=(",", ":"),
            ),
        )

    @property
    def diagnostics(self) -> dict[str, Any]:
        return json.loads(self.diagnostics_json)


def uses_prepared_preprocess(
    command: object,
) -> TypeGuard[PreprocessCommand | CreateEpochCommand]:
    """Return whether a command has a detached preprocess implementation."""
    if isinstance(command, CreateEpochCommand):
        return True
    if not isinstance(command, PreprocessCommand):
        return False
    try:
        operation = PreprocessOperation(command.operation)
    except ValueError:
        return False
    return operation is not PreprocessOperation.SET_MONTAGE


def reviewed_channel_selection_matches(
    command: PreprocessCommand | CreateEpochCommand,
    *,
    expected_generation: int,
    reviewed_boundary: PreparedCommandBoundary | None,
    publication: ApplicationViewPublication,
) -> bool:
    """Allow only advisory montage drift from one reviewed channel dialog."""
    if (
        reviewed_boundary is None
        or not isinstance(command, PreprocessCommand)
        or command.operation != PreprocessOperation.SELECT_CHANNELS
        or reviewed_boundary.publication_generation != expected_generation
        or not reviewed_boundary.state.state_reliable
        or not publication.usable
        or not publication.state.state_reliable
    ):
        return False
    reviewed_capability = build_capability_policy(
        reviewed_boundary.state,
    ).get(CommandName.PREPROCESS)
    current_capability = publication.effective_capabilities.get(
        CommandName.PREPROCESS,
    )
    if not reviewed_capability.enabled or not current_capability.enabled:
        return False
    return only_montage_preparation_status_changed(
        reviewed_boundary.state,
        publication.state,
    )


__all__ = [
    "PreparedPreprocessCommand",
    "PreprocessMutationPlan",
    "reviewed_channel_selection_matches",
    "uses_prepared_preprocess",
]
