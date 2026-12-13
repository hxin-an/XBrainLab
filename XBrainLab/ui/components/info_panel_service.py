"""Service for coordinating AggregateInfoPanel updates across the application."""

from __future__ import annotations

import weakref
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

from PyQt6 import sip
from PyQt6.QtCore import QObject

from XBrainLab.backend.application import ApplicationViewPublication
from XBrainLab.backend.utils.logger import logger


class InfoPanelService:
    """Project each revision once and replay its summary to newly opened panels."""

    def __init__(self) -> None:
        self._listeners: weakref.WeakSet = weakref.WeakSet()
        self._summary: Mapping[str, str | None] = MappingProxyType({})

    def register(self, panel) -> None:
        self._listeners.add(panel)
        self._render(panel, self._summary)

    def render_publication(self, publication: ApplicationViewPublication) -> bool:
        if not isinstance(publication, ApplicationViewPublication):
            return False
        rendered = True
        try:
            summary = MappingProxyType(
                summary_values(
                    publication.data_summary_rows if publication.usable else None
                )
            )
        except Exception:
            logger.exception("Aggregate Information projection failed")
            summary = MappingProxyType({})
            rendered = False
        self._summary = summary
        for panel in list(self._listeners):
            if not self._render(panel, summary):
                rendered = False
        return rendered

    def _render(self, panel, summary: Mapping[str, str | None]) -> bool:
        if self._is_deleted_qobject(panel):
            self._listeners.discard(panel)
            return True
        try:
            panel.render_summary(summary)
        except Exception as exc:
            if isinstance(exc, RuntimeError) and self._is_deleted_qobject(panel):
                self._listeners.discard(panel)
                return True
            logger.exception("Aggregate Information render failed")
            return False
        return True

    @staticmethod
    def _is_deleted_qobject(panel: Any) -> bool:
        if not isinstance(panel, QObject):
            return False
        try:
            return bool(sip.isdeleted(panel))
        except (RuntimeError, TypeError):
            return False


def summary_values(rows: Sequence[Mapping[str, Any]] | None) -> dict[str, str | None]:
    """Summarize active publication rows without reading live EEG objects."""
    if not rows:
        return {}
    subjects: set[str] = set()
    sessions: set[str] = set()
    classes_set: set[str] = set()
    total_epochs = 0
    total_events = 0
    for row in rows:
        if not isinstance(row, Mapping):
            return {}
        if subject := _available_text(row.get("subject")):
            subjects.add(subject)
        if session := _available_text(row.get("session")):
            sessions.add(session)
        epochs = row.get("epochs_length")
        if isinstance(epochs, int) and not isinstance(epochs, bool):
            total_epochs += max(0, epochs)
        event = row.get("event")
        if not isinstance(event, Mapping):
            continue
        labels = event.get("labels")
        if isinstance(labels, list):
            classes_set.update(str(label) for label in labels)
        count = event.get("count")
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            total_events += count

    first = rows[0]
    is_raw = first.get("is_raw") is True
    sample_rate = _number_or_none(first.get("sampling_frequency"))
    epoch_samples = _number_or_none(first.get("epoch_duration_samples"))
    duration = (
        _format_measurement(round(epoch_samples / sample_rate, 2), "s")
        if not is_raw
        and sample_rate is not None
        and sample_rate > 0
        and epoch_samples is not None
        else None
    )
    tmin_value = _number_or_none(first.get("tmin"))
    highpass = _number_or_none(first.get("highpass"))
    lowpass = _number_or_none(first.get("lowpass"))
    channels = first.get("n_channels")
    return {
        "Type": "Continuous EEG" if is_raw else "Epochs",
        "EEG files": str(len(rows)),
        "Subjects": str(len(subjects)) if subjects else None,
        "Sessions": str(len(sessions)) if sessions else None,
        "EEG epochs": (str(total_epochs) if not is_raw and total_epochs > 0 else None),
        "EEG events": str(total_events) if total_events else None,
        "Channels": str(channels) if _positive_number(channels) else None,
        "Sampling rate": (
            _format_measurement(sample_rate, "Hz")
            if _positive_number(sample_rate)
            else None
        ),
        "EEG epoch start": (
            _format_measurement(tmin_value, "s")
            if not is_raw and tmin_value is not None
            else None
        ),
        "EEG epoch duration": duration,
        "High-pass filter": _format_measurement(highpass, "Hz"),
        "Low-pass filter": _format_measurement(lowpass, "Hz"),
        "Training classes": str(len(classes_set)) if classes_set else None,
    }


def _number_or_none(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _available_text(value: object) -> str:
    text = str(value or "").strip()
    return "" if text.casefold() in {"", "-", "none", "unknown", "n/a"} else text


def _positive_number(value: object) -> bool:
    try:
        return float(str(value)) > 0
    except (TypeError, ValueError):
        return False


def _format_measurement(number: float | None, unit: str) -> str | None:
    if number is None:
        return None
    text = str(int(number)) if number.is_integer() else f"{number:g}"
    return f"{text} {unit}"
