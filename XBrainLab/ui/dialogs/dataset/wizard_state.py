"""State and change events shared by Data Import wizard steps."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from XBrainLab.backend.load_data.choices import choice_strings
from XBrainLab.backend.load_data.path_identity import (
    normalized_path_identity,
    path_basename,
)

if TYPE_CHECKING:
    from PyQt6.QtWidgets import QComboBox, QPushButton

    from .event_editors import EventEditors
    from .label_placement_draft import CarrierPlacementDraft
    from .load_labels_step import LoadLabelsStep
    from .pairing_view import PairingView
    from .placement_options import PlacementOptions, TargetEvents
    from .source_summary import SourceSummary
    from .wizard_widgets import ReviewGrid

WIZARD_STEPS = (
    ("Choose EEG Data", "EEG"),
    ("Load Labels", "Labels"),
    ("Review Metadata", "Details"),
    ("Match Labels", "Match"),
    ("Review and Import", "Review"),
)


def _source_key(path: str) -> str:
    return normalized_path_identity(path).rstrip("/")


def _carrier_sources(carrier: dict[str, Any]) -> set[str]:
    """Use the carrier, its immediate folder and the scanner's recorded source."""
    path = _source_key(str(carrier.get("path") or ""))
    keys = {path, path.rpartition("/")[0]} - {""}
    if location := str(carrier.get("source_location") or ""):
        keys.add(_source_key(location))
    return keys


def _carriers_by_source(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    by_source: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        for source in _carrier_sources(row):
            by_source.setdefault(source, []).append(row)
    return by_source


@dataclass
class LabelSourceState:
    """User-selected scopes and the backend's discovered label carriers."""

    initial_sources: list[str]
    extra_sources: list[str]
    excluded_carriers: list[str]
    skip_labels: bool
    all_carriers: list[dict[str, Any]]
    _folder_keys: set[str]

    @classmethod
    def from_review(
        cls, scan: dict[str, Any], preview: dict[str, Any], choices: dict[str, Any]
    ) -> LabelSourceState:
        if "label_carrier_preview" in preview:
            raw = preview["label_carrier_preview"]
            carriers = (
                [row for row in raw if isinstance(row, dict)]
                if isinstance(raw, list)
                else []
            )
        else:
            origins = scan.get("label_carrier_sources") or {}
            carriers = []
            for path in choice_strings(scan.get("label_carriers")):
                origin = origins.get(path) if isinstance(origins, dict) else None
                selected = bool(origin and origin != "auto")
                carriers.append(
                    {
                        "name": path_basename(path),
                        "path": path,
                        "source_kind": "user_added" if selected else "auto_discovered",
                        "source_location": origin if selected else "",
                    }
                )
        initial = choice_strings(scan.get("label_sources"))
        folder_keys = {
            _source_key(path)
            for path in choice_strings(scan.get("label_source_folders"))
        }
        return cls(
            initial,
            list(initial),
            choice_strings(choices.get("excluded_label_carriers")),
            bool(choices.get("skip_labels")),
            carriers,
            folder_keys,
        )

    @property
    def changed(self) -> bool:
        return self.extra_sources != self.initial_sources

    def is_excluded(self, path: str) -> bool:
        key = _source_key(path)
        return bool(key) and any(
            _source_key(item) == key for item in self.excluded_carriers
        )

    def visible_carriers(self) -> list[dict[str, Any]]:
        excluded = {_source_key(path) for path in self.excluded_carriers}
        return [
            row
            for row in self.all_carriers
            if _source_key(str(row.get("path") or "")) not in excluded
        ]

    def source_rows(self) -> tuple[list[str], list[dict[str, Any]], list[str]]:
        """Preserve selection order without rescanning carriers for each source."""
        carriers = self.visible_carriers()
        covered = _carriers_by_source(carriers)
        folders: list[str] = []
        unmatched: list[str] = []
        for source in self.extra_sources:
            key = _source_key(source)
            if key in self._folder_keys:
                folders.append(source)
            elif key not in covered:
                unmatched.append(source)
        return folders, carriers, unmatched

    def remove_source(self, source: str) -> bool:
        key = _source_key(source)
        kept = [path for path in self.extra_sources if _source_key(path) != key]
        if kept == self.extra_sources:
            return False
        self.extra_sources = kept
        removed: set[str] = set()
        for row in self.visible_carriers():
            if row.get("path") and key in _carrier_sources(row):
                path = str(row["path"])
                identity = _source_key(path)
                if not identity or identity not in removed:
                    self.excluded_carriers.append(path)
                    removed.add(identity)
        return True

    def remove_carrier(self, path: str) -> bool:
        if not path.strip() or self.is_excluded(path):
            return False
        key = _source_key(path)
        carrier = next(
            (
                row
                for row in self.all_carriers
                if _source_key(str(row.get("path") or "")) == key
            ),
            {"path": path},
        )
        self.excluded_carriers.append(path)
        emptied = _carrier_sources(carrier)
        for row in self.visible_carriers():
            emptied.difference_update(_carrier_sources(row))
            if not emptied:
                break
        self.extra_sources = [
            source
            for source in self.extra_sources
            if _source_key(source) not in emptied
        ]
        return True

    def add_sources(self, paths: list[str], *, folder: bool = False) -> set[str]:
        """Process one chooser result in order, rebuilding membership for each edit."""
        sources = [text for path in paths if (text := str(path).strip())]
        if not sources:
            return set()
        by_source = _carriers_by_source(self.all_carriers)
        selected = {_source_key(path) for path in self.extra_sources} - {""}
        parents = {key.rpartition("/")[0] for key in selected}
        initial = {_source_key(path): path for path in reversed(self.initial_sources)}
        excluded = {_source_key(path) for path in self.excluded_carriers}
        outcomes: set[str] = set()
        set_kind = self._folder_keys.add if folder else self._folder_keys.discard
        for source in sources:
            key = _source_key(source)
            set_kind(key)

            matching = by_source.get(key, [])
            restored = {
                _source_key(str(row["path"])) for row in matching if row.get("path")
            }
            if not folder:
                restored.add(key)
            covered = key in selected or key.rpartition("/")[0] in selected
            selected_path = source
            if not excluded.isdisjoint(restored):
                outcomes.add("restored")
                excluded.difference_update(restored)
                # Restoring a nearby auto-discovered file needs no extra source.
                discovered = matching and not any(
                    row.get("source_kind") == "user_added" for row in matching
                )
                if covered or (key not in initial and discovered):
                    continue
                selected_path = initial.get(key, source)
            elif (
                covered
                or (key and key in parents)
                or any(
                    _source_key(str(row.get("path") or "")) not in excluded
                    for row in matching
                )
            ):
                outcomes.add("duplicate")
                continue
            else:
                outcomes.add("added")

            self.extra_sources.append(selected_path)
            if key:
                selected.add(key)
                parents.add(key.rpartition("/")[0])

        if "restored" in outcomes:
            self.excluded_carriers = [
                path for path in self.excluded_carriers if _source_key(path) in excluded
            ]
        return outcomes


class WizardStepHost:
    """Host attributes shared by step mixins composed into the Qt wizard."""

    if TYPE_CHECKING:
        preview: dict[str, Any]
        scan_result: dict[str, Any]
        _initial_choices: dict[str, Any]
        _recipe_remaps: dict[str, list[dict[str, Any]]]
        _eeg_file_remap_widgets: dict[str, QComboBox]
        _label_carrier_remap_widgets: dict[str, QComboBox]
        review_grid: ReviewGrid
        save_recipe_check: QPushButton
        labels: LoadLabelsStep
        _label_sources: LabelSourceState
        source: SourceSummary
        pairing: PairingView
        events: EventEditors
        _options: PlacementOptions
        _targets: TargetEvents
        _carrier_plans: dict[str, CarrierPlacementDraft]
        _target_event_code_selection: list[str] | None
        _internal_event_codes: tuple[tuple[str, ...], tuple[str, ...]]

        def _edited_choices(self) -> dict[str, Any]: ...
        def __getattr__(self, name: str) -> Any: ...
