"""State and change events shared by Data Import wizard steps."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from XBrainLab.backend.load_data.path_identity import (
    normalized_path_identity,
    path_basename,
)


def _paths(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return list(
        dict.fromkeys(str(item).strip() for item in values if str(item).strip())
    )


def _source_key(path: str) -> str:
    return normalized_path_identity(path).rstrip("/")


def is_file_source(path: str) -> bool:
    return bool(Path(path_basename(path)).suffix)


def _covers(source: str, path: str) -> bool:
    """Whether a file or its immediate folder selects this path."""
    key, other = _source_key(source), _source_key(path)
    if not key or not other:
        return False
    return key == other or (
        not is_file_source(source) and key == other.rpartition("/")[0]
    )


def _belongs_to(carrier: dict[str, Any], source: str) -> bool:
    location = str(carrier.get("source_location") or "")
    return _covers(source, str(carrier.get("path") or "")) or (
        bool(location) and _source_key(source) == _source_key(location)
    )


@dataclass
class LabelSourceState:
    """User-selected scopes and the backend's discovered label carriers."""

    initial_sources: list[str]
    extra_sources: list[str]
    excluded_carriers: list[str]
    skip_labels: bool
    all_carriers: list[dict[str, Any]]
    _kinds_by_path: dict[str, str]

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
            carriers = [
                {"name": path_basename(path), "path": path, "source_kind": "auto"}
                for path in _paths(scan.get("label_carriers"))
            ]
        initial = _paths(scan.get("label_sources"))
        kinds = scan.get("label_carrier_sources")
        return cls(
            initial,
            list(initial),
            _paths(choices.get("excluded_label_carriers")),
            bool(choices.get("skip_labels")),
            carriers,
            kinds if isinstance(kinds, dict) else {},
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

    def has_visible_carrier(self, source: str) -> bool:
        return any(_belongs_to(row, source) for row in self.visible_carriers())

    def remove_source(self, source: str) -> bool:
        key = _source_key(source)
        kept = [path for path in self.extra_sources if _source_key(path) != key]
        if kept == self.extra_sources:
            return False
        self.extra_sources = kept
        self.excluded_carriers.extend(
            str(row["path"])
            for row in self.visible_carriers()
            if row.get("path")
            and _belongs_to(row, source)
            and not self.is_excluded(str(row["path"]))
        )
        return True

    def remove_carrier(self, path: str) -> bool:
        if not path.strip() or self.is_excluded(path):
            return False
        self.excluded_carriers.append(path)
        self.extra_sources = [
            source
            for source in self.extra_sources
            if not _covers(source, path)
            or (not is_file_source(source) and self.has_visible_carrier(source))
        ]
        return True

    def add_source(self, source: str) -> Literal["restored", "duplicate", "added"]:
        matching = [row for row in self.all_carriers if _belongs_to(row, source)]
        if self.excluded_carriers:
            keys = {
                _source_key(str(row["path"])) for row in matching if row.get("path")
            }
            if is_file_source(source):
                keys.add(_source_key(source))
            kept = [
                path for path in self.excluded_carriers if _source_key(path) not in keys
            ]
            if kept != self.excluded_carriers:
                self.excluded_carriers = kept
                if not any(_covers(path, source) for path in self.extra_sources):
                    initial = next(
                        (
                            path
                            for path in self.initial_sources
                            if _source_key(path) == _source_key(source)
                        ),
                        "",
                    )
                    if initial:
                        self.extra_sources.append(initial)
                    elif not matching or any(
                        str(
                            row.get("source_kind")
                            or self._kinds_by_path.get(str(row.get("path")))
                            or "auto"
                        ).strip()
                        != "auto"
                        for row in matching
                    ):
                        self.extra_sources.append(source)
                return "restored"
        if self.has_visible_carrier(source) or any(
            _covers(loaded, source) or _covers(source, loaded)
            for loaded in self.extra_sources
        ):
            return "duplicate"
        self.extra_sources.append(source)
        return "added"


class WizardStepHost:
    """Host attributes shared by step mixins composed into the Qt wizard."""

    if TYPE_CHECKING:
        _label_sources: LabelSourceState

        def _set_skip_labels(self, skip: bool) -> None: ...
        def _sync_steps_after_label_source_change(self) -> None: ...
        def __getattr__(self, name: str) -> Any: ...
