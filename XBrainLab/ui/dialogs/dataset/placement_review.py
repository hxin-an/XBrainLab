"""Render reviewed time, interval and event-code evidence without reading Qt state."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from XBrainLab.backend.event_semantics import internal_event_code_from_row
from XBrainLab.backend.load_data.choices import choice_strings
from XBrainLab.ui.dialogs.dataset.internal_event_step import (
    event_code_list_text,
    event_count_text,
)
from XBrainLab.ui.dialogs.dataset.label_placement_draft import CarrierPlacementDraft


def int_value(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


def _float_value(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _number_text(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return f"{value:g}"


@dataclass(frozen=True)
class PlacementReview:
    plans: dict[str, CarrierPlacementDraft]
    alignment: str
    label_field: str
    time_model: str
    targets: list[dict[str, Any]]
    duration_field: str = ""

    def backend_placement_review_text(self, placement_method: str) -> str:
        reviews = self._active_backend_placement_reviews(placement_method)
        if not reviews:
            return ""
        if len(reviews) == 1:
            return self._single_review_text(reviews[0])
        counts = Counter(
            status
            for review in reviews
            if isinstance(status := review.get("status"), str)
        )
        parts = [f"Check: {counts['ready']}/{len(reviews)} label file(s) ready"]
        if needs_review := counts["needs_review"]:
            parts.append(f"{needs_review} need review")
        if blocked := counts["blocked"]:
            parts.append(f"{blocked} blocked")
        return " · ".join(parts) + "."

    def _active_backend_placement_reviews(
        self,
        placement_method: str,
    ) -> list[dict[str, Any]]:
        reviews: list[dict[str, Any]] = []
        for draft in self.plans.values():
            original = draft.original
            raw_reviews = original.get("placement_reviews")
            review = None
            if isinstance(raw_reviews, dict):
                review = raw_reviews.get(placement_method)
            if not isinstance(review, dict):
                raw_review = original.get("placement_review")
                if (
                    isinstance(raw_review, dict)
                    and raw_review.get("method") == placement_method
                ):
                    review = raw_review
            if isinstance(review, dict):
                reviews.append(review)
        return reviews

    def _single_review_text(self, review: dict[str, Any]) -> str:
        method = str(review.get("method") or "").strip()
        summary = str(review.get("summary") or "").strip().rstrip(".")
        status = str(review.get("status") or "needs_review").replace("_", " ")
        if method == "time_field":
            prefix = "Check: Label time"
        elif method == "interval":
            start = str(review.get("time_field") or "").strip()
            duration = str(review.get("duration_field") or "").strip()
            fields = " + ".join(part for part in (start, duration) if part)
            prefix = (
                f"Check: Label interval · {fields}"
                if fields
                else "Check: Label interval"
            )
        elif method == "event_code":
            field = str(review.get("event_code_field") or "").strip()
            prefix = (
                f"Check: Label event code · {field}"
                if field
                else "Check: Label event code"
            )
        else:
            prefix = "Check"
        if summary:
            return f"{prefix} · {summary} · {status}."
        return f"{prefix} · {status}."

    def placement_review(self, method: str) -> dict[str, Any]:
        reviews = self._active_backend_placement_reviews(method)
        if not reviews:
            return {}
        if len(reviews) == 1:
            return reviews[0]
        if method == "time_field":
            match = next(
                (
                    row
                    for row in reviews
                    if str(row.get("time_field") or "").strip() == self.alignment
                ),
                None,
            )
            if match is not None:
                return match

        return _combine_reviews(method, reviews)

    def interval_review_rows(
        self, review: dict[str, Any]
    ) -> list[tuple[str, str, str]]:
        label_rows = int_value(review.get("label_rows"))
        start_rows = int_value(review.get("numeric_rows"))
        duration_rows = int_value(review.get("duration_numeric_rows"))
        start_field = str(review.get("time_field") or "").strip() or (self.alignment)
        duration_field = str(review.get("duration_field") or "").strip() or (
            self.duration_field
        )
        return [
            (
                "Label rows",
                self._count_pair_text(label_rows),
                "Rows that will receive class or event labels.",
            ),
            (
                "Start field",
                self._count_pair_text(start_rows, label_rows),
                start_field or "Choose an onset, start, sample, or time field.",
            ),
            (
                "Duration / end",
                self._count_pair_text(duration_rows, label_rows),
                duration_field or "Choose duration, end, offset, or stop.",
            ),
        ]

    def interval_check_text(self, review: dict[str, Any]) -> str:
        summary = str(review.get("summary") or "").strip()
        status = str(review.get("status") or "needs_review").replace("_", " ")
        if summary:
            return (
                f"{summary.rstrip('.')} · {status}. "
                "EEG epoch setup will use this timing information."
            )
        return "Review interval start and duration/end fields before import."

    def _event_code_review_rows(
        self, review: dict[str, Any]
    ) -> list[tuple[str, str, str]]:
        field = str(review.get("event_code_field") or "").strip() or (self.alignment)
        code_count = int_value(review.get("label_code_count"))
        matched_count = int_value(review.get("matched_code_count"))
        missing_count = int_value(review.get("missing_code_count"))
        matched_codes = review.get("matched_codes") or []
        missing_codes = [
            str(item).strip()
            for item in review.get("missing_codes", []) or []
            if str(item).strip()
        ]
        missing_count_text = (
            str(missing_count)
            if missing_count is not None
            else str(len(missing_codes))
            if missing_codes
            else "None"
        )
        return [
            (
                "Code field",
                field or "Choose field",
                "Label-file values are matched against EEG event codes.",
            ),
            (
                "Matched codes",
                self._matched_code_count_text(matched_count, code_count),
                event_code_list_text(matched_codes) or "No matched codes yet.",
            ),
            (
                "Missing codes",
                missing_count_text,
                event_code_list_text(missing_codes)
                or "Every label code is present in EEG events.",
            ),
        ]

    def event_code_mapping_rows(
        self, review: dict[str, Any]
    ) -> Sequence[tuple[str, ...]]:
        rows = review.get("code_mappings")
        if not isinstance(rows, list) or not rows:
            return self._event_code_review_rows(review)
        result: list[tuple[str, ...]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            code = str(row.get("event_code") or "").strip()
            if not code:
                continue
            labels = row.get("label_values") or []
            label_text = event_code_list_text(labels, limit=3) or "Needs review"
            event_count = int_value(row.get("eeg_event_count"))
            events_text = (
                f"{event_count} events" if event_count is not None else "Not found"
            )
            result.append(
                (
                    code,
                    label_text,
                    events_text,
                    str(row.get("review") or self._mapping_status_text(row)),
                )
            )
        return result or self._event_code_review_rows(review)

    def unlabeled_eeg_event_rows(self, review: dict[str, Any]) -> list[tuple[str, ...]]:
        raw_rows = review.get("unlabeled_eeg_events")
        if isinstance(raw_rows, list) and raw_rows:
            rows: list[tuple[str, ...]] = []
            for row in raw_rows[:6]:
                if not isinstance(row, dict):
                    continue
                code = str(row.get("event_code") or "").strip()
                if not code:
                    continue
                count = int_value(row.get("event_count"))
                rows.append(
                    (
                        code,
                        str(row.get("use_as") or "Available EEG event"),
                        f"{count} events" if count is not None else "Needs review",
                    )
                )
            return rows

        used = {
            str(value).strip()
            for key in ("matched_codes", "missing_codes")
            for value in review.get(key, []) or []
            if str(value).strip()
        }
        result: list[tuple[str, ...]] = []
        for event in self.targets:
            code = internal_event_code_from_row(event)
            if not code or code in used:
                continue
            result.append(
                (
                    code,
                    str(event.get("use_as") or event.get("reason") or ""),
                    event_count_text(event) or "Needs review",
                )
            )
            if len(result) >= 6:
                break
        return result

    @staticmethod
    def _mapping_status_text(row: dict[str, Any]) -> str:
        status = str(row.get("status") or "needs_review")
        if status == "ready":
            return "Ready."
        if status == "blocked":
            return "Blocked."
        return "Needs review."

    def event_code_check_text(self, review: dict[str, Any]) -> str:
        summary = str(review.get("summary") or "").strip()
        status = str(review.get("status") or "needs_review").replace("_", " ")
        if summary:
            return f"{summary.rstrip('.')} · {status}."
        return "Review label-file code coverage against EEG event codes."

    @staticmethod
    def _count_pair_text(value: int | None, total: int | None = None) -> str:
        if value is None:
            return "Needs review"
        if total is not None:
            return f"{value}/{total} rows"
        return f"{value} rows"

    @staticmethod
    def _matched_code_count_text(
        matched: int | None,
        total: int | None,
    ) -> str:
        if matched is None and total is None:
            return "Needs review"
        if total is None:
            return f"{matched or 0} matched"
        return f"{matched or 0}/{total} codes"

    def time_field_preview_caption_text(self) -> str:
        label_field = self.label_field
        time_field = self.alignment
        if label_field and time_field:
            return f"Showing first 3 rows from {label_field} using {time_field}."
        return "Showing first 3 matched label rows."

    def time_field_check_text(self, review: dict[str, Any]) -> str:
        numeric_rows = int_value(review.get("numeric_rows"))
        label_rows = int_value(review.get("label_rows"))
        parts: list[str] = []
        if numeric_rows is None:
            parts.append("Time values need review.")
        elif label_rows is not None:
            parts.append(f"{numeric_rows}/{label_rows} rows have usable time values.")
        else:
            parts.append(f"{numeric_rows} rows have usable time values.")

        start = _float_value(review.get("time_min"))
        end = _float_value(review.get("time_max"))
        if start is not None and end is not None:
            parts.append(
                "Range: "
                f"{_number_text(start)} to {_number_text(end)} "
                f"{self._time_field_unit_text(review)}."
            )
        else:
            parts.append("Range needs review.")
        parts.append("The EEG epoch window will be set later.")
        return " ".join(parts)

    def _time_field_unit_text(self, review: dict[str, Any]) -> str:
        raw = self.time_model
        if not raw:
            raw = str(review.get("time_model") or "").strip()
        labels = {
            "seconds": "seconds",
            "sample_index": "samples",
            "relative_time": "relative time units",
        }
        return labels.get(raw, "time units")

    def time_label_preview_rows(self) -> list[dict[str, str]]:
        current_time_field = self.alignment
        current_label_field = self.label_field
        rows: list[dict[str, str]] = []
        for draft in self.plans.values():
            original = draft.original
            original_time_field = str(original.get("selected_anchor") or "").strip()
            original_label_field = str(
                original.get("selected_label_field") or ""
            ).strip()
            if current_time_field and original_time_field != current_time_field:
                continue
            if current_label_field and original_label_field != current_label_field:
                continue
            preview_rows = original.get("time_label_preview")
            if not isinstance(preview_rows, list):
                continue
            for row in preview_rows:
                if not isinstance(row, dict):
                    continue
                time_value = str(row.get("time") or "").strip()
                label_value = str(row.get("label") or "").strip()
                if not time_value or not label_value:
                    continue
                rows.append({"time": time_value, "label": label_value})
                if len(rows) >= 3:
                    return rows
        return rows


def _time_range(reviews: list[dict[str, Any]]) -> dict[str, Any]:
    combined: dict[str, Any] = {}
    for key, aggregate in (("time_min", min), ("time_max", max)):
        times = [
            time
            for review in reviews
            if (time := _float_value(review.get(key))) is not None
        ]
        if times:
            combined[key] = aggregate(times)
    models = {
        model
        for review in reviews
        if (model := str(review.get("time_model") or "").strip())
    }
    if len(models) == 1:
        combined["time_model"] = next(iter(models))
    return combined


def _combine_reviews(method: str, reviews: list[dict[str, Any]]) -> dict[str, Any]:
    # Preserve unknown totals. Read only the columns shown on this page.
    combined: dict[str, Any] = {"method": method}
    columns = {
        "time_field": ("label_rows", "numeric_rows"),
        "interval": ("label_rows", "numeric_rows", "duration_numeric_rows"),
        "event_code": (
            "label_code_count",
            "matched_code_count",
            "missing_code_count",
        ),
    }
    for key in columns.get(method, ()):
        counts = [
            count
            for review in reviews
            if (count := int_value(review.get(key))) is not None
        ]
        if counts:
            combined[key] = sum(counts)
    if method == "time_field":
        combined.update(_time_range(reviews))
    elif method == "event_code":
        for key in ("missing_codes", "matched_codes"):
            codes = [
                code for review in reviews for code in choice_strings(review.get(key))
            ]
            if codes:
                combined[key] = list(dict.fromkeys(codes))
    return combined
