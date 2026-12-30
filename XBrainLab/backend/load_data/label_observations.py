"""Inspect label columns and summarize a single guarded carrier in source order."""

from __future__ import annotations

import contextlib
import csv
import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from itertools import zip_longest
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
from scipy.io import loadmat

from . import parsed_cache
from .bids_resources import is_bids_events_name
from .event_loader import (
    timestamp_row_duration,
    timestamp_row_timing,
    timestamp_rows_from_sample_index,
)
from .event_values import EventValueRules, normalized_raw_value
from .label_loader import (
    INTERVAL_END_FIELDS,
    mat_label_values,
    resolve_label_column,
    timestamp_duration_value,
)
from .resource_reader import AdmittedRecordingBounds


class CarrierFields(NamedTuple):
    labels: list[str]
    anchors: list[str]
    times: list[str]
    event_codes: list[str]
    durations: list[str]
    bids_columns: list[str]


def _carrier_fields(path: Path, mat: dict[str, Any]) -> CarrierFields:
    """Derive all candidate roles from one ordered header or variable list."""
    suffix = path.suffix.lower()
    if suffix == ".mat":
        variables = _mat_variables(mat)

        def matching(*tokens: str) -> list[str]:
            return [
                name
                for name in variables
                if any(token in name.lower() for token in tokens)
            ]

        return CarrierFields(
            labels=variables,
            anchors=matching("onset", "cue", "trial", "sample", "event", "time"),
            times=matching("onset", "cue", "trial", "sample", "time", "latency"),
            event_codes=matching("event", "code", "marker", "trigger", "stim"),
            durations=matching("duration", "dur", "end", "offset", "stop"),
            bids_columns=[],
        )
    if suffix == ".txt":
        return CarrierFields(["line label sequence"], ["trial order"], [], [], [], [])
    return CarrierFields([], [], [], [], [], [])


def _tabular_fields(columns: list[str], *, bids: bool) -> CarrierFields:
    anchors = {
        "onset",
        "sample",
        "time",
        "timestamp",
        "latency",
        "trial",
        "trial_index",
        "index",
    }
    preferred_labels = {
        "trial_type",
        "value",
        "label",
        "labels",
        "class",
        "classlabel",
        "classlabels",
        "class_label",
        "class_labels",
        "target",
        "condition",
        "event",
        "marker",
        "code",
        "stimulus",
        "hed",
    }
    event_codes = {
        "event_code",
        "event",
        "code",
        "value",
        "marker",
        "marker_code",
        "trigger",
        "trigger_code",
        "stimulus",
        "stimulus_code",
    }
    durations = {"duration", "dur"} | INTERVAL_END_FIELDS

    def matching(names: set[str]) -> list[str]:
        return [column for column in columns if column.lower() in names]

    # sample_index is selectable as a time field but does not imply an anchor.
    excluded = preferred_labels | anchors | {"duration"}
    remaining = [column for column in columns if column.lower() not in excluded]
    return CarrierFields(
        labels=matching(preferred_labels) + remaining,
        anchors=matching(anchors),
        times=matching(anchors | {"sample_index"}),
        event_codes=matching(event_codes),
        durations=matching(durations),
        bids_columns=columns if bids else [],
    )


class CarrierObservations(NamedTuple):
    labels: dict[str, Any]
    anchor: dict[str, Any]
    duration: dict[str, Any]
    event_codes: dict[str, dict[str, int]]
    preview: list[dict[str, str]]


class CarrierSelection(NamedTuple):
    label: str
    anchor: str
    duration: str
    event_codes: list[str]
    time_model: str
    sample_index_base: str
    sample_index_origin: str
    granularity: str
    placement_method: str


TimingIssues = dict[str | None, str | OverflowError]


class CarrierInput(NamedTuple):
    path: Path
    fields: CarrierFields
    mat: dict[str, Any]
    header: tuple[str, ...]
    records: Iterable[dict[str, str]] | None

    def observe(
        self,
        selection: CarrierSelection,
        bounds: set[AdmittedRecordingBounds] | None,
        rules: EventValueRules,
    ) -> tuple[CarrierObservations, TimingIssues]:
        issues: TimingIssues = {}
        records = self.records
        if (
            records is not None
            and bounds is not None
            and selection.placement_method in {"time_field", "interval"}
            and (selection.duration or bounds)
        ):
            records = _review_tabular_timing(
                self.header, records, selection, bounds, issues, rules
            )
        rows = _carrier_rows(self.path, self.mat, records, selection)
        return _carrier_observations(rows), issues


@contextlib.contextmanager
def open_carrier(path: Path) -> Iterator[CarrierInput]:
    """Keep the same stream for field selection, timing and counting."""
    suffix = path.suffix.lower()
    if suffix not in {".csv", ".tsv"}:
        mat = _read_mat_preview(path) if suffix == ".mat" else {}
        yield CarrierInput(path, _carrier_fields(path, mat), mat, (), None)
        return
    with contextlib.ExitStack() as inputs:
        try:
            header, records = inputs.enter_context(
                parsed_cache.open_delimited_rows(
                    path, delimiter="\t" if suffix == ".tsv" else ","
                )
            )
        except (OSError, UnicodeDecodeError, csv.Error):
            header, records = (), iter(())
        fields = _tabular_fields(
            [column.strip() for column in header if column.strip()],
            bids=is_bids_events_name(path.name),
        )
        yield CarrierInput(path, fields, {}, header, records)


def _carrier_rows(
    path: Path,
    mat: dict[str, Any],
    records: Iterable[dict[str, str]] | None,
    selection: CarrierSelection,
) -> Iterable[tuple[Any, Any, Any]]:
    """Keep all three source columns aligned, including missing values."""
    label, anchor, duration = selection.label, selection.anchor, selection.duration
    if anchor == "trial order":
        anchor = ""
    if duration == "trial order":
        duration = ""
    suffix = path.suffix.lower()
    if records is not None:
        for row in records:
            yield row.get(label), row.get(anchor), row.get(duration)
    elif suffix == ".mat":
        # A longer numeric column still contributes to its own statistics.
        yield from zip_longest(
            _mat_values(mat, label, as_labels=True),
            _mat_values(mat, anchor),
            _mat_values(mat, duration),
        )
    elif suffix == ".txt" and label:
        with path.open("r", encoding="utf-8-sig") as handle:
            for line in handle:
                yield line, None, None


def _carrier_observations(rows: Iterable[tuple[Any, Any, Any]]) -> CarrierObservations:
    """Summarize every selected field and its paired evidence in one pass."""
    labels: Counter[str] = Counter()
    anchors: Counter[str] = Counter()
    durations: Counter[str] = Counter()
    pairs: defaultdict[str, Counter[str]] = defaultdict(Counter)
    preview: list[dict[str, str]] = []
    try:
        for raw_label, raw_anchor, raw_duration in rows:
            value = normalized_raw_value(raw_label)
            code = normalized_raw_value(raw_anchor)
            length = normalized_raw_value(raw_duration)
            if value:
                labels[value] += 1
            if code:
                anchors[code] += 1
            if length:
                durations[length] += 1
            if code and value:
                pairs[code][value] += 1
                if len(preview) < 3:
                    preview.append({"time": code, "label": value})
    except (OSError, UnicodeDecodeError, csv.Error):
        # A complete three-row sample can precede a malformed streaming tail.
        # Partial counts must never become evidence for an event decision.
        labels.clear()
        anchors.clear()
        durations.clear()
        pairs.clear()
        if len(preview) < 3:
            preview.clear()
    return CarrierObservations(
        _label_stats_from_counts(labels),
        _field_stats(anchors),
        _field_stats(durations),
        {code: _ordered_counts(pairs[code]) for code in sorted(pairs)},
        preview,
    )


def _ordered_counts(counts: Counter[str]) -> dict[str, int]:
    return {
        key: counts[key]
        for key in sorted(counts, key=lambda item: (item.casefold(), item))
    }


def _field_stats(counts: Counter[str]) -> dict[str, Any]:
    numeric_count = 0
    low = high = None
    for text, count in counts.items():
        number = numeric_value(text)
        if number is not None:
            numeric_count += count
            low = number if low is None else min(low, number)
            high = number if high is None else max(high, number)
    return {
        **_label_stats_from_counts(counts),
        "numeric_count": numeric_count,
        "min": low,
        "max": high,
    }


def _label_stats_from_counts(counts: Counter[str]) -> dict[str, Any]:
    return {"row_count": counts.total(), "value_counts": _ordered_counts(counts)}


def _review_tabular_timing(
    fields: tuple[str, ...],
    rows: Iterable[dict[str, str]],
    selection: CarrierSelection,
    bounds: set[AdmittedRecordingBounds],
    issues: TimingIssues,
    rules: EventValueRules,
) -> Iterator[dict[str, str]]:
    """Keep the first issue per label in source order until decisions are known."""
    automatic, overrides = rules.automatic, rules.overrides
    if not automatic and not overrides:
        yield from rows
        return
    label = selection.label
    try:
        duration_key = resolve_label_column(fields, selection.duration)
        anchor_key = resolve_label_column(fields, selection.anchor)
        label_key = resolve_label_column(fields, label)
    except ValueError as exc:
        # A missing field only blocks a table with retained events.
        issues[None] = str(exc)
        yield from rows
        return
    if not anchor_key or not label_key:
        yield from rows
        return
    remaining = iter(rows)
    for index, row in enumerate(remaining, start=1):
        yield row
        key = normalized_raw_value(row.get(label_key))
        override = overrides.get(key)
        keep = automatic if override is None else override.get("keep_event") is True
        if key and keep and key not in issues:
            try:
                value = timestamp_duration_value(
                    row, onset_field=anchor_key, duration_field=duration_key
                )
                _review_external_timestamp(
                    row[anchor_key],
                    value,
                    index=index,
                    selection=selection,
                    targets=bounds,
                )
            except (ValueError, OverflowError) as exc:
                # Do not retain a traceback or raise before the review has
                # discarded incomplete decisions and malformed stream tails.
                message = str(exc)
                issues[key] = (
                    OverflowError(message)
                    if isinstance(exc, OverflowError)
                    else message
                )
                if label_key == label and override is None:
                    # An implicit class observed in the exact selected column
                    # is always kept. Finish the statistics without more timing.
                    break
    yield from remaining


def _review_external_timestamp(
    onset: Any,
    duration: Any,
    *,
    index: int,
    selection: CarrierSelection,
    targets: set[AdmittedRecordingBounds],
) -> None:
    timing = {"onset": onset, "duration": timestamp_row_duration(duration, row=index)}
    for target in targets:
        seconds = timing
        if selection.time_model == "sample_index":
            origin = selection.sample_index_origin
            if origin == "absolute" and target.first_sample is None:
                continue
            (seconds,) = timestamp_rows_from_sample_index(
                [timing],
                sfreq=target.sampling_frequency_hz,
                first_samp=target.first_sample or 0,
                sample_index_base=selection.sample_index_base,
                sample_index_origin=origin,
            )
        timestamp_row_timing(
            seconds,
            row=index,
            sfreq=target.sampling_frequency_hz,
            n_times=target.sample_count,
        )


def numeric_value(text: str) -> float | None:
    """Counts already use normalized text keys for both numbers and strings."""
    try:
        numeric = float(text)
    except ValueError:
        return None
    return numeric if math.isfinite(numeric) else None


def mapping_value(
    payload: dict[str, Any],
    key: str,
) -> Any | None:
    if key in payload:
        return payload[key]
    normalized = key.lower()
    for item_key, value in payload.items():
        if str(item_key).lower() == normalized:
            return value
    return None


def _read_mat_preview(path: Path) -> dict[str, Any]:
    """Read one carrier inside its review guard. Never reuse it for apply."""
    try:
        # Squeezing can turn a higher-dimensional array into a false event table.
        payload = loadmat(str(path), struct_as_record=False)
    except Exception:
        return {}
    variables = {}
    for key, raw in payload.items():
        if key.startswith("__"):
            continue
        value = raw
        # Keep singleton cell previews without squeezing numeric dimensions.
        while (
            isinstance(value, np.ndarray) and value.dtype == object and value.size == 1
        ):
            value = value.item()
        variables[key] = value
    return variables


def _mat_values(
    mat: dict[str, Any], field: str, *, as_labels: bool = False
) -> Iterable[Any]:
    requested = str(field).strip()
    if not requested:
        return
    value = mapping_value(mat, requested)
    if value is None:
        return
    array = np.asarray(value)
    if array.dtype.names is not None or array.dtype == object:
        return
    values = mat_label_values(array) if as_labels else array.reshape(-1)
    for item in values:
        yield item.item() if hasattr(item, "item") else item


def _mat_variables(mat: dict[str, Any]) -> list[str]:
    variables: list[str] = []
    for key, value in mat.items():
        size = getattr(value, "size", 1)
        if isinstance(size, int | float) and size <= 0:
            continue
        variables.append(key)
    return sorted(variables)
