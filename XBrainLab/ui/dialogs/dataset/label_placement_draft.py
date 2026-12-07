"""Editable placement for one discovered label carrier in the import wizard."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from XBrainLab.backend.load_data.choices import CARRIER_CHOICE_FIELDS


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
        available_targets: set[str],
    ) -> CarrierPlacementDraft:
        reviewed = dict(original)
        fields = CARRIER_CHOICE_FIELDS | {
            "target_event_codes": "selected_target_event_codes",
            "target_files": "selected_target_files",
        }
        for key, field in fields.items():
            if key in saved:
                reviewed[field] = saved[key]
        target = str(reviewed.get("selected_target_file") or suggested_target).strip()
        draft = cls(
            original,
            reviewed,
            suggested_target,
            target if target in available_targets else "",
        )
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

    def edited_choices(
        self,
        rule: dict[str, str],
        *,
        placement: str,
        duration_field: str,
        time_model: str,
        target_codes: list[str],
        decisions: dict[str, Any] | None,
    ) -> dict[str, Any]:
        current = {
            key: str(self.reviewed.get(CARRIER_CHOICE_FIELDS[key]) or "").strip()
            for key in ("label_field", "anchor", "granularity", "role")
        }
        current["role"] = current["role"] or "external labels"
        current.update(rule)
        current.update(
            target_file=self.target,
            placement_method=placement,
            duration_field=duration_field,
        )
        baseline = {
            key: str(self.original.get(CARRIER_CHOICE_FIELDS[key]) or "").strip()
            for key in current
        }
        baseline["target_file"] = self.suggested_target
        changed: dict[str, Any] = {
            key: value
            for key, value in current.items()
            if value and value != baseline[key]
        }
        if decisions:
            changed["value_decisions"] = decisions
        if (
            placement == "time_field"
            and time_model
            and time_model != str(self.original.get("time_model") or "").strip()
        ):
            changed["time_model"] = time_model
        original_codes = [
            str(value).strip()
            for value in self.original.get("selected_target_event_codes", [])
            if str(value).strip()
        ]
        if target_codes and target_codes != original_codes:
            changed.update(target_event_codes=target_codes, anchor=target_codes[0])
        if changed:
            # A changed rule must replay on its own. Persist a target override
            # only when the user changed the automatic pairing.
            if time_model:
                changed["time_model"] = time_model
            for key, value in current.items():
                if key != "target_file" and value:
                    changed.setdefault(key, value)
        return changed
