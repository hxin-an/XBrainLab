"""Match Labels page and the decisions shared by both label modes."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, QSignalBlocker, pyqtSignal
from PyQt6.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget

from XBrainLab.backend.load_data.pairing import (
    LabelPairingResult,
    resolve_label_file_pairing,
)
from XBrainLab.ui.dialogs.dataset.event_value_decision_editor import (
    EventValueDecisionEditor,
)
from XBrainLab.ui.dialogs.dataset.label_placement_draft import (
    CarrierPlacementDraft,
    reviewed_placements,
)
from XBrainLab.ui.dialogs.dataset.pairing_view import PairingView
from XBrainLab.ui.dialogs.dataset.placement_options import (
    PlacementOptions,
    TargetEvents,
)
from XBrainLab.ui.dialogs.dataset.placement_panels import conversion_card

from .internal_event_step import InternalEventStep
from .label_placement_step import LabelPlacementStep
from .placement_panels import set_combo_current_data
from .review_import_presenter import (
    internal_label_placement_summary,
    label_source_summary,
)
from .source_summary import SourceSummary
from .wizard_state import LabelSourceState
from .wizard_widgets import (
    card,
    combo_current_data,
    label_source_selector,
    panel_header,
)


@dataclass(frozen=True)
class MatchReview:
    """Current placement checks shared by navigation, submission and summary."""

    needs_review: bool
    pairing: LabelPairingResult | None = None
    needs_conversion: bool = False


class MatchLabelsStep(QObject):
    """Coordinate the mounted editors with the active source and recording set."""

    changed = pyqtSignal()
    rule_changed = pyqtSignal()
    resized = pyqtSignal()
    restore_labels = pyqtSignal()
    load_labels = pyqtSignal()

    def __init__(
        self,
        parent: QWidget,
        source: SourceSummary,
        sources: LabelSourceState,
        choices: dict[str, Any],
    ) -> None:
        super().__init__(parent)
        self._dialog = parent
        self.source = source
        self.sources = sources
        self.initial = choices
        self.internal = InternalEventStep(
            source,
            choices,
            lambda: self.changed.emit(),
            self.resized.emit,
            self._register_match_advanced_widget,
        )
        self._targets = TargetEvents(self.internal.payload)
        self.plans = reviewed_placements(
            sources, source.recordings, choices.get("label_carrier_choices"), {}, {}
        )

    def build(self, title: str, layout: QVBoxLayout) -> None:
        self.match_advanced_toggle = QPushButton("Advanced details")
        self.match_advanced_toggle.setObjectName("DataImportTertiaryButton")
        self.match_advanced_toggle.setCheckable(True)
        self.match_advanced_toggle.setChecked(False)
        self.match_advanced_toggle.setToolTip("Show event roles and source evidence.")
        self.match_advanced_toggle.toggled.connect(self._set_match_advanced_visible)
        layout.addWidget(
            panel_header(
                title,
                action=self.match_advanced_toggle,
            )
        )

        label_source_card, label_source_layout = card("Label source")
        self.label_source_mode_combo = label_source_selector(
            self._dialog,
            label_source_layout,
            loaded=bool(self.plans),
            bids=self.source.is_bids,
            embedded=str(self.initial.get("label_carrier") or "").strip()
            == "embedded_events",
        )
        self.label_source_mode_combo.currentIndexChanged.connect(
            self._handle_label_source_mode_changed
        )
        self.label_source_mode_combo.activated.connect(self._restore_skipped_source)
        layout.addWidget(label_source_card)

        self.internal_event_card, internal_event_layout = card(
            "Events inside EEG files"
        )
        self.internal.build_status(internal_event_layout)
        layout.addWidget(self.internal_event_card)

        self.pairing_card, pairing_layout = card("File pairing")
        self.pairing = PairingView(
            pairing_layout, self.source.recordings, self._refresh_pairing_status
        )
        self.pairing.populate(self.plans)
        layout.addWidget(self.pairing_card)

        self.label_table_fallback_card, self.label_table_fallback_reason_label = (
            conversion_card(
                self._dialog,
                lambda: self.load_labels.emit(),
            )
        )
        layout.addWidget(self.label_table_fallback_card)

        self._build_values(layout)
        self.internal.build(layout)
        self._refresh_mode()
        self._set_match_advanced_visible(False)

    def _build_values(self, layout: QVBoxLayout) -> None:
        self.placement = LabelPlacementStep(
            self._dialog,
            self.source,
            self.pairing,
            PlacementOptions(self.plans, self._targets),
            self._register_match_advanced_widget,
            self._rule_changed,
        )
        self.label_values_card, label_values_layout = card("Label values and placement")
        self.label_values_card_title = self.label_values_card.findChild(
            QLabel,
            "DataImportCardTitle",
        )
        self.placement.build_values(label_values_layout)
        self.event_value_editor = EventValueDecisionEditor(
            self._event_value_carrier_plans(),
            self.label_values_card,
        )
        self.event_value_editor.decisions_changed.connect(self.changed.emit)
        label_values_layout.addWidget(self.event_value_editor)
        self.placement.build_controls(label_values_layout)
        layout.addWidget(self.label_values_card)

    def _register_match_advanced_widget(self, widget: QWidget) -> None:
        widget.setProperty("advancedEvidence", True)
        widget.setVisible(self.match_advanced_toggle.isChecked())

    def _set_match_advanced_visible(self, visible: bool) -> None:
        # Detached event tables are deleted on the next Qt turn. Only update
        # descendants of the current tables, without keeping old wrappers.
        for panel in (self.placement.placement_detail_stack, self.internal.event_group):
            for label in panel.findChildren(QLabel):
                if label.property("advancedEvidence"):
                    label.setVisible(visible)
        self.event_value_editor.set_advanced_visible(visible)
        self.resized.emit()

    def mode(self) -> str:
        return combo_current_data(self.label_source_mode_combo)

    @property
    def active_files(self) -> dict[str, CarrierPlacementDraft] | None:
        """None means file labels are inactive. An empty mapping needs a file."""
        if self.sources.skip_labels or self.mode() != "loaded_label_files":
            return None
        return self.plans

    def _refresh_mode(self) -> None:
        mode = self.mode()
        external = mode == "loaded_label_files"
        has_values = external and self.event_value_editor.has_rows()
        self.internal.refresh(
            internal=mode == "internal_events", value_editor=has_values
        )
        bids = self.source.is_bids
        reason = self.placement.fallback_reason()
        fallback = external and bool(reason)
        show_values = external and not fallback
        self.pairing_card.setVisible(external and not bids)
        self.label_values_card.setVisible(show_values)
        self.event_value_editor.setVisible(show_values and has_values)
        self.placement.placement_card.setVisible(show_values and not bids)
        if self.label_values_card_title is not None:
            self.label_values_card_title.setText(
                "BIDS label values" if bids else "Label values and placement"
            )
        self._refresh_label_table_fallback(reason)

        details = self.internal.events.roles or self.internal.events.names
        self.internal_event_card.setVisible(
            not external and not details and not any(self.internal.codes)
        )
        self.internal.event_group.setVisible(
            (bool(details) or self.internal.event_layout.count() > 1)
            and not fallback
            and (not external or bool(self.internal.events.names))
        )
        self.resized.emit()

    def _restore_skipped_source(self) -> None:
        # A user may choose the current item to undo Skip. A changed index
        # has already rebuilt the editors and cleared Skip before activation.
        if self.sources.skip_labels:
            self._handle_label_source_mode_changed()

    def _handle_label_source_mode_changed(self) -> None:
        if self.sources.skip_labels:
            self.restore_labels.emit()
        self._refresh_mode()
        self.changed.emit()

    def _refresh_pairing_status(self) -> None:
        self._refresh_label_table_fallback(self.placement.fallback_reason())
        self.placement.refresh_status()
        self.changed.emit()

    def _refresh_label_table_fallback(self, reason: str) -> None:
        visible = bool(reason) and self.mode() == "loaded_label_files"
        self.label_table_fallback_card.setVisible(visible)
        if visible:
            self.label_table_fallback_reason_label.setText(reason)
        self.pairing.refresh(reason)

    def _rule_changed(self) -> None:
        self._refresh_label_table_fallback(self.placement.fallback_reason())
        self.rule_changed.emit()

    def refresh_sources(self, select_loaded: bool) -> None:
        self.plans = reviewed_placements(
            self.sources,
            self.source.recordings,
            self.initial.get("label_carrier_choices"),
            self.plans,
            self.event_value_editor.changed_decisions_by_carrier(),
        )
        self.placement.refresh_carriers(PlacementOptions(self.plans, self._targets))
        self.event_value_editor.set_carrier_plans(self._event_value_carrier_plans())
        self.pairing.populate(self.plans)
        # The rows already reflect the current pairing. Set the mode before the
        # single editor rebuild so an intermediate mode cannot reset edits.
        with QSignalBlocker(self.label_source_mode_combo):
            if not self.plans:
                set_combo_current_data(self.label_source_mode_combo, "internal_events")
            elif select_loaded:
                set_combo_current_data(
                    self.label_source_mode_combo, "loaded_label_files"
                )
        self.placement.refresh_status()
        self._handle_label_source_mode_changed()

    def requires_refresh(self) -> bool:
        if self.sources.skip_labels:
            return False
        if self.mode() == "internal_events":
            return not self.internal.payload
        return self.placement.field_changed()

    def values_ready_for_recheck(self) -> bool:
        return (
            self.event_value_editor.is_complete()
            and self.event_value_editor.has_edits()
        )

    def has_bids_events(self) -> bool:
        return self.source.is_bids and any(
            row.get("format") == "BIDS events" and (row.get("path") or row.get("name"))
            for row in self.sources.visible_carriers()
        )

    def edits(self) -> dict[str, Any]:
        internal = self.mode() == "internal_events"
        choices = self.internal.edits()
        selection = choices.get("internal_event_selection")
        if excluded := self.sources.excluded_carriers:
            choices["excluded_label_carriers"] = list(excluded)

        if internal and (selection is not None or self._has_embedded_event_evidence()):
            choices["label_carrier"] = "embedded_events"
            run_mappings = self.initial.get("run_event_mappings")
            if isinstance(run_mappings, dict) and run_mappings:
                choices["run_event_mappings"] = dict(run_mappings)
        else:
            required = self.initial.get("required_label_carriers")
            if isinstance(required, list) and required:
                choices["required_label_carriers"] = list(required)
            if carriers := self.placement.carrier_choices(
                self.event_value_editor.changed_decisions_by_carrier()
            ):
                choices["label_carrier_choices"] = carriers
        return choices

    def _has_embedded_event_evidence(self) -> bool:
        """Check for recording or role evidence without a selection table."""
        event_roles = self.source.preview.get("event_roles")
        return bool(self.source.recordings) or (
            isinstance(event_roles, dict)
            and "internal_events" in {str(key) for key in event_roles}
        )

    def _event_value_carrier_plans(self) -> list[dict[str, Any]]:
        return [draft.reviewed for draft in self.plans.values()]

    def bids_carrier_notes(self) -> Iterator[str]:
        if not self.source.is_bids or not self.active_files:
            return
        for path, draft in self.plans.items():
            carrier = draft.original
            if carrier.get("format") != "BIDS events":
                continue
            name = str(carrier.get("name") or Path(path).name)
            sidecar = carrier.get("events_json_sidecar_present")
            warnings = [
                str(value)
                for value in carrier.get("warnings", []) or []
                if value
                and not (
                    sidecar is True and "events.json sidecar is missing" in str(value)
                )
            ]
            if sidecar is False and not any(
                "events.json" in value for value in warnings
            ):
                warnings.append("events.json sidecar is missing.")
            for warning in warnings:
                yield warning if name in warning else f"{name}: {warning}"

    def review(self, selection: dict[str, Any] | None = None) -> MatchReview:
        if self.sources.skip_labels:
            return MatchReview(False)
        mode = self.mode()
        if mode == "internal_events":
            return MatchReview(self.internal.needs_review(selection))
        if mode != "loaded_label_files":
            return MatchReview(self.placement.incomplete())
        if not self.plans:
            return MatchReview(True)

        pairing = self.pairing_result()
        if self.placement.fallback_reason():
            return MatchReview(True, pairing, needs_conversion=True)
        if self.source.recordings and not pairing.complete:
            return MatchReview(True, pairing)
        if not combo_current_data(self.placement.rule_label_field_combo):
            return MatchReview(True, pairing)
        editor = self.event_value_editor
        if editor.has_rows():
            if not editor.is_complete():
                return MatchReview(True, pairing)
            if self.source.is_bids:
                return MatchReview(False, pairing)
        return MatchReview(self.placement.incomplete(), pairing)

    def pairing_result(self) -> LabelPairingResult:
        # Automatic matches have already populated the selectors. Resolving
        # an empty selection again would silently undo a user's explicit edit.
        if not self.source.is_bids and self.pairing.selectors:
            return self.pairing.selection()
        plans = [{**draft.reviewed, "path": key} for key, draft in self.plans.items()]
        return resolve_label_file_pairing(plans, list(self.source.recordings))

    def source_text(self) -> str:
        if self.sources.skip_labels:
            return "Labels explicitly skipped"
        return label_source_summary(
            source_mode=self.mode(),
            internal_candidate_count=len(self.internal.events.names)
            or len(self.internal.events.roles),
            active_carrier_count=len(self.plans),
            has_bids_events=self.has_bids_events(),
            has_extra_sources=bool(self.sources.extra_sources),
        )

    def placement_text(self, review: MatchReview | None = None) -> str:
        if self.sources.skip_labels:
            return (
                "Supervised epoching and training are unavailable "
                "without reviewed labels"
            )
        if self.mode() == "internal_events":
            return internal_label_placement_summary(
                selected_class_count=len(self.internal.events.names),
                event_role_count=len(self.internal.events.roles),
            )
        if not self.plans:
            return "No external labels selected"
        review = review or self.review()
        if review.needs_conversion:
            return "Label format needs conversion before matching labels to EEG"
        pairing = review.pairing
        if self.source.recordings and pairing and not pairing.complete:
            total = len(self.source.recordings)
            return (
                f"{pairing.matched_count}/{total} EEG files paired · "
                f"{len(pairing.unmatched_eeg_files)} need label"
            )
        editor = self.event_value_editor
        field = (
            self.placement.rule_label_field_combo.currentText().strip() or "Label field"
        )
        method_text = self.placement.method_text().strip()
        if editor.has_rows() and self.source.is_bids:
            method = method_text or "Placement needs review"
            unresolved = editor.unresolved_values()
            if unresolved:
                return f"{len(unresolved)} event values need review"
            return f"{field} · {method} · {editor.row_count()} event values reviewed"
        return self.placement.summary(field, method_text)
