"""Recommendation input for the settings dialog and its sidebar entrypoint."""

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
