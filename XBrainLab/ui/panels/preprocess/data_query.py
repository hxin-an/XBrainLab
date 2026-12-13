"""Detached ApplicationService reads used by the Preprocess UI."""

from __future__ import annotations

from typing import Any

from XBrainLab.backend.application import QueryStateCommand
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.application.preprocess_render import (
    DEFAULT_PREPROCESS_PREVIEW_SECONDS,
    PreprocessRenderPublication,
    PreprocessRenderRequest,
)
from XBrainLab.backend.utils.check import finite_float_or_none
from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.application_capabilities import (
    execute_application_command,
    get_application_view_publication,
    get_preprocess_render_publication,
)

PREPROCESS_RENDER_DATA_UNAVAILABLE_MESSAGE = (
    "Preprocess preview is unavailable because application state could not be read."
)


class PreprocessRenderDataUnavailableError(RuntimeError):
    """Raised when the UI cannot obtain one authoritative render publication."""


def query_preprocess_render(
    context: Any,
    *,
    publication_generation: int | None = None,
    channel_index: int,
    start_seconds: float,
    duration_seconds: float = DEFAULT_PREPROCESS_PREVIEW_SECONDS,
) -> PreprocessRenderPublication | None:
    """Return one bounded detached signal publication for the active view."""
    if publication_generation is None:
        view = get_application_view_publication(context)
        if view is None or not view.usable:
            return None
        publication_generation = view.generation
    request = PreprocessRenderRequest(
        publication_generation=publication_generation,
        channel_index=max(0, int(channel_index)),
        start_seconds=max(0.0, float(start_seconds)),
        duration_seconds=float(duration_seconds),
    )
    try:
        publication = get_preprocess_render_publication(context, request)
    except ApplicationError as error:
        raise PreprocessRenderDataUnavailableError(str(error)) from error
    except Exception as error:
        logger.error("Preprocess render publication failed.", exc_info=True)
        raise PreprocessRenderDataUnavailableError(
            PREPROCESS_RENDER_DATA_UNAVAILABLE_MESSAGE,
        ) from error
    return publication


def query_filter_sampling_rate(
    context: Any, publication_generation: int
) -> float | None:
    """Return the lowest current sampling rate from the reviewed generation."""
    try:
        result = execute_application_command(
            context,
            QueryStateCommand(query="data_lists"),
            expected_publication_generation=publication_generation,
        )
    except Exception:
        logger.warning("Filter sampling rate unavailable.", exc_info=True)
        return None
    if result is None or result.failed:
        return None
    rows = result.diagnostics.get("preprocessed_rows")
    if not isinstance(rows, list):
        return None
    rates = (
        finite_float_or_none(row.get("sampling_frequency"))
        for row in rows
        if isinstance(row, dict)
    )
    return min((rate for rate in rates if rate is not None and rate > 0), default=None)
