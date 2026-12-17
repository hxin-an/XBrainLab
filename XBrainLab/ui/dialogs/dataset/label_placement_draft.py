"""Editable placement for one discovered label carrier in the import wizard."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from XBrainLab.backend.load_data.choices import (
    CARRIER_CHOICE_FIELDS,
    carrier_targets,
    target_event_codes,
)
from XBrainLab.backend.load_data.pairing import reviewed_target_paths

_REVIEW_FIELDS = CARRIER_CHOICE_FIELDS | {
    "target_event_codes": "selected_target_event_codes",
    "target_files": "selected_target_files",
}


@dataclass
class CarrierPlacementDraft:
    """Keep backend evidence separate from the user's pending placement."""

    original: dict[str, Any]
    reviewed: dict[str, Any]
    suggested_target: str
    target: str

    @classmethod
    def from_review(
        cls,
        original: dict[str, Any],
        saved: dict[str, Any],
        suggested_target: str,
        recording_keys: dict[str, str],
    ) -> CarrierPlacementDraft:
        reviewed = dict(original)
        for key, field in _REVIEW_FIELDS.items():
            if key in saved:
                reviewed[field] = saved[key]
        target = str(reviewed.get("selected_target_file") or suggested_target).strip()
        if target:
            if target in recording_keys:
                target = recording_keys[target]
            elif target != suggested_target:
                resolved = reviewed_target_paths([target], list(recording_keys))
                # An excluded target requires an explicit reassignment.
                target = (
                    recording_keys[resolved[target]] if target in resolved else target
                )
        draft = cls(original, reviewed, suggested_target, target)
        draft.overlay_value_decisions(saved.get("value_decisions"))
        return draft

    def overlay_value_decisions(self, edits: Any) -> None:
        evidence = self.reviewed.get("value_decisions")
        if not isinstance(evidence, dict) or not isinstance(edits, dict) or not edits:
            return
        # Only semantic choices are editable. Counts, source, and observations
        # stay tied to the reviewed EEG, even if a recipe contains old evidence.
        decisions = dict(evidence)
        for raw_value, choice in edits.items():
            baseline = evidence.get(str(raw_value))
            if not isinstance(baseline, dict) or not isinstance(choice, dict):
                continue
            decision = dict(baseline)
            for key in (
                "role",
                "keep_event",
                "use_as_class",
                "class_name",
                "suggested_name",
                "decision_source",
            ):
                if key in choice:
                    decision[key] = choice[key]
            decision["_staged_user_choice"] = True
            decisions[str(raw_value)] = decision
        self.reviewed["value_decisions"] = decisions

    @staticmethod
    def anchor_time_model(
        anchor: str, carrier: dict[str, Any], *, fallback: str
    ) -> str:
        """Infer units from the selected column when the user has not chosen units."""
        anchor = anchor.strip().lower()
        if "sample" in anchor:
            return "sample_index"
        if "timestamp" in anchor or "lsl" in anchor:
            return "relative_time"
        if any(token in anchor for token in ("onset", "time", "latency")):
            if not carrier or str(carrier.get("format") or "").strip() in {
                "BIDS events",
                "CSV",
                "TSV",
            }:
                return "seconds"
            return "relative_time"
        return fallback

    def event_targets(
        self, selection: list[str] | None, defaults: list[str]
    ) -> list[str]:
        """The combined checkbox display is a shared edit only after a toggle."""
        if selection is not None:
            return selection
        if self.reviewed.get("placement_method") not in (None, "eeg_event"):
            return defaults
        return (
            target_event_codes(
                self.reviewed.get("selected_target_event_codes"),
                self.reviewed.get("selected_anchor") if defaults else None,
            )
            or defaults
        )

    def _original_value(self, key: str) -> str:
        if key == "target_file":
            return self.suggested_target
        return str(self.original.get(CARRIER_CHOICE_FIELDS[key]) or "").strip()

    def edited_choices(
        self,
        rule: dict[str, str],
        *,
        displayed_anchor: str,
        selection: list[str] | None,
        defaults: list[str],
        decisions: dict[str, Any] | None,
    ) -> dict[str, Any]:
        current = {
            key: str(self.reviewed.get(CARRIER_CHOICE_FIELDS[key]) or "").strip()
            for key in ("label_field", "anchor", "granularity", "role")
        }
        current["role"] = current["role"] or "external labels"
        current.update(rule)
        current["target_file"] = self.target
        placement = rule["placement_method"]
        target_codes = []
        fallback = self._original_value("time_model") or "trial_order"
        if placement == "eeg_event":
            time_model = fallback
            target_codes = self.event_targets(selection, defaults)
            if target_codes and current["anchor"] not in target_codes:
                current["anchor"] = target_codes[0]
        else:
            time_model = rule.get("time_model") or self.anchor_time_model(
                displayed_anchor, self.original, fallback=fallback
            )
        if placement == "time_field":
            current["time_model"] = time_model
        changed: dict[str, Any] = {
            key: value
            for key, value in current.items()
            if value and value != self._original_value(key)
        }
        if decisions:
            changed["value_decisions"] = decisions
        if target_codes and (
            changed
            or target_codes
            != carrier_targets(self.original.get("selected_target_event_codes"))
        ):
            changed["target_event_codes"] = target_codes
        if changed:
            # A changed rule must replay on its own. Persist a target override
            # only when the user changed the automatic pairing.
            if time_model:
                changed["time_model"] = time_model
            for key, value in current.items():
                if key != "target_file" and value:
                    changed.setdefault(key, value)
        return changed
