"""Decode recording hints before combining reviewed epoch timing and labels."""

from __future__ import annotations

import contextlib
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import chain
from numbers import Number, Real
from typing import Any, Literal

import numpy as np

from XBrainLab.backend.event_semantics import (
    event_code_sort_key,
    internal_event_aliases,
    sorted_event_codes,
)
from XBrainLab.backend.utils.check import finite_float_or_none

from .errors import PreconditionError

_SourceKind = Literal["internal", "bids", "external"]
_DurationStatus = Literal["invalid", "unknown", "zero", "positive"]


@dataclass(frozen=True)
class _DurationEvidence:
    stats: dict[str, Any]
    minimum: float | None
    maximum: float | None
    different_ranges: bool
    bids_status: _DurationStatus | None


@dataclass(frozen=True)
class _RecordingEvents:
    names: frozenset[str]
    # Absent aliases inherit the reviewed defaults. An explicit empty map does not.
    aliases: dict[str, str] | None
    internal_classes: Mapping[str, str]

    def consistent(
        self, aliases: dict[str, str], targets: set[str], labels: set[str]
    ) -> bool:
        # Only compare raw codes that this recording actually exposes. External
        # imports may already have replaced raw codes with semantic class names.
        codes = self.names & targets & self.internal_classes.keys()
        expected = internal_event_aliases(codes, self.internal_classes)
        if any(aliases.get(code, code) != label for code, label in expected.items()):
            return False
        return bool(aliases) or (
            not self.names.isdisjoint(labels)
            and self.names.isdisjoint(targets - labels)
        )


def event_label_aliases(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    aliases: dict[str, str] = {}
    for raw_event, display_label in value.items():
        event_name = str(raw_event).strip()
        label_name = str(display_label).strip()
        if event_name and label_name and event_name != label_name:
            aliases[event_name] = label_name
    return aliases


@dataclass(frozen=True)
class EpochHints:
    """One interpretation of all selected recordings, including incomplete reads."""

    available_events: list[dict[str, Any]]
    recordings: tuple[_RecordingEvents, ...]
    sampling_frequencies: list[float]
    hint_count: int
    read_failed: bool
    source: str
    source_kind: _SourceKind | None
    placement_method: str
    label_field: str
    time_field: str
    duration_field: str
    duration: _DurationEvidence
    recommended_events: list[str]
    semantic_errors: list[str]

    def aliases_by_source(
        self, handoff: Mapping[str, Any], defaults: dict[str, str]
    ) -> list[dict[str, str]] | None:
        """Apply exactly the per-run meanings admitted with this timing evidence."""
        mappings = [
            item.aliases if item.aliases is not None else defaults
            for item in self.recordings
        ]
        if handoff.get("run_dependent_mapping") is True:
            labels = {
                str(name).strip() for name in handoff.get("usable_class_labels", [])
            }
            labels.discard("")
            targets = {name.strip() for name in handoff.get("default_epoch_events", [])}
            for source, aliases in zip(self.recordings, mappings, strict=True):
                if not source.consistent(aliases, targets, labels):
                    raise PreconditionError(
                        "Creating EEG epochs is unavailable because reviewed "
                        "per-recording class labels are incomplete. Review each "
                        "run's event meanings again."
                    )
        return mappings if any(mappings) else None


def read_epoch_hints(recordings: list[Any], *, key: str) -> EpochHints:
    events, names_by_source = _available_events(recordings)
    hints: list[dict[str, Any]] = []
    sources: list[_RecordingEvents] = []
    read_failed = False
    for data, names in zip(recordings, names_by_source, strict=True):
        getter = getattr(data, "get_runtime_detail", None)
        try:
            hint = getter(key) if callable(getter) else None
        except Exception:
            read_failed = True
            hint = None
        aliases = None
        classes = {}
        if isinstance(hint, dict) and hint:
            hints.append(hint)
            if hint.get("placement_method") == "internal_events" and isinstance(
                hint.get("class_map"), dict
            ):
                classes = hint["class_map"]
            if "event_label_aliases" in hint:
                aliases = event_label_aliases(hint["event_label_aliases"])
        sources.append(_RecordingEvents(names, aliases, classes))

    def common(field: str) -> str:
        values = {str(hint.get(field) or "").strip() for hint in hints}
        values.discard("")
        return values.pop() if len(values) == 1 else ""

    source = common("source")
    placement = common("placement_method")
    kind = _source_kind(source, placement)
    time_field = common("time_field")
    duration_field = common("duration_field")
    return EpochHints(
        available_events=events,
        recordings=tuple(sources),
        sampling_frequencies=sampling_frequencies_hz(recordings),
        hint_count=len(hints),
        read_failed=read_failed,
        source=source,
        source_kind=kind,
        placement_method=placement,
        label_field=common("label_field"),
        time_field=time_field,
        duration_field=duration_field,
        duration=_duration_evidence(
            hints, bids=kind == "bids" and placement == "interval"
        ),
        recommended_events=_recommended_events(hints, {row["name"] for row in events}),
        semantic_errors=_semantic_errors(
            hints, source, placement, time_field, duration_field
        ),
    )


def _source_kind(source: str, placement: str) -> _SourceKind | None:
    source = source.casefold()
    if "bids" in source and "event" in source:
        return "bids"
    if placement == "internal_events" and "inside eeg" in source:
        return "internal"
    if source and placement in {"eeg_event", "event_code", "interval", "time_field"}:
        return "external"
    return None


def _semantic_errors(
    hints: list[dict[str, Any]],
    source: str,
    placement: str,
    time_field: str,
    duration_field: str,
) -> list[str]:
    errors: set[str] = set()
    all_bids = True
    for hint in hints:
        method = str(hint.get("placement_method") or "").strip()
        kind = _source_kind(str(hint.get("source") or "").strip(), method)
        all_bids &= kind == "bids"
        if kind is None or not method:
            errors.add("label source or event placement is incomplete")
        elif kind == "bids" and method == "interval":
            if not str(hint.get("time_field") or "").strip():
                errors.add("BIDS event onset field is missing")
            elif not str(hint.get("duration_field") or "").strip():
                errors.add("BIDS event duration field is missing")
    if len(hints) > 1:
        errors.update(
            f"selected recordings disagree about {field}"
            for field, value in (("source", source), ("placement method", placement))
            if not value
        )
        if all_bids and not time_field:
            errors.add("selected BIDS runs disagree about time field")
        if all_bids and not duration_field:
            errors.add("selected BIDS runs disagree about duration field")
    return sorted(errors, key=str.casefold)


def _recommended_events(
    hints: list[dict[str, Any]], event_names: set[str]
) -> list[str]:
    # Preserve reviewed order for one run. Across runs, retain every alias,
    # including different class names for the same raw event code.
    maps = [
        mapping
        for hint in hints
        if isinstance((mapping := hint.get("class_map")), dict)
    ]
    extra = (value for hint in hints for value in hint.get("recommended_events") or [])
    if len(hints) > 1:
        pairs = sorted(
            {
                (str(code).strip(), str(name).strip())
                for mapping in maps
                for code, name in mapping.items()
                if str(code).strip() and str(name).strip()
            },
            key=lambda pair: (pair[0].casefold(), pair[1].casefold()),
        )
        classes: dict[str, str] = {}
        for code, name in pairs:
            classes.setdefault(code, name)
        aliases = (name for mapping in maps for name in mapping.values())
        recommended = sorted_event_codes(chain(aliases, extra))
    else:
        classes = maps[0] if maps else {}
        recommended = list(extra)
    candidates = (value for code, name in classes.items() for value in (name, code))
    names = (str(value).strip() for value in chain(candidates, recommended))
    return list(dict.fromkeys(name for name in names if name in event_names))


def _count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if isinstance(value, Number) and value != number:
        return None
    return number if number >= 0 else None


def _bids_duration_status(
    hint: dict[str, Any],
    numeric: int | None,
    minimum: float | None,
    maximum: float | None,
) -> _DurationStatus:
    """Check each recording independently before combining duration evidence."""
    total = _count(hint.get("placement_event_count"))
    missing = _count(hint.get("unknown_duration_count"))
    if not total or missing is None or numeric is None or numeric + missing != total:
        return "invalid"
    if numeric:
        if minimum is None or maximum is None or minimum < 0 or maximum < minimum:
            return "invalid"
        if not missing:
            return "positive" if maximum > 0 else "zero"
    elif minimum is not None or maximum is not None:
        return "invalid"
    return "unknown"


def _duration_evidence(hints: list[dict[str, Any]], *, bids: bool) -> _DurationEvidence:
    rows: list[Mapping[str, Any]] = []
    statuses: set[_DurationStatus] = set()
    ranges: set[tuple[float | None, float | None]] = set()
    numeric_count = 0
    for hint in hints:
        stats = hint.get("duration_stats")
        if not isinstance(stats, Mapping):
            if bids:
                statuses.add("invalid")
            continue
        rows.append(stats)
        minimum = finite_float_or_none(stats.get("min"))
        maximum = finite_float_or_none(stats.get("max"))
        numeric = _count(stats.get("numeric_count", 0))
        if bids:
            statuses.add(_bids_duration_status(hint, numeric, minimum, maximum))
        ranges.add((minimum, maximum))
        numeric_count += numeric or 0
    minimum = min((low for low, _ in ranges if low is not None), default=None)
    maximum = max((high for _, high in ranges if high is not None), default=None)
    complete_ranges = {pair for pair in ranges if None not in pair}
    priority: tuple[_DurationStatus, ...] = ("invalid", "unknown", "positive", "zero")
    status = min(statuses, key=priority.index, default=None)

    # A single recording keeps all original diagnostic fields for the receipt.
    result: dict[str, Any] = {}
    if rows and len(hints) == 1:
        result = dict(rows[0])
    elif rows:
        result = {"numeric_count": numeric_count, "min": minimum, "max": maximum}
        result.update(_duration_counts(rows))
    return _DurationEvidence(result, minimum, maximum, len(complete_ranges) > 1, status)


def _duration_counts(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Keep absent optional diagnostics distinct from a reviewed zero count."""
    result: dict[str, Any] = {}
    if any("row_count" in row for row in rows):
        result["row_count"] = sum(_count(row.get("row_count")) or 0 for row in rows)
    counts: Counter[str] = Counter()
    for row in rows:
        frequencies = row.get("value_counts")
        if isinstance(frequencies, dict):
            for value, count in frequencies.items():
                counts[str(value)] += _count(count) or 0
    if counts:
        result["value_counts"] = dict(sorted(counts.items()))
    return result


def _available_events(
    data_list: list[Any],
) -> tuple[list[dict[str, Any]], list[frozenset[str]]]:
    counts: Counter[str] = Counter()
    names_by_source: list[frozenset[str]] = []
    unknown_count_names: set[str] = set()
    for data in data_list:
        names: set[str] = set()
        with contextlib.suppress(Exception):
            events, event_id = data.get_event_list()
            if not isinstance(event_id, Mapping):
                event_id = {}
            by_code = _event_counts(events)
            for name, event_code in event_id.items():
                event_name = str(name).strip()
                if not event_name:
                    continue
                names.add(event_name)
                if by_code is None:
                    unknown_count_names.add(event_name)
                else:
                    counts[event_name] += by_code[event_code]
        names_by_source.append(frozenset(names))
    rows = [
        {"name": name, "count": None if name in unknown_count_names else counts[name]}
        for name in sorted(counts.keys() | unknown_count_names, key=event_code_sort_key)
    ]
    return rows, names_by_source


def _event_counts(events: Any) -> Counter[int] | None:
    """Count a recording once, preserving unknown counts for unreadable events."""
    try:
        array = np.asarray(events)
        if array.ndim == 2 and array.shape[1] >= 3:
            return Counter(array[:, -1])
    except Exception:
        return None
    return None


def sampling_frequencies_hz(data_list: list[Any]) -> list[float]:
    return sorted(
        {
            rate
            for data in data_list
            if (rate := _sampling_frequency_hz(data)) is not None
        }
    )


def _sampling_frequency_hz(data: Any) -> float | None:
    getter = getattr(data, "get_sfreq", None)
    if callable(getter):
        with contextlib.suppress(Exception):
            value = _real_sampling_frequency(getter())
            if value is not None:
                return value

    get_mne = getattr(data, "get_mne", None)
    if not callable(get_mne):
        return None
    with contextlib.suppress(Exception):
        mne_data = get_mne()
        info = getattr(mne_data, "info", None)
        if info is not None:
            value = _real_sampling_frequency(info["sfreq"])
            if value is not None:
                return value
    return None


def _real_sampling_frequency(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    number = finite_float_or_none(value)
    return number if number is not None and number > 0 else None


def sampling_frequency_warning(sampling_frequencies_hz: list[float]) -> str:
    if len(sampling_frequencies_hz) <= 1:
        return ""
    frequencies = ", ".join(
        f"{frequency:g} Hz" for frequency in sampling_frequencies_hz
    )
    return (
        "Selected EEG files use different sampling frequencies "
        f"({frequencies}). Resample them to one shared rate before creating epochs."
    )
