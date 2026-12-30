"""Unified owned-work lifecycle for saliency publication and native rendering."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from .owned_work import (
    OwnedOperationCancelledError,
    OwnedOperationSnapshot,
    OwnedWorkKind,
    OwnedWorkRegistry,
    owned_work_checkpoint,
)
from .saliency_render import (
    SaliencyRenderPublication,
    SaliencyRenderRequest,
    normalized_saliency_render_publication,
)
from .serialization import fingerprint_value


def _identity(request: SaliencyRenderRequest) -> str:
    if not isinstance(request, SaliencyRenderRequest):
        raise TypeError("request must be a SaliencyRenderRequest")
    payload = {
        "generation": request.publication_generation,
        "run": request.run.to_dict(),
        "run_type": type(request.run).__name__,
        "method": request.method,
        "normalize": request.normalize,
        "view": request.view,
        "subject_id": request.subject_id,
    }
    return f"saliency_render:{fingerprint_value(payload)}"


def begin(
    registry: OwnedWorkRegistry, request: SaliencyRenderRequest
) -> OwnedOperationSnapshot:
    return registry.begin(
        OwnedWorkKind.RENDER,
        cancellable=True,
        stage="Queued saliency render",
        command_identity=_identity(request),
    )


def prepare_variants(
    registry: OwnedWorkRegistry,
    publish: Callable[[SaliencyRenderRequest], SaliencyRenderPublication],
    operation_id: str,
    request: SaliencyRenderRequest,
    *,
    include_normalized: bool,
) -> tuple[SaliencyRenderPublication, SaliencyRenderPublication | None]:
    """Prepare raw and optional normalized data inside one owned operation."""
    operation_id = str(operation_id or "").strip()
    with registry.claim(
        operation_id,
        kind=OwnedWorkKind.RENDER,
        command_identity=_identity(request),
    ):
        raw_request = replace(request, normalize=False)
        owned_work_checkpoint("Preparing saliency render data")
        raw_publication = publish(raw_request)
        if (
            not isinstance(raw_publication, SaliencyRenderPublication)
            or raw_publication.request != raw_request
            or raw_publication.generation != raw_request.publication_generation
        ):
            raise TypeError("Saliency render publication identity is invalid")
        raw_publication = replace(
            raw_publication,
            operation_id=operation_id,
        )
        normalized_publication = None
        if include_normalized:
            owned_work_checkpoint("Normalizing saliency render data")
            normalized_publication = normalized_saliency_render_publication(
                raw_publication
            )
            owned_work_checkpoint("Saliency normalization ready")
        owned_work_checkpoint("Rendering saliency canvas")
        return raw_publication, normalized_publication


def finish(
    registry: OwnedWorkRegistry, operation_id: str, phase: str, *, message: str = ""
) -> None:
    """Publish the native generation's exact terminal outcome."""
    operation_id = str(operation_id or "").strip()
    snapshot = registry.snapshot(operation_id)
    if snapshot.phase.terminal:
        return
    if snapshot.cancel_requested or phase == "cancelled":
        registry.finish_cancelled(operation_id)
    elif phase == "completed":
        registry.complete(operation_id)
    elif phase == "failed":
        registry.fail(operation_id, message=message or "Render failed")
    else:
        raise ValueError("render terminal phase is invalid")


def enter_commit(registry: OwnedWorkRegistry, operation_id: str) -> bool:
    """Atomically admit a native canvas commit or terminalize cancellation."""
    operation_id = str(operation_id or "").strip()
    try:
        registry.enter_commit(
            operation_id,
            "Committing saliency canvas",
        )
    except OwnedOperationCancelledError:
        registry.finish_cancelled(operation_id)
        return False
    return True
