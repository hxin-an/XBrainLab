"""State and change events shared by Data Import wizard steps."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any


@dataclass
class LabelSourceState:
    """Mutable label-source choices owned by the wizard workflow, not one step."""

    initial_sources: list[str] = field(default_factory=list)
    extra_sources: list[str] = field(default_factory=list)
    excluded_carriers: list[str] = field(default_factory=list)
    skip_labels: bool = False

    @classmethod
    def from_initial_sources(cls, sources: list[str]) -> LabelSourceState:
        initial = list(sources)
        return cls(initial_sources=initial, extra_sources=list(initial))

    def label_sources_changed(self) -> bool:
        return self.extra_sources != self.initial_sources

    def exclude_carrier(self, carrier_path: str) -> bool:
        carrier = str(carrier_path).strip()
        if not carrier or carrier in self.excluded_carriers:
            return False
        self.excluded_carriers.append(carrier)
        return True


class WizardStepHost:
    """Host attributes shared by step mixins composed into the Qt wizard."""

    if TYPE_CHECKING:
        _label_sources: LabelSourceState

        def _set_skip_labels(self, skip: bool) -> None: ...
        def _sync_steps_after_label_source_change(self) -> None: ...
        def __getattr__(self, name: str) -> Any: ...
