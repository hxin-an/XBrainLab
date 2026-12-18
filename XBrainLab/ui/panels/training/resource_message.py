"""Render the backend resource estimate without evaluating a second risk policy."""

from XBrainLab.backend.application.resource_guard import (
    RISK_BLOCKING,
    RISK_SAFE,
    RISK_UNKNOWN,
    RISK_WARNING,
    ResourceChecker,
)
from XBrainLab.backend.application.resource_preflight import ResourcePreflightView


def training_resource_message(
    result: ResourcePreflightView,
) -> str:
    model_name = result.model_name or "Unknown"
    batch_size = result.batch_size
    gpu_name = result.vram.gpu_name
    risk_level = result.risk_level
    risk_label = _risk_label(risk_level)
    message_title = str(
        next(iter(result.issues or result.warnings or result.unknowns), "")
        or result.message
        or result.vram.message
        or "Training resource check"
    )
    message_title = message_title.splitlines()[0]

    lines = [
        message_title,
        "",
        f"Model: {model_name}",
        f"Batch size: {batch_size if batch_size is not None else 'Unknown'}",
    ]
    if gpu_name:
        lines.append(f"GPU: {gpu_name}")
    lines.append(f"Risk level: {risk_label}")
    for title, unit, estimate in (
        ("RAM", "RAM", result.dataset_ram),
        ("GPU memory", "VRAM", result.vram),
    ):
        required = ResourceChecker.format_memory_size(estimate.required_memory_bytes)
        available = ResourceChecker.format_memory_size(estimate.available_memory_bytes)
        lines.extend(
            [
                "",
                title,
                f"Estimated {unit} required: {required}",
                f"Available {unit}: {available}",
                f"{unit} risk level: {_risk_label(estimate.risk_level)}",
            ]
        )
    reasons = _unknown_reasons(result)
    if reasons:
        lines.extend(["", "Why the estimate is unknown:"])
        lines.extend(f"- {reason}" for reason in reasons)
    suggestions = list(result.suggestions)
    suggestions.extend(result.dataset_ram.suggestions)
    suggestions.extend(result.vram.suggestions)
    unique_suggestions = list(dict.fromkeys(str(item) for item in suggestions))
    if unique_suggestions:
        lines.extend(["", "Suggestions:"])
        lines.extend(f"- {suggestion}" for suggestion in unique_suggestions)
    return "\n".join(lines)


def _risk_label(risk_level: str) -> str:
    return {
        RISK_BLOCKING: "Too large",
        RISK_WARNING: "Warning",
        RISK_UNKNOWN: "Unknown",
        RISK_SAFE: "Safe",
    }.get(str(risk_level), "Unknown")


def _unknown_reasons(
    result: ResourcePreflightView,
) -> list[str]:
    reasons: list[str] = []
    if result.dataset_ram.risk_level == RISK_UNKNOWN:
        reasons.append("Available system RAM could not be read.")

    reason = result.vram.reason or result.reason
    if reason == "application_preflight_unavailable":
        reasons.append(
            "The current ApplicationService configuration could not be read "
            "after one retry."
        )
    elif reason == "missing_training_option":
        reasons.append("Training settings have not been saved.")
    elif result.vram.risk_level == RISK_UNKNOWN:
        if result.vram.gpu_index is not None:
            reasons.append("GPU memory could not be read for the selected device.")
        else:
            reasons.append("CUDA did not report available GPU memory.")
    return reasons
