"""Event loader module for importing and aligning event/label data with raw EEG."""

from __future__ import annotations

import contextlib
import math
import warnings
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, NamedTuple, Protocol, cast

import mne
import numpy as np

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.utils import validate_type

_MNE_EXCLUDED_CLASS_PREFIXES = ("bad", "edge")
_MNE_ANNOTATION_TIME_TOLERANCE_SECONDS = 1e-6


def timestamp_rows_from_sample_index(
    labels: Any,
    *,
    sfreq: float,
    first_samp: int,
    sample_index_base: str,
    sample_index_origin: str,
) -> list[Any]:
    """Convert reviewed sample coordinates to recording-relative seconds."""
    if sfreq <= 0:
        raise ValueError("EEG sample frequency is required for sample-index labels.")
    if not isinstance(labels, list):
        raise ValueError("Sample-index labels must be timestamp row records.")
    base = str(sample_index_base).strip().lower()
    origin = str(sample_index_origin).strip().lower()
    if base not in {"zero_based", "one_based"} or origin not in {
        "recording_relative",
        "absolute",
    }:
        raise ValueError(
            "Sample-index labels require an explicit zero/one-based and "
            "recording-relative/absolute contract.",
        )
    base_offset = 1 if base == "one_based" else 0
    converted: list[Any] = []
    for row_index, item in enumerate(labels, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Sample-index label row {row_index} is not a record.")
        row = dict(item)
        try:
            raw_sample = float(row["onset"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Sample-index label row has no numeric sample.") from exc
        if not math.isfinite(raw_sample) or not raw_sample.is_integer():
            raise ValueError(
                "Sample-index label row must contain a finite integer sample.",
            )
        normalized_sample = int(raw_sample) - base_offset
        absolute_sample = (
            first_samp + normalized_sample
            if origin == "recording_relative"
            else normalized_sample
        )
        row["onset"] = (absolute_sample - first_samp) / sfreq
        if "duration" in row and row["duration"] not in (None, ""):
            try:
                row["duration"] = float(row["duration"]) / sfreq
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "Sample-index label row has non-numeric duration.",
                ) from exc
        converted.append(row)
    return converted


def timestamp_onset_exceeds_recording(
    onset: float, *, sfreq: float, n_times: int
) -> bool:
    """Apply the stored last-sample boundary shared by review and placement."""
    last_sample_time = (n_times - 1) / sfreq
    tolerance = max(1e-12, 1.0 / sfreq * 1e-9)
    return onset > last_sample_time + tolerance


def timestamp_interval_exceeds_recording(
    onset: float, duration: float, *, sfreq: float, n_times: int
) -> bool:
    """Reject numeric overruns and intervals MNE would crop at attachment.

    MNE crop compares separately microsecond-rounded onset and duration against
    last-sample time plus one sample. This checks representability, not a rewrite
    of the literal source values or a waiver of attachment's row-count checks.
    """
    tolerance = min(_MNE_ANNOTATION_TIME_TOLERANCE_SECONDS, 0.5 / sfreq)
    return onset + duration > n_times / sfreq + tolerance or timedelta(
        seconds=onset
    ) + timedelta(seconds=duration) > timedelta(
        seconds=(n_times - 1) / sfreq + 1.0 / sfreq
    )


class _AnnotationSnapshotSource(Protocol):
    def copy(self) -> mne.Annotations: ...


def _require_equal_annotation_counts(
    applied: mne.Annotations,
    expected: mne.Annotations,
) -> None:
    if len(applied) != len(expected):
        raise ValueError(
            "MNE timestamp annotation commit produced a row-count mismatch.",
        )


_TimestampKey = tuple[float, float, str, tuple[str, ...], str, bool]


@dataclass(frozen=True)
class _TimestampRow:
    """One normalized external timestamp row before MNE attachment."""

    source_index: int
    onset: float
    duration: float
    raw_label: str
    description: str
    ch_names: tuple[str, ...]
    use_as_class: bool

    def annotation(self) -> _Annotation:
        return _Annotation(self.description, self.ch_names, self.onset, self.duration)

    def exact_key(self) -> _TimestampKey:
        return (*self.annotation().key(), self.raw_label, self.use_as_class)


def _normalize_label_value(value: Any) -> Any:
    """Convert NumPy scalars to Python scalars for robust dict/set usage."""
    if isinstance(value, np.generic):
        return value.item()
    return value


def _coerce_event_code(value: Any) -> int | None:
    """Preserve integer-like labels as event IDs when possible."""
    if isinstance(value, (int, np.integer)) and not isinstance(value, bool):
        return int(value)

    if isinstance(value, (float, np.floating)):
        float_value = float(value)
        if float_value.is_integer():
            return int(float_value)
        return None

    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            with contextlib.suppress(ValueError):
                return int(stripped)

    return None


class _Annotation(NamedTuple):
    """MNE fields in semantic comparison order, with unrounded times."""

    description: str
    ch_names: tuple[str, ...]
    onset: float
    duration: float

    def merge_order(
        self, source_rank: int
    ) -> tuple[float, int, float, str, tuple[str, ...]]:
        return self.onset, source_rank, self.duration, self.description, self.ch_names

    def key(self) -> tuple[float, float, str, tuple[str, ...]]:
        return (
            round(self.onset, 12),
            round(self.duration, 12),
            self.description,
            self.ch_names,
        )


def _annotation_rows(
    annotations: mne.Annotations, *, first_time: float = 0.0
) -> Iterator[_Annotation]:
    for index, (onset, duration, description) in enumerate(
        zip(
            annotations.onset,
            annotations.duration,
            annotations.description,
            strict=True,
        )
    ):
        yield _Annotation(
            str(description),
            tuple(str(name) for name in annotations.ch_names[index]),
            float(onset) - first_time,
            float(duration),
        )


def _merge_external_annotations(
    *,
    existing: mne.Annotations,
    external: mne.Annotations,
) -> mne.Annotations:
    """Merge external labels with existing acquisition annotations.

    External labels are authoritative for the generated event array, while all
    existing annotations remain available as recording context. Exact duplicate
    reviewed rows have already been removed before this boundary, so every
    external annotation must remain even when two distinct source rows normalize
    to the same MNE description. Existing acquisition annotations are de-duplicated
    against those external annotation keys. Rows sort by onset with external
    labels first, then duration, description, channel names, and original position.
    """
    ranked: list[tuple[int, _Annotation]] = []
    seen_keys: set[tuple[float, float, str, tuple[str, ...]]] = set()
    for rank, source in enumerate((external, existing)):
        for row in _annotation_rows(source):
            key = row.key()
            if rank == 1 and key in seen_keys:
                continue
            seen_keys.add(key)
            ranked.append((rank, row))

    # Stable sorting preserves source order for otherwise identical rows.
    ranked.sort(key=lambda pair: pair[1].merge_order(pair[0]))
    return mne.Annotations(
        onset=[row.onset for _, row in ranked],
        duration=[row.duration for _, row in ranked],
        description=[row.description for _, row in ranked],
        orig_time=existing.orig_time or external.orig_time,
        ch_names=[row.ch_names for _, row in ranked],
    )


def _annotation_snapshot(
    raw_mne: Any,
    *,
    fallback: mne.Annotations | None = None,
) -> mne.Annotations:
    """Copy attached MNE annotations, or a known-safe fallback for adapters."""
    annotations = getattr(raw_mne, "annotations", None)
    if isinstance(annotations, mne.Annotations):
        return cast(_AnnotationSnapshotSource, annotations).copy()
    if fallback is not None:
        return fallback.copy()
    return mne.Annotations([], [], [])


def _set_attached_annotations(raw_mne: Any, annotations: mne.Annotations) -> None:
    """Attach an annotation snapshot without shifting first-sample onsets twice."""
    payload = annotations
    first_time = float(getattr(raw_mne, "first_time", 0.0) or 0.0)
    if annotations.orig_time is None and first_time:
        payload = mne.Annotations(
            onset=np.asarray(annotations.onset, dtype=float) - first_time,
            duration=annotations.duration,
            description=annotations.description,
            orig_time=None,
            ch_names=annotations.ch_names,
        )
    raw_mne.set_annotations(payload)


def _timestamp_description(
    item: dict[str, Any],
    *,
    mapped_label: Any,
) -> tuple[str, bool]:
    raw_label = str(item.get("label") or "").strip()
    use_as_class_value = item.get("use_as_class", True)
    if not isinstance(use_as_class_value, bool):
        raise ValueError("Timestamp label row has no explicit class-use decision.")
    use_as_class = use_as_class_value
    role = str(item.get("role") or "unknown").strip().casefold()
    if use_as_class:
        description = str(item.get("class_name") or mapped_label).strip()
        if not description:
            raise ValueError("Timestamp class description cannot be empty.")
        if description.casefold().startswith(_MNE_EXCLUDED_CLASS_PREFIXES):
            raise ValueError(
                "MNE excludes class description prefixes Bad* and Edge*: "
                f"{description}.",
            )
        return description, True
    token = str(item.get("description") or raw_label or mapped_label).strip()
    if not token:
        raise ValueError("Timestamp annotation description cannot be empty.")
    if role == "artifact":
        return f"BAD_artifact/{token}", False
    if role == "boundary":
        return f"BAD_boundary/{token}", False
    semantic_role = role if role not in {"", "unknown"} else "annotation"
    return f"{semantic_role}/{token}", False


def _timestamp_channel_names(item: dict[str, Any], raw_mne: Any) -> tuple[str, ...]:
    raw_names = item.get("ch_names", ())
    if raw_names in (None, ""):
        return ()
    names: tuple[str, ...]
    if isinstance(raw_names, str):
        names = (raw_names.strip(),) if raw_names.strip() else ()
    elif isinstance(raw_names, (list, tuple, set)):
        names = tuple(str(name).strip() for name in raw_names if str(name).strip())
    else:
        raise ValueError("Timestamp annotation channel names must be a string or list.")
    available = {str(name) for name in getattr(raw_mne, "ch_names", [])}
    missing = [name for name in names if name not in available]
    if missing:
        raise ValueError(
            "Timestamp annotation references unknown EEG channel(s): "
            + ", ".join(missing)
            + ".",
        )
    return names


def finite_timestamp_number(
    value: Any, *, field: str, row: int, source: str = "Timestamp label"
) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{source} row {row} has non-numeric {field}.") from exc
    if not math.isfinite(result):
        raise ValueError(f"{source} row {row} has non-finite {field}.")
    return result


def timestamp_row_duration(value: Any, *, row: int) -> float:
    """Require a finite non-negative duration before placing a timestamp row."""
    duration = finite_timestamp_number(value, field="duration", row=row)
    if duration < 0:
        raise ValueError(f"Timestamp label row {row} is outside the stored EEG range.")
    return duration


def timestamp_row_timing(
    item: dict[str, Any], *, row: int, sfreq: float, n_times: int
) -> tuple[float, float]:
    """Normalize one point or interval against the recording's stored samples."""
    onset = finite_timestamp_number(
        item.get("onset"),
        field="onset",
        row=row,
    )
    duration = timestamp_row_duration(item.get("duration", 0.0), row=row)
    if (
        onset < 0
        or timestamp_onset_exceeds_recording(onset, sfreq=sfreq, n_times=n_times)
        or timestamp_interval_exceeds_recording(
            onset, duration, sfreq=sfreq, n_times=n_times
        )
    ):
        raise ValueError(
            f"Timestamp label row {row} is outside the stored EEG range.",
        )
    return onset, duration


def _normalize_timestamp_rows(
    label_list: list[Any],
    *,
    event_name_map: Mapping[Any, str],
    raw_mne: Any,
) -> list[_TimestampRow]:
    sfreq = float(raw_mne.info["sfreq"])
    n_times = int(getattr(raw_mne, "n_times", 0) or 0)
    if sfreq <= 0 or n_times <= 0:
        raise ValueError(
            "Stored EEG sample bounds are unavailable for timestamp labels."
        )
    rows: dict[_TimestampKey, _TimestampRow] = {}
    for source_index, raw_item in enumerate(label_list, start=1):
        if not isinstance(raw_item, dict):
            raise ValueError(f"Timestamp label row {source_index} is not a row record.")
        item = dict(raw_item)
        onset, duration = timestamp_row_timing(
            item, row=source_index, sfreq=sfreq, n_times=n_times
        )
        raw_label_value = _normalize_label_value(item.get("label"))
        raw_label = str(raw_label_value).strip()
        if not raw_label:
            raise ValueError(f"Timestamp label row {source_index} has no label value.")
        mapped_label = event_name_map.get(
            raw_label_value,
            event_name_map.get(raw_label, raw_label_value),
        )
        description, use_as_class = _timestamp_description(
            item,
            mapped_label=mapped_label,
        )
        row = _TimestampRow(
            source_index=source_index,
            onset=onset,
            duration=duration,
            raw_label=raw_label,
            description=description,
            ch_names=_timestamp_channel_names(item, raw_mne),
            use_as_class=use_as_class,
        )
        rows.setdefault(row.exact_key(), row)
    return list(rows.values())


def _events_from_timestamp_rows(
    raw_mne: Any,
    rows: list[_TimestampRow],
) -> tuple[np.ndarray, dict[str, int]]:
    """Emit the same sample indices checked for bounds and collisions."""
    class_rows = [row for row in rows if row.use_as_class]
    relative_samples = (
        raw_mne.time_as_index(
            [row.onset for row in class_rows],
            use_rounding=True,
        )
        if class_rows
        else ()
    )
    class_rows_by_sample: dict[int, list[_TimestampRow]] = {}
    for row, relative_sample in zip(class_rows, relative_samples, strict=True):
        absolute_sample = int(raw_mne.first_samp) + int(relative_sample)
        if absolute_sample < int(raw_mne.first_samp) or absolute_sample > int(
            raw_mne.last_samp
        ):
            raise ValueError(
                f"Timestamp label row {row.source_index} is outside the stored EEG "
                "range.",
            )
        class_rows_by_sample.setdefault(absolute_sample, []).append(row)
    for sample, sample_rows in class_rows_by_sample.items():
        if len(sample_rows) > 1:
            sources = ", ".join(str(row.source_index) for row in sample_rows)
            raise ValueError(
                "Ambiguous class placement at EEG sample "
                f"{sample}: timestamp rows {sources} resolve to the same sample.",
            )
    descriptions = sorted({row.description for row in class_rows})
    event_id = {description: index for index, description in enumerate(descriptions, 1)}
    event_rows = [
        (sample, 0, event_id[sample_rows[0].description])
        for sample, sample_rows in sorted(class_rows_by_sample.items())
    ]
    return np.asarray(event_rows, dtype=int).reshape((-1, 3)), event_id


def _require_matching_reviewed_annotations(
    applied: mne.Annotations,
    rows: list[_TimestampRow],
    *,
    first_time: float,
) -> None:
    """Verify MNE retained every reviewed row and its semantic placement.

    MNE stores annotation timestamps at microsecond precision. BIDS event
    onsets derived from a sampling grid can therefore move by a fraction of a
    microsecond when attached to a Raw object. Counts and semantic fields stay
    exact; only onset and duration use this bounded storage tolerance.
    """
    if len(applied) != len(rows):
        raise ValueError(
            "MNE timestamp annotation output did not match every reviewed row.",
        )
    expected = sorted(row.annotation() for row in rows)
    produced = sorted(_annotation_rows(applied, first_time=first_time))
    for before, after in zip(expected, produced, strict=True):
        if (
            after.description != before.description
            or after.ch_names != before.ch_names
            or not math.isclose(
                after.onset,
                before.onset,
                rel_tol=0.0,
                abs_tol=_MNE_ANNOTATION_TIME_TOLERANCE_SECONDS,
            )
            or not math.isclose(
                after.duration,
                before.duration,
                rel_tol=0.0,
                abs_tol=_MNE_ANNOTATION_TIME_TOLERANCE_SECONDS,
            )
        ):
            raise ValueError(
                "MNE timestamp annotation output did not match every reviewed row.",
            )


def _prepare_external_annotations(
    raw_mne: Any,
    rows: list[_TimestampRow],
    *,
    existing: mne.Annotations,
) -> mne.Annotations:
    external = mne.Annotations(
        onset=[row.onset for row in rows],
        duration=[row.duration for row in rows],
        description=[row.description for row in rows],
        ch_names=[row.ch_names for row in rows],
    )
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            raw_mne.set_annotations(external)
        applied = _annotation_snapshot(raw_mne, fallback=external)
        _require_matching_reviewed_annotations(
            applied,
            first_time=float(getattr(raw_mne, "first_time", 0.0) or 0.0),
            rows=rows,
        )
        return applied
    finally:
        _set_attached_annotations(raw_mne, existing)


class EventLoader:
    """Loader for creating and applying event data to a raw EEG recording.

    Supports two modes:

    - **Sequence Mode**: Labels are a flat array of event codes aligned with
      EEG triggers by order.
    - **Timestamp Mode**: Labels are dicts with ``onset``, ``label``, and
      ``duration`` keys, converted to MNE ``Annotations``.

    Attributes:
        raw: The raw data object to attach events to.
        label_list: Loaded labels — either an array of event codes
            (Sequence Mode) or a list of timestamp dicts (Timestamp Mode).
        events: Event array in MNE format ``(n_events, 3)`` after creation.
        event_id: Event ID mapping ``{name: int}`` after creation.
        annotations: MNE Annotations object for Timestamp Mode.

    """

    def __init__(self, raw: Raw):
        """Initialize the EventLoader.

        Args:
            raw: Raw data object to load events into.

        """
        validate_type(raw, Raw, "raw")
        self.raw = raw
        self.label_list: Any | None = None
        self.events: np.ndarray | None = None
        self.event_id: dict[str, int] | None = None
        self.annotations: mne.Annotations | None = None
        self._external_annotations: mne.Annotations | None = None

    def smart_filter(self, target_count: int) -> list[int]:
        """Suggest the closest count, preferring the first observed ID on ties."""
        if not self.raw.has_event():
            return []
        events, _ = self.raw.get_event_list()
        counts = Counter(events[:, -1])
        if not counts:
            return []
        return [min(counts, key=lambda code: abs(counts[code] - target_count))]

    def create_event(
        self,
        event_name_map: Mapping[Any, str],
        selected_event_ids: list[int] | None = None,
    ) -> tuple[np.ndarray | None, dict[str, int] | None]:
        """Create event array and event ID mapping from loaded labels.

        Dispatches to Timestamp Mode or Sequence Mode based on the format
        of ``label_list``.

        Args:
            event_name_map: Mapping from numeric event codes to event names.
            selected_event_ids: List of EEG event IDs to filter triggers
                by before alignment (Sequence Mode only).

        Returns:
            Tuple of ``(events, event_id)`` where events is an
            ``(n_events, 3)`` array and event_id is ``{name: int}``,
            or ``(None, None)`` on failure.

        Raises:
            ValueError: If no labels have been loaded, if the raw data has
                no events for sequence alignment, or if an event name is empty.

        """
        if self.label_list is None:
            raise ValueError("No label has been loaded.")

        merged_annotations = applied_external_annotations = None
        if (
            isinstance(self.label_list, list)
            and len(self.label_list) > 0
            and isinstance(self.label_list[0], dict)
        ):
            raw_mne = self.raw.get_mne()
            existing_annotations = _annotation_snapshot(raw_mne)
            timestamp_rows = _normalize_timestamp_rows(
                self.label_list,
                event_name_map=event_name_map,
                raw_mne=raw_mne,
            )
            events, event_id = _events_from_timestamp_rows(raw_mne, timestamp_rows)
            applied_external_annotations = _prepare_external_annotations(
                raw_mne,
                timestamp_rows,
                existing=existing_annotations,
            )
            merged_annotations = _merge_external_annotations(
                existing=existing_annotations,
                external=applied_external_annotations,
            )
        else:
            events, event_id = self._sequence_events(
                np.array(self.label_list), event_name_map, selected_event_ids
            )

        # Replace the whole draft only after the new placement succeeds.
        self.events = events
        self.event_id = event_id
        self.annotations = merged_annotations
        self._external_annotations = applied_external_annotations
        return events, event_id

    def _sequence_events(
        self,
        labels: np.ndarray,
        event_name_map: Mapping[Any, str],
        selected_event_ids: list[int] | None,
    ) -> tuple[np.ndarray, dict[str, int]]:
        if labels.ndim > 1 and labels.shape[1] == 3:
            # Already in MNE format (e.g. from GDF)
            events = labels
            event_id = {
                event_name_map.get(i, str(i)): i for i in np.unique(events[:, -1])
            }
            return events, event_id

        # Pure Sequence of Labels
        labels = labels.flatten()
        if len(labels) == 0:
            raise ValueError("Loaded labels are empty.")

        if not self.raw.has_event():
            raise ValueError("Raw data has no events for sequence alignment.")
        eeg_events, _ = self.raw.get_event_list()
        if selected_event_ids is not None:
            eeg_events = eeg_events[np.isin(eeg_events[:, -1], selected_event_ids)]
        if len(eeg_events) == 0:
            raise ValueError("No EEG events matched the selected event filter.")

        if len(eeg_events) != len(labels):
            raise ValueError(
                "Label count does not match selected EEG event count: "
                f"{len(labels)} label row(s), "
                f"{len(eeg_events)} selected EEG event(s).",
            )

        # Count validation guarantees a one-to-one mapping in reviewed order.
        new_events = np.zeros((len(labels), 3), dtype=int)
        new_events[:, :2] = eeg_events[:, :2]

        label_to_code: dict[Any, int] = {}
        code_to_name: dict[int, str] = {}
        next_code = 1

        for row_index, raw_label in enumerate(labels):
            label = _normalize_label_value(raw_label)
            if label not in label_to_code:
                code = _coerce_event_code(label)
                if code is None or code in code_to_name:
                    while next_code in code_to_name:
                        next_code += 1
                    code = next_code
                name = event_name_map.get(label, str(label))
                if not name.strip():
                    raise ValueError("Event name cannot be empty.")
                label_to_code[label] = code
                code_to_name[code] = name
            new_events[row_index, -1] = label_to_code[label]

        new_event_id = {code_to_name[code]: code for code in sorted(code_to_name)}
        return new_events, new_event_id

    def apply(self) -> None:
        """Apply the loaded event data to the raw data.

        Raises:
            ValueError: If no label has been loaded.

        """
        if self.annotations is not None:
            raw_mne = self.raw.get_mne()
            current_annotations = _annotation_snapshot(raw_mne)
            previous_events = (
                self.raw.raw_events.copy() if self.raw.raw_events is not None else None
            )
            previous_event_id = (
                self.raw.raw_event_id.copy()
                if self.raw.raw_event_id is not None
                else None
            )
            external_annotations = (
                self._external_annotations
                if self._external_annotations is not None
                else self.annotations
            )
            merged_annotations = _merge_external_annotations(
                existing=current_annotations,
                external=external_annotations,
            )
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", RuntimeWarning)
                    _set_attached_annotations(raw_mne, merged_annotations)
                applied_annotations = _annotation_snapshot(
                    raw_mne,
                    fallback=merged_annotations,
                )
                _require_equal_annotation_counts(
                    applied_annotations,
                    merged_annotations,
                )
                self.annotations = applied_annotations
                if self.events is not None and self.event_id is not None:
                    self.raw.set_event(self.events, self.event_id)
            except Exception:
                with contextlib.suppress(Exception):
                    _set_attached_annotations(raw_mne, current_annotations)
                self.raw.raw_events = previous_events
                self.raw.raw_event_id = previous_event_id
                raise
        elif self.events is not None and self.event_id is not None:
            self.raw.set_event(self.events, self.event_id)
        else:
            raise ValueError("No label/events generated to apply.")
