"""Unified owned-work lifecycle for detached Evaluation publications."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from .evaluation_render import EvaluationRenderPublication, EvaluationRenderRequest
from .owned_work import (
    OwnedOperationSnapshot,
    OwnedWorkKind,
    OwnedWorkRegistry,
    owned_work_checkpoint,
    owned_work_commit_boundary,
)
from .serialization import fingerprint_value


def _identity(request: EvaluationRenderRequest) -> str:
    if not isinstance(request, EvaluationRenderRequest):
        raise TypeError("request must be an EvaluationRenderRequest")
    selection = request.selection
    payload = {
        "generation": request.publication_generation,
        "selection": selection.to_dict(),
        "selection_type": type(selection).__name__,
        "trainer_identity": request.trainer_identity,
        "split_specification_fingerprint": request.split_specification_fingerprint,
        "split_epoch_revision": request.split_epoch_revision,
        "split": request.split,
    }
    return f"evaluation_render:{fingerprint_value(payload)}"


def begin(
    registry: OwnedWorkRegistry, request: EvaluationRenderRequest
) -> OwnedOperationSnapshot:
    """Reserve one request-bound operation before its worker is scheduled."""
    return registry.begin(
        OwnedWorkKind.EVALUATION,
        cancellable=True,
        stage="Queued evaluation render",
        command_identity=_identity(request),
    )


def run(
    registry: OwnedWorkRegistry,
    publish: Callable[[EvaluationRenderRequest], EvaluationRenderPublication],
    operation_id: str,
    request: EvaluationRenderRequest,
) -> EvaluationRenderPublication:
    """Claim, render, verify, and terminate one exact operation identity."""
    identity = _identity(request)
    operation_id = str(operation_id or "").strip()
    if not operation_id:
        raise ValueError("operation_id must be non-empty")
    with registry.claim(
        operation_id,
        kind=OwnedWorkKind.EVALUATION,
        command_identity=identity,
    ):
        owned_work_checkpoint("Preparing evaluation render")
        publication = publish(request)
        owned_work_checkpoint("Verifying evaluation render")
        if (
            not isinstance(publication, EvaluationRenderPublication)
            or publication.request != request
            or publication.generation != request.publication_generation
            or publication.operation_id is not None
            or not publication.split_specification_fingerprint
            or publication.split_epoch_revision is None
        ):
            raise TypeError(
                "Evaluation render returned an invalid publication identity"
            )
        owned_work_commit_boundary("Finalizing evaluation render")
        publication = replace(
            publication,
            operation_id=operation_id,
        )
        registry.complete(operation_id)
    return publication
