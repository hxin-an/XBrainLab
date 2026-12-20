"""Recommendation input for the settings dialog and its sidebar entrypoint."""

from XBrainLab.backend.application.resource_guard import (
    RISK_UNKNOWN,
    RISK_WARNING,
    TrainingResourcePreviewReceipt,
    TrainingResourcePreviewRequest,
    TrainingResourcePreviewResult,
)
from XBrainLab.backend.application.training_recommendation import (
    TrainingRecommendation,
    TrainingRecommendationField,
    TrainingRecommendationValues,
    TrainingSettingProvenance,
)


def recommendation(
    fingerprint: str,
    *,
    epochs: int = 50,
    batch_size: int = 32,
    learning_rate: float = 0.001,
    optimizer: str = "Adam",
    evaluation_strategy: str = "Best validation loss",
    warnings: tuple[str, ...] = (
        "These values are a conservative starting point, not a claim of best "
        "parameters.",
    ),
) -> TrainingRecommendation:
    values = TrainingRecommendationValues(
        epochs=epochs,
        batch_size=batch_size,
        learning_rate=learning_rate,
        optimizer=optimizer,
        evaluation_strategy=evaluation_strategy,
    )
    return TrainingRecommendation(
        context_fingerprint=fingerprint,
        recommended_values=values,
        values=values,
        provenance={
            field.value: TrainingSettingProvenance.RECOMMENDED
            for field in TrainingRecommendationField
        },
        reasons=(),
        warnings=warnings,
    )


def preview_request(
    publication: int, *, batch_size: int = 32, generation: int = 0
) -> TrainingResourcePreviewRequest:
    return TrainingResourcePreviewRequest(
        request_generation=generation,
        publication_generation=publication,
        model_name="EEGNet",
        model_params={},
        device="cuda:0",
        batch_size=batch_size,
        optimizer="Adam",
    )


def preview_result(
    request,
    *,
    publication,
    requested=32,
    suggested=8,
    warning=None,
    receipt_id=None,
    known=True,
):
    assert request.publication_generation == publication
    assert request.batch_size == requested
    receipt = None
    if receipt_id is not None:
        receipt = TrainingResourcePreviewReceipt(
            token=receipt_id,
            request_generation=request.request_generation,
            publication_generation=publication,
            requested_batch_size=requested,
            suggested_batch_size=suggested,
        )
    return TrainingResourcePreviewResult(
        request_generation=request.request_generation,
        publication_generation=publication,
        requested_batch_size=requested,
        suggested_batch_size=suggested,
        estimated_vram_bytes=128 * 1024**2,
        available_vram_bytes=512 * 1024**2 if known else None,
        risk_level=RISK_WARNING if known else RISK_UNKNOWN,
        vram_known=known,
        warning=warning,
        receipt=receipt,
    )
