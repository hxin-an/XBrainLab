"""Choices derived from the reviewed carriers and the fixed EEG event index."""

from __future__ import annotations

from typing import Any

from XBrainLab.backend.event_semantics import internal_event_code_from_row
from XBrainLab.backend.load_data.choices import choice_strings
from XBrainLab.ui.dialogs.dataset.internal_event_step import (
    event_count,
    event_count_text,
)
from XBrainLab.ui.dialogs.dataset.label_placement_draft import CarrierPlacementDraft
from XBrainLab.ui.dialogs.dataset.placement_review import int_value
from XBrainLab.ui.dialogs.dataset.wizard_widgets import label_choice_display


class TargetEvents:
    """Index the recording evidence once, independently of editable roles."""

    def __init__(self, payload: dict[str, Any]):
        self.by_code: dict[str, dict[str, Any]] = {}
        # A code may occur in several evidence groups. Retain its first
        # counts but use the highest display priority across the groups.
        order: dict[str, tuple[int, str]] = {}
        for key in ("not_used_events", "candidate_label_events", "candidate_events"):
            rows = payload.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict) or not (
                    code := internal_event_code_from_row(row)
                ):
                    continue
                self.by_code.setdefault(code, row)
                rank = self.sort_key(row)
                order[code] = min(order.get(code, rank), rank)

        self.rows = [
            self.by_code[code] for code in sorted(order, key=order.__getitem__)
        ]
        self.choices: list[tuple[str, str]] = []
        for row in self.rows:
            code = internal_event_code_from_row(row)
            use_as = str(row.get("use_as") or row.get("reason") or "").strip()
            display = " · ".join(filter(None, (code, use_as, event_count_text(row))))
            self.choices.append((display, code))

    def sort_key(self, row: dict[str, Any]) -> tuple[int, str]:
        use_as = str(row.get("use_as") or row.get("reason") or "").lower()
        evidence = str(row.get("evidence") or "").lower()
        if "trial timing" in use_as or "candidate total" in evidence:
            rank = 0
        elif "class label" in use_as:
            rank = 1
        elif self.event_row_is_excluded(row):
            rank = 3
        else:
            rank = 2
        return (rank, internal_event_code_from_row(row).casefold())

    @staticmethod
    def event_row_is_excluded(row: dict[str, Any]) -> bool:
        use_as = str(row.get("use_as") or row.get("reason") or "").lower()
        return any(
            token in use_as for token in ("artifact", "boundary", "ignore", "system")
        )

    @staticmethod
    def event_count_value(row: dict[str, Any]) -> int | None:
        # Occurrence and per-file totals are display evidence only, not placement.
        count = event_count(
            row, ("event_count", "total_events", "count", "total_count")
        )
        return int(count) if isinstance(count, str) else count

    def selected_count(self, codes: list[str]) -> int | None:
        total: int | None = None
        for code in codes:
            row = self.by_code.get(code.strip())
            if row is None:
                continue
            count = self.event_count_value(row)
            if count is None:
                return None
            total = (total or 0) + count
        return total

    def excluded_count(self) -> int:
        total = 0
        for row in self.rows:
            if not self.event_row_is_excluded(row):
                continue
            total += self.event_count_value(row) or 0
        return total

    def matching_codes(self, label_rows: int) -> list[str]:
        """Prefer a complete class set, then one compatible event train."""
        candidate_rows = [
            row
            for row in self.rows
            if "class label" in str(row.get("use_as") or "").lower()
        ]
        candidate_codes = [
            code
            for row in candidate_rows
            if (code := internal_event_code_from_row(row))
        ]
        candidate_total = sum(
            self.event_count_value(row) or 0 for row in candidate_rows
        )
        if candidate_codes and candidate_total == label_rows:
            return candidate_codes
        for row in self.rows:
            if self.event_row_is_excluded(row):
                continue
            code = internal_event_code_from_row(row)
            if code and self.event_count_value(row) == label_rows:
                return [code]
        return []


class PlacementOptions:
    """Rebuild derived choices when the user changes the visible carrier set."""

    def __init__(self, plans: dict[str, CarrierPlacementDraft], targets: TargetEvents):
        self._carrier_plans = plans
        self.targets = targets
        self.label_rows = self._active_label_row_count()
        self.target_codes = self._default_event_order_target_codes()

    def default_placement_method(self) -> str:
        method = self.common_carrier_value("placement_method")
        if method:
            return method
        time_model = self.common_carrier_value("time_model")
        granularity = self.common_carrier_value("granularity")
        if time_model in {"seconds", "relative_time", "sample_index"}:
            return "interval" if granularity == "segment" else "time_field"
        return "eeg_event"

    def duration_field_choices(self) -> list[tuple[str, str]]:
        choices = [("No duration field", "")]
        choices.extend(
            self._carrier_choice_values(
                "selected_duration_field",
                "duration_candidates",
            )
        )
        return choices

    @staticmethod
    def time_model_choices() -> list[tuple[str, str]]:
        return [
            ("Seconds from EEG start", "seconds"),
            ("Sample index", "sample_index"),
            ("Other relative time value", "relative_time"),
        ]

    def default_time_model_value(self, placement_method: str) -> str:
        common = self.common_carrier_value("time_model")
        if common:
            return common
        anchor = self.default_alignment_value(placement_method)
        return self.inferred_time_model_for_anchor(anchor)

    def common_label_field_recommendation(
        self,
        selected_field: str,
    ) -> dict[str, Any]:
        first: dict[str, Any] = {}
        for draft in self._carrier_plans.values():
            raw = draft.original.get("label_field_recommendation")
            if (
                not isinstance(raw, dict)
                or str(raw.get("field") or "").strip() != selected_field
            ):
                continue
            if first:
                if any(
                    str(raw.get(key) or "") != str(first.get(key) or "")
                    for key in ("field", "source", "reason_code")
                ):
                    return {}
            else:
                first = raw
        return first

    @staticmethod
    def bids_label_field_recommendation_text(
        recommendation: dict[str, Any],
    ) -> str:
        source = str(recommendation.get("source") or "").strip()
        if source == "explicit_selection":
            return "Kept from your selection or saved recipe."
        if source != "bids_multi_run_evidence":
            return ""

        reason_code = str(recommendation.get("reason_code") or "").strip()
        copy = {
            "trial_type_over_numeric_value": (
                "Recommended because Trial type contains the class names."
            ),
            "trial_type_has_task_labels": (
                "Recommended because Trial type contains the task labels."
            ),
            "trial_type_is_consistent": (
                "Recommended because Trial type is consistent across the selected runs."
            ),
            "value_is_only_supported_field": (
                "Recommended because Value is the available label field."
            ),
        }
        if reason_code == "value_has_described_classes":
            facts = recommendation.get("facts")
            selected_run_count = 0
            if isinstance(facts, dict):
                try:
                    selected_run_count = max(
                        int(facts.get("selected_run_count") or 0),
                        0,
                    )
                except (TypeError, ValueError):
                    selected_run_count = 0
            if selected_run_count:
                run_word = "run" if selected_run_count == 1 else "runs"
                return (
                    "Recommended from class descriptions across "
                    f"{selected_run_count} selected {run_word}."
                )
            return "Recommended from the BIDS class descriptions."
        return copy.get(reason_code, "Recommended from the selected BIDS data.")

    def bids_class_names_need_review(self) -> bool:
        for draft in self._carrier_plans.values():
            original = draft.original
            if "selected_label_field_levels_available" in original:
                semantics_available = (
                    original.get("selected_label_field_levels_available") is True
                )
            else:
                semantics_available = (
                    original.get("events_json_sidecar_present") is not False
                )
            if semantics_available:
                continue
            decisions = original.get("value_decisions")
            if not isinstance(decisions, dict):
                continue
            for raw_value, raw_decision in decisions.items():
                if not isinstance(raw_decision, dict):
                    continue
                if str(raw_decision.get("decision") or "") == "resolved":
                    continue
                suggested_name = str(raw_decision.get("suggested_name") or "").strip()
                class_name = str(raw_decision.get("class_name") or "").strip()
                if not class_name and suggested_name in {"", str(raw_value).strip()}:
                    return True
        return False

    def label_field_rule_choices(self) -> list[tuple[str, str]]:
        choices = self._carrier_choice_values(
            "selected_label_field",
            "label_candidates",
        )
        if len(self._carrier_values("selected_label_field")) > 1:
            return [("Mixed selections - review", ""), *choices]
        return choices or [("Needs review", "")]

    def default_alignment_value(
        self, placement_method: str, choices: list[tuple[str, str]] | None = None
    ) -> str:
        current = self.common_carrier_value("selected_anchor")
        if placement_method == "eeg_event" and current in {"", "trial order"}:
            event_choices = self.targets.choices
            if event_choices:
                return event_choices[0][1]
        choices = choices or self.alignment_rule_choices(placement_method)
        values = {value for _display, value in choices}
        if current and current in values:
            return current
        if choices:
            return choices[0][1]
        return current

    def alignment_rule_choices(
        self,
        placement_method: str,
    ) -> list[tuple[str, str]]:
        method = placement_method
        if method == "eeg_event":
            event_choices = self.targets.choices
            if event_choices:
                return event_choices
        candidate_key = {
            "time_field": "time_field_candidates",
            "interval": "interval_start_candidates",
            "event_code": "event_code_candidates",
        }.get(method, "anchor_candidates")
        choices = self._carrier_choice_values("selected_anchor", candidate_key)
        if method in {"time_field", "interval", "event_code"}:
            choices = [choice for choice in choices if choice[1] != "trial order"]
        elif not any(value == "trial order" for _, value in choices):
            choices.append(("Trial order", "trial order"))
        return choices or [("Needs review", "")]

    def inferred_time_model_for_anchor(self, anchor: str) -> str:
        first = next(iter(self._carrier_plans.values()), None)
        common = self.common_carrier_value("time_model")
        allowed = {value for _display, value in self.time_model_choices()}
        return CarrierPlacementDraft.anchor_time_model(
            anchor,
            first.original if first else {},
            fallback=common if common in allowed else "seconds",
        )

    def _carrier_choice_values(
        self,
        selected_key: str,
        candidate_key: str,
    ) -> list[tuple[str, str]]:
        values: list[str] = []
        for draft in self._carrier_plans.values():
            values.append(str(draft.reviewed.get(selected_key) or ""))
            values.extend(choice_strings(draft.reviewed.get(candidate_key)))
        return [
            (label_choice_display(value), value) for value in choice_strings(values)
        ]

    @staticmethod
    def label_use_choices() -> list[tuple[str, str]]:
        return [
            ("Class labels", "class cue labels"),
            ("External labels", "external labels"),
            ("Event markers", "trial anchors"),
            ("Responses", "response labels"),
            ("Artifacts", "artifact markers"),
            ("Ignore", "ignored markers"),
        ]

    def _carrier_values(self, field: str) -> set[str]:
        return {
            value
            for draft in self._carrier_plans.values()
            if (value := str(draft.reviewed.get(field) or "").strip())
        }

    def common_carrier_value(self, key: str) -> str:
        values = self._carrier_values(key)
        return next(iter(values)) if len(values) == 1 else ""

    def _active_label_row_count(self) -> int | None:
        counts = [
            count
            for draft in self._carrier_plans.values()
            if (count := int_value(draft.original.get("label_row_count"))) is not None
            and count >= 0
        ]
        return sum(counts) if counts else None

    def _default_event_order_target_codes(self) -> list[str]:
        """Derive defaults only when the set of visible carriers changes."""
        values: dict[str, None] = {}
        for draft in self._carrier_plans.values():
            raw = draft.reviewed.get("selected_target_event_codes")
            if isinstance(raw, (list, tuple, set)):
                for value in raw:
                    if text := str(value).strip():
                        values[text] = None
        if values:
            return list(values)
        original_anchor = self.common_carrier_value("selected_anchor")
        if original_anchor and original_anchor != "trial order":
            return [original_anchor]
        label_rows = self.label_rows
        if label_rows is None:
            return []
        return self.targets.matching_codes(label_rows)

    def event_order_check_text(
        self,
        paired: str,
        codes: list[str],
        alignment: str,
        field: str,
    ) -> str:
        label_rows = self.label_rows
        target_count = self.targets.selected_count(codes)
        excluded = self.targets.excluded_count()
        parts = [
            paired,
            field,
            "EEG event order",
        ]
        if target_count is None and alignment and alignment != "Needs review":
            parts.append(f"at {alignment}")
        if label_rows is not None:
            parts.append(f"{label_rows} label rows")
        if target_count is not None:
            parts.append(f"{target_count} selected EEG events")
        advice = ""
        if label_rows is not None and target_count is not None:
            matched = min(label_rows, target_count)
            parts.append(f"{matched} matched")
            if target_count > label_rows:
                advice = "Uncheck extra target events or choose another label field"
                difference = target_count - label_rows
                event_word = "event" if difference == 1 else "events"
                verb = "has" if difference == 1 else "have"
                parts.append(f"{difference} selected EEG {event_word} {verb} no label")
            if label_rows > target_count:
                advice = "Select more target events or check the label file"
                difference = label_rows - target_count
                row_word = "row" if difference == 1 else "rows"
                verb = "has" if difference == 1 else "have"
                parts.append(
                    f"{difference} label {row_word} {verb} no selected EEG event"
                )
        if excluded:
            parts.append(f"{excluded} EEG events excluded")
        if advice:
            parts.append(advice)
        return " · ".join(parts)
