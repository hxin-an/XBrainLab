"""Placement evidence for external label carriers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from XBrainLab.backend.event_semantics import event_code_sort_key

from .choices import carrier_targets, target_event_codes
from .pairing import reviewed_target_paths
from .path_identity import bind_file_choices, path_basename, resolved_path_identity


@dataclass(frozen=True)
class _AppliedEventIssue:
    decision_code: str
    summary: str


def annotate_label_carrier_placements(
    label_carrier_plan: list[dict[str, Any]],
    internal_event_preview: dict[str, Any],
    selected_files: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Attach method-specific placement evidence to every label carrier plan."""
    if not label_carrier_plan:
        return []
    scanned = internal_event_preview.get("scanned_files") or selected_files or []
    events = _PreviewEvents(internal_event_preview, scanned, label_carrier_plan)
    result: list[dict[str, Any]] = []
    for carrier in label_carrier_plan:
        item = dict(carrier)
        time_review = _time_field_review(item)
        reviews = {
            "eeg_event": _eeg_event_order_review(item, events),
            "time_field": time_review,
            "interval": _interval_review(item, time_review),
            "event_code": _event_code_review(item, events),
        }
        method = str(item.get("placement_method") or "eeg_event").strip()
        item["placement_reviews"] = reviews
        item["placement_review"] = reviews.get(method, reviews["eeg_event"])
        result.append(item)
    return result


def placement_confirmation_items(
    label_carrier_plan: list[dict[str, Any]],
) -> list[str]:
    """Return concise review prompts for placement choices needing attention."""
    items: list[str] = []
    for carrier in label_carrier_plan:
        review = carrier.get("placement_review")
        if not isinstance(review, dict):
            continue
        status = str(review.get("status") or "").strip()
        if status not in {"needs_review", "blocked"}:
            continue
        name = str(carrier.get("name") or Path(str(carrier.get("path") or "")).name)
        summary = str(review.get("summary") or "Review label placement.").strip()
        items.append(f"Confirm label placement for {name}: {summary}")
    return sorted(set(items))


def placement_blocked_reasons(
    label_carrier_plan: list[dict[str, Any]],
) -> list[str]:
    """Return carrier-scoped reasons for placement states that cannot be applied."""
    reasons: list[str] = []
    for carrier in label_carrier_plan:
        review = carrier.get("placement_review")
        if not isinstance(review, dict):
            continue
        status = str(review.get("status") or "").strip()
        if status != "blocked" and not (
            status == "needs_review" and _is_trial_order_placement(carrier)
        ):
            continue
        name = str(carrier.get("name") or Path(str(carrier.get("path") or "")).name)
        summary = str(review.get("summary") or "Label placement is blocked.").strip()
        reason = f"{name}: {summary}" if name else summary
        if reason not in reasons:
            reasons.append(reason)
    return reasons


def _is_trial_order_placement(carrier: dict[str, Any]) -> bool:
    placement_method = str(carrier.get("placement_method") or "").strip().lower()
    return (
        placement_method in {"", "eeg_event"}
        and str(carrier.get("time_model") or "").strip().lower() == "trial_order"
    )


def _decision(
    review: dict[str, Any],
    status: str,
    summary: str,
    next_action: str,
    *,
    code: str = "",
) -> dict[str, Any]:
    review.update(status=status, summary=summary, next_action=next_action)
    if code:
        review["decision_code"] = code
    return review


def _eeg_event_order_review(
    carrier: dict[str, Any],
    events: _PreviewEvents,
) -> dict[str, Any]:
    label_rows = _positive_int(carrier.get("label_row_count"))
    target_codes = target_event_codes(
        carrier.get("selected_target_event_codes"), carrier.get("selected_anchor")
    )
    review = _base_review("eeg_event", carrier)
    review["target_event"] = target_codes[0] if target_codes else ""
    review["target_events"] = target_codes
    review["label_rows"] = label_rows
    review["excluded_eeg_events"] = events.excluded
    if "applied_event_counts_by_target" in carrier:
        return _review_applied_events(carrier, review)
    if not target_codes:
        return _decision(
            review,
            "blocked",
            (
                "Trial-order label placement requires an explicit target EEG "
                "event set. Confirmation alone cannot resolve the event anchor."
            ),
            "Select one or more target EEG events before applying labels.",
            code="sequence_target_events_required",
        )
    missing = [code for code in target_codes if code not in events.by_code]
    if missing:
        return _decision(
            review,
            "blocked",
            "Target EEG event(s) were not found: " + ", ".join(missing) + ".",
            "Choose EEG events present in the selected files.",
        )
    event_count, scoped_event_counts = _event_scope_for_carrier(
        events, target_codes, carrier
    )
    review["selected_eeg_events"] = event_count
    if scoped_event_counts:
        review["selected_eeg_events_by_target"] = scoped_event_counts
    if label_rows is None or event_count is None:
        return _decision(
            review,
            "needs_review",
            "Label rows or target EEG event count is unknown.",
            "Review the label field and target EEG event count.",
        )
    matched = min(label_rows, event_count)
    review["matched"] = matched
    review["unmatched_label_rows"] = max(label_rows - event_count, 0)
    review["unlabeled_eeg_events"] = max(event_count - label_rows, 0)
    if label_rows == event_count:
        status = "ready"
        summary = f"{matched} label rows match {event_count} selected EEG events."
        next_action = "Confirm the target event selection."
    elif event_count > label_rows:
        difference = event_count - label_rows
        noun = "event" if difference == 1 else "events"
        verb = "has" if difference == 1 else "have"
        status = "needs_review"
        summary = (
            f"{difference} selected EEG {noun} {verb} no label "
            f"({label_rows} label rows, {event_count} selected events)."
        )
        next_action = (
            "Uncheck extra target events or choose a label field with more rows."
        )
    else:
        difference = label_rows - event_count
        noun = "row" if difference == 1 else "rows"
        verb = "has" if difference == 1 else "have"
        status = "needs_review"
        summary = (
            f"{difference} label {noun} {verb} no selected EEG event "
            f"({label_rows} label rows, {event_count} selected events)."
        )
        next_action = (
            "Select more target events or check whether the label file has extra rows."
        )
    return _decision(review, status, summary, next_action)


def _review_applied_events(
    carrier: dict[str, Any], review: dict[str, Any]
) -> dict[str, Any]:
    """Committed target counts override any preview, even when malformed."""
    applied_scope = _applied_event_scope(carrier)
    if isinstance(applied_scope, _AppliedEventIssue):
        review["selected_eeg_events"] = None
        return _decision(
            review,
            "blocked",
            applied_scope.summary,
            (
                "Review the committed target paths and per-target event "
                "counts before using these labels."
            ),
            code=applied_scope.decision_code,
        )
    review["selected_eeg_events_by_target"] = applied_scope
    applied_event_count = _common_count(applied_scope)
    review["selected_eeg_events"] = applied_event_count
    label_rows = _committed_positive_int(carrier.get("label_row_count"))
    if label_rows is None:
        label_count_is_zero = _is_integer_zero(carrier.get("label_row_count"))
        return _decision(
            review,
            "blocked",
            (
                "The committed label import contains zero label rows; the "
                "applied label scope must contain at least one label row."
                if label_count_is_zero
                else (
                    "The committed label import contains an invalid label "
                    "row count; it must be a positive integer."
                )
            ),
            "Review the imported labels before using this applied scope.",
            code=(
                "post_commit_label_scope_empty"
                if label_count_is_zero
                else "post_commit_label_count_invalid"
            ),
        )
    review["label_rows"] = label_rows
    if applied_event_count is None:
        return _decision(
            review,
            "blocked",
            (
                "The committed label import does not provide one consistent "
                "event count for every selected target."
            ),
            "Review the imported target scope before using these labels.",
            code="post_commit_event_scope_inconsistent",
        )
    matched = min(label_rows, applied_event_count)
    review["matched"] = matched
    review["unmatched_label_rows"] = max(label_rows - applied_event_count, 0)
    review["unlabeled_eeg_events"] = max(applied_event_count - label_rows, 0)
    if label_rows != applied_event_count:
        return _decision(
            review,
            "blocked",
            (
                "The committed label count does not match the applied EEG "
                f"event scope ({label_rows} label rows, "
                f"{applied_event_count} applied events per target)."
            ),
            "Review the imported labels and target event selection.",
            code="post_commit_event_count_mismatch",
        )
    return _decision(
        review,
        "ready",
        (
            f"{matched} label rows were applied to {applied_event_count} EEG "
            "events for each selected target."
        ),
        "Review the imported class mapping.",
    )


def _time_field_review(carrier: dict[str, Any]) -> dict[str, Any]:
    review = _base_review("time_field", carrier)
    field = str(carrier.get("selected_anchor") or "").strip()
    stats = _dict(carrier.get("selected_anchor_stats"))
    label_rows = _positive_int(carrier.get("label_row_count"))
    review.update(
        {
            "time_field": field,
            "label_rows": label_rows,
            "numeric_rows": _positive_int(stats.get("numeric_count")) or 0,
            "time_min": stats.get("min"),
            "time_max": stats.get("max"),
            "time_model": str(carrier.get("time_model") or ""),
        }
    )
    review.update(timestamp_placement_contract_review(carrier))
    if review.get("status") == "blocked":
        return review
    if not field:
        return _decision(
            review,
            "blocked",
            "No label time field is selected.",
            "Choose a time, onset, sample, or latency field.",
        )
    numeric_rows = int(review["numeric_rows"])
    if not numeric_rows:
        return _decision(
            review,
            "blocked",
            f"{field} does not contain numeric time values.",
            "Choose a numeric time/sample field.",
        )
    status = "ready" if label_rows in {None, numeric_rows} else "needs_review"
    return _decision(
        review,
        status,
        _numeric_field_summary(field, numeric_rows, label_rows, stats),
        "Confirm the time base before EEG epoch setup.",
    )


def timestamp_placement_contract_review(carrier: dict[str, Any]) -> dict[str, Any]:
    """Review semantic choices independently of carrier-specific row policies."""
    excluded_class_names = _mne_excluded_class_names(carrier)
    if excluded_class_names:
        return {
            "status": "blocked",
            "decision_code": "mne_excluded_class_description",
            "summary": (
                "MNE excludes supervised class descriptions beginning with "
                "Bad or Edge: " + ", ".join(excluded_class_names) + "."
            ),
            "next_action": (
                "Rename the class, or mark the value as an artifact or boundary "
                "instead of a supervised class."
            ),
        }
    review: dict[str, Any] = {}
    if str(carrier.get("time_model") or "").strip().lower() == "sample_index":
        base = str(carrier.get("sample_index_base") or "").strip()
        origin = str(carrier.get("sample_index_origin") or "").strip()
        review["sample_index_contract"] = {"base": base, "origin": origin}
        if base not in {"zero_based", "one_based"} or origin not in {
            "recording_relative",
            "absolute",
        }:
            review.update(
                {
                    "status": "blocked",
                    "decision_code": "sample_index_contract_required",
                    "summary": (
                        "Sample indexes need an explicit zero- or one-based "
                        "contract and a recording-relative or absolute origin."
                    ),
                    "next_action": (
                        "Choose the sample index base and origin before applying "
                        "labels."
                    ),
                }
            )
    return review


def _mne_excluded_class_names(carrier: dict[str, Any]) -> list[str]:
    decisions = _dict(carrier.get("value_decisions"))
    result: list[str] = []
    for value in decisions.values():
        if not isinstance(value, dict):
            continue
        class_name = str(value.get("class_name") or "").strip()
        if (
            value.get("decision") == "resolved"
            and value.get("keep_event") is True
            and value.get("use_as_class") is True
            and class_name.casefold().startswith(("bad", "edge"))
            and class_name not in result
        ):
            result.append(class_name)
    return sorted(result, key=str.casefold)


def _interval_review(
    carrier: dict[str, Any], time_review: dict[str, Any]
) -> dict[str, Any]:
    review = time_review.copy()
    if "sample_index_contract" in review:
        review["sample_index_contract"] = review["sample_index_contract"].copy()
    review["method"] = "interval"
    duration = str(carrier.get("selected_duration_field") or "").strip()
    duration_stats = _dict(carrier.get("selected_duration_stats"))
    duration_numeric = _positive_int(duration_stats.get("numeric_count")) or 0
    review.update(
        {
            "duration_field": duration,
            "duration_numeric_rows": duration_numeric,
            "duration_min": duration_stats.get("min"),
            "duration_max": duration_stats.get("max"),
        }
    )
    if review.get("status") == "blocked":
        return review
    if not duration:
        return _decision(
            review,
            "needs_review",
            "Interval placement needs a duration or end field.",
            "Choose a duration, end, offset, or stop field.",
        )
    label_rows = _positive_int(carrier.get("label_row_count"))
    if not duration_numeric:
        return _decision(
            review,
            "blocked",
            f"{duration} does not contain numeric duration/end values.",
            "Choose a numeric duration or end field.",
        )
    if review.get("status") != "ready":
        return review
    status = "ready" if label_rows in {None, duration_numeric} else "needs_review"
    start = str(review.get("time_field") or "")
    return _decision(
        review,
        status,
        f"{duration_numeric} interval rows using {start} and {duration}.",
        "Confirm interval semantics before EEG epoch setup.",
    )


def _event_code_review(
    carrier: dict[str, Any],
    events: _PreviewEvents,
) -> dict[str, Any]:
    review = _base_review("event_code", carrier)
    field = str(carrier.get("selected_anchor") or "").strip()
    stats = _dict(carrier.get("selected_anchor_stats"))
    label_rows = _positive_int(carrier.get("label_row_count"))
    value_counts = {
        str(key): int(value)
        for key, value in _dict(stats.get("value_counts")).items()
        if str(key).strip() and isinstance(value, int)
    }
    event_counts = events.counts
    code_mappings = _event_code_mapping_rows(
        value_counts=value_counts,
        label_counts_by_code=_dict(carrier.get("event_code_label_counts")),
        event_counts=event_counts,
    )
    matched_codes = [
        row["event_code"] for row in code_mappings if row["eeg_event_count"] is not None
    ]
    missing_codes = [
        row["event_code"] for row in code_mappings if row["eeg_event_count"] is None
    ]
    conflict_codes = [row["event_code"] for row in code_mappings if row["conflict"]]
    duplicate_codes = [
        row["event_code"]
        for row in code_mappings
        if row["duplicate_rows"] and not row["conflict"]
    ]
    unlabeled_eeg_events = [
        row.copy() for row in events.summary if row["event_code"] not in value_counts
    ]
    review.update(
        {
            "event_code_field": field,
            "label_rows": label_rows,
            "label_code_count": len(value_counts),
            "matched_code_count": len(matched_codes),
            "matched_codes": matched_codes,
            "missing_codes": missing_codes,
            "conflict_codes": conflict_codes,
            "duplicate_codes": duplicate_codes,
            "code_mappings": code_mappings,
            "unlabeled_eeg_events": unlabeled_eeg_events,
        }
    )
    if not field:
        return _decision(
            review,
            "blocked",
            "No label event-code field is selected.",
            "Choose a label-file event code field.",
        )
    if not value_counts:
        return _decision(
            review,
            "blocked",
            f"{field} does not contain event-code values.",
            "Choose a code, marker, trigger, or value field.",
        )
    if not event_counts:
        return _decision(
            review,
            "needs_review",
            "No EEG event-code preview is available for matching.",
            "Review internal EEG events before applying.",
        )
    if missing_codes or conflict_codes or duplicate_codes:
        parts = [
            f"{len(matched_codes)}/{len(value_counts)} label event codes "
            "were found in EEG events"
        ]
        if conflict_codes:
            parts.append(f"{len(conflict_codes)} code(s) map to multiple label values")
        if duplicate_codes:
            parts.append(f"{len(duplicate_codes)} code(s) have repeated mapping rows")
        return _decision(
            review,
            "needs_review",
            "; ".join(parts) + ".",
            (
                "Use one row per code for codebook matching, or choose "
                "EEG event order/time if rows represent trials."
            ),
        )
    return _decision(
        review,
        "ready",
        f"All {len(value_counts)} label event codes match EEG events.",
        "Confirm code meanings before EEG epoch setup.",
    )


def _event_code_mapping_rows(
    *,
    value_counts: dict[str, int],
    label_counts_by_code: dict[str, Any],
    event_counts: dict[str, int],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for code in sorted(value_counts, key=event_code_sort_key):
        label_counts = {
            str(label): int(count)
            for label, count in _dict(label_counts_by_code.get(code)).items()
            if str(label).strip() and isinstance(count, int)
        }
        label_values = sorted(label_counts, key=lambda item: (item.casefold(), item))
        conflict = len(label_values) > 1
        duplicate_rows = int(value_counts.get(code) or 0) > 1
        eeg_count = event_counts.get(code)
        missing = code not in event_counts
        if conflict:
            status = "needs_review"
            review = "Same code maps to multiple label values."
        elif duplicate_rows:
            status = "needs_review"
            review = "Repeated rows; event-code placement expects one row per code."
        elif missing:
            status = "needs_review"
            review = "Not found in EEG events."
        else:
            status = "ready"
            review = "Ready."
        rows.append(
            {
                "event_code": code,
                "label_values": label_values,
                "label_rows": sum(label_counts.values()) or value_counts.get(code),
                "eeg_event_count": eeg_count,
                "status": status,
                "conflict": conflict,
                "duplicate_rows": duplicate_rows,
                "review": review,
            }
        )
    return rows


def _base_review(method: str, carrier: dict[str, Any]) -> dict[str, Any]:
    return {
        "method": method,
        "status": "needs_review",
        "label_field": str(carrier.get("selected_label_field") or ""),
        "summary": "Review label placement.",
        "next_action": "Review Match Labels.",
    }


class _PreviewEvents:
    """One preview, with separate trial-order and codebook lookup semantics."""

    def __init__(
        self,
        preview: dict[str, Any],
        scanned: list[str],
        carriers: list[dict[str, Any]],
    ) -> None:
        self.by_code: dict[str, dict[str, Any]] = {}
        self.counts: dict[str, int] = {}
        self.summary: list[dict[str, Any]] = []
        self.excluded = 0
        self.scanned = scanned
        self._bound: dict[str, dict[str, Any]] = {}
        targets = list(
            dict.fromkeys(
                target
                for item in carriers
                for target in _selected_target_file_identities(item)
            )
        )
        self.paths = reviewed_target_paths(targets, scanned) if scanned else {}
        for key in ("not_used_events", "candidate_label_events", "candidate_events"):
            rows = preview.get(key)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict):
                        self._include(row)
        self.summary.sort(key=lambda row: event_code_sort_key(row["event_code"]))

    def _include(self, row: dict[str, Any]) -> None:
        code, count = _event_code(row), _event_count(row)
        if _excluded(row):
            self.excluded += count or 0
        if not code:
            return
        # Trial order uses the first row. A codebook uses the last known total.
        self.by_code.setdefault(code, row)
        if count is not None:
            self.counts[code] = count
        self.summary.append(
            {
                "event_code": code,
                "use_as": str(row.get("use_as") or row.get("reason") or "").strip(),
                "event_count": count,
            }
        )

    def for_targets(self, code: str, targets: list[str]) -> dict[str, int]:
        row = self.by_code[code]
        if not self.scanned:
            return event_counts_for_recordings(row, targets, None)
        if code not in self._bound:
            self._bound[code] = bind_file_choices(
                _dict(row.get("file_counts")), self.scanned
            )
        counts = self._bound[code]
        return {
            target: count
            for target in targets
            if (path := self.paths.get(target)) is not None
            and (count := _positive_int(counts.get(path))) is not None
        }


def _event_code(row: dict[str, Any]) -> str:
    for key in ("event_code", "code", "original_event_code", "label"):
        value = str(row.get(key) or "").strip()
        if value:
            return value
    return ""


def _event_count(row: dict[str, Any]) -> int | None:
    for key in (
        "event_count",
        "total_events",
        "occurrence_count",
        "occurrences",
        "count",
        "total_count",
    ):
        value = _positive_int(row.get(key))
        if value is not None:
            return value
    return None


def _event_scope_for_carrier(
    events: _PreviewEvents, codes: list[str], carrier: dict[str, Any]
) -> tuple[int | None, dict[str, int]]:
    """Return one per-target event scope for a carrier replayed across files."""
    explicit_targets = _selected_target_file_identities(carrier)
    if explicit_targets:
        counts_by_target = dict.fromkeys(explicit_targets, 0)
        for code in codes:
            counts = events.for_targets(code, explicit_targets)
            if counts.keys() != counts_by_target.keys():
                return None, {}
            for target, value in counts.items():
                counts_by_target[target] += value
        return _common_count(counts_by_target), counts_by_target

    total = 0
    for code in codes:
        count = _event_count_for_unscoped_carrier(events.by_code[code], carrier)
        if count is None:
            return None, {}
        total += count
    return total, {}


def _common_count(counts: dict[str, int]) -> int | None:
    values = set(counts.values())
    return values.pop() if len(values) == 1 else None


def _applied_event_scope(
    carrier: dict[str, Any],
) -> dict[str, int] | _AppliedEventIssue:
    raw_counts = carrier["applied_event_counts_by_target"]
    target_paths = _selected_target_file_identities(carrier)
    if not isinstance(raw_counts, dict) or not raw_counts:
        return _AppliedEventIssue(
            "post_commit_event_scope_not_per_target",
            "The committed label import does not provide per-target event counts.",
        )
    if not target_paths:
        return _AppliedEventIssue(
            "post_commit_event_scope_target_mismatch",
            "The committed label import has event counts but no selected target paths.",
        )

    normalized_counts: dict[str, int] = {}
    for path, raw_count in raw_counts.items():
        if not str(path).strip():
            return _AppliedEventIssue(
                "post_commit_event_scope_invalid",
                "The committed label import contains an invalid target path.",
            )
        path_key = resolved_path_identity(path)
        if path_key in normalized_counts:
            return _AppliedEventIssue(
                "post_commit_event_scope_invalid",
                "The committed label import contains duplicate target identities.",
            )
        if _is_integer_zero(raw_count):
            return _AppliedEventIssue(
                "post_commit_event_scope_empty",
                (
                    "The committed label import contains a target with zero applied "
                    "EEG events; every selected target must have at least one applied "
                    "EEG event."
                ),
            )
        count = _committed_positive_int(raw_count)
        if count is None:
            return _AppliedEventIssue(
                "post_commit_event_scope_invalid",
                (
                    "The committed label import contains an invalid per-target "
                    "event count; it must be a positive integer."
                ),
            )
        normalized_counts[path_key] = count

    normalized_targets = [resolved_path_identity(path) for path in target_paths]
    if len(set(normalized_targets)) != len(normalized_targets):
        return _AppliedEventIssue(
            "post_commit_event_scope_invalid",
            "The selected label targets contain duplicate path identities.",
        )
    if set(normalized_targets) != set(normalized_counts):
        return _AppliedEventIssue(
            "post_commit_event_scope_target_mismatch",
            (
                "The committed per-target event counts do not match every selected "
                "target by full path identity."
            ),
        )

    return {
        target_path: normalized_counts[target_key]
        for target_path, target_key in zip(
            target_paths,
            normalized_targets,
            strict=True,
        )
    }


def _event_count_for_unscoped_carrier(
    row: dict[str, Any],
    carrier: dict[str, Any],
) -> int | None:
    """Use a same-stem per-file count when no explicit target scope was saved."""
    file_counts = _dict(row.get("file_counts"))
    if not file_counts:
        return _event_count(row)
    label_stem = Path(
        str(carrier.get("path") or carrier.get("name") or ""),
    ).stem.casefold()
    if not label_stem:
        return _event_count(row)
    matches = [
        name for name in file_counts if Path(str(name)).stem.casefold() == label_stem
    ]
    if len(matches) == 1:
        value = _positive_int(file_counts.get(matches[0]))
        if value is not None:
            return value
    return _event_count(row)


def _selected_target_file_identities(carrier: dict[str, Any]) -> list[str]:
    targets = carrier_targets(carrier.get("selected_target_files"))
    explicit = str(carrier.get("selected_target_file") or "").strip()
    if explicit and explicit not in targets:
        targets.append(explicit)
    return targets


def event_counts_for_recordings(
    row: dict[str, Any],
    targets: list[str],
    scanned_files: list[str] | None,
) -> dict[str, int]:
    """Bind per-file evidence inside the scan; bare legacy keys must be unique."""
    raw = _dict(row.get("file_counts"))
    if not raw:
        return {}
    if scanned_files:
        scope = scanned_files
    else:
        # Older previews omit the scan list. Both the requested targets and the
        # available evidence identify which full paths share the same basename.
        scope = (
            list(
                dict.fromkeys(
                    path for path in [*targets, *raw] if path != path_basename(path)
                )
            )
            or targets
        )
    counts = bind_file_choices(raw, scope)
    resolved = reviewed_target_paths(targets, scope)
    return {
        target: count
        for target, path in resolved.items()
        if (count := _positive_int(counts.get(path))) is not None
    }


def _committed_positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return int(value)


def _is_integer_zero(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == 0


def _excluded(row: dict[str, Any]) -> bool:
    text = " ".join(
        str(row.get(key) or "").lower() for key in ("use_as", "reason", "evidence")
    )
    return any(
        token in text
        for token in (
            "artifact",
            "artefact",
            "boundary",
            "ignore",
            "system",
            "exclude",
            "bad",
        )
    )


def _numeric_field_summary(
    field: str,
    numeric_rows: int,
    label_rows: int | None,
    stats: dict[str, Any],
) -> str:
    count_text = (
        f"{numeric_rows}/{label_rows} numeric rows"
        if label_rows is not None
        else f"{numeric_rows} numeric rows"
    )
    min_value = stats.get("min")
    max_value = stats.get("max")
    if min_value is not None and max_value is not None:
        return f"{field}: {count_text}, range {min_value:g} to {max_value:g}."
    return f"{field}: {count_text}."


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and value >= 0:
        return value
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}
