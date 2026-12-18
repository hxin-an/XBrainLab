"""Recording-to-carrier selectors backed by the existing placement drafts."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QSignalBlocker, Qt
from PyQt6.QtGui import QStandardItem, QStandardItemModel
from PyQt6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from XBrainLab.backend.load_data.pairing import LabelPairingResult
from XBrainLab.backend.load_data.path_identity import file_choice_keys
from XBrainLab.ui.dialogs.dataset.label_placement_draft import CarrierPlacementDraft
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    clear_layout,
    empty_state,
    list_preview,
    pairing_header_label,
    prepare_table_combo,
)


class PairingView:
    """Share options across all selectors and keep edits on the carrier drafts."""

    def __init__(
        self,
        layout: QVBoxLayout,
        recordings: dict[str, str],
        changed: Callable[[], None],
    ) -> None:
        self.selectors: dict[str, QComboBox] = {}
        self.badges: dict[str, QLabel] = {}
        self._recordings = recordings
        self._changed = changed
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)
        self.summary = QLabel()
        self.summary.setObjectName("DataImportPairingSummary")
        self.summary.setWordWrap(True)
        header.addWidget(self.summary, stretch=1)
        layout.addLayout(header)

        self.rows = QWidget()
        self.rows.setObjectName("DataImportPairingRows")
        self._layout = QVBoxLayout(self.rows)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(5)
        layout.addWidget(self.rows)

    def populate(self, plans: dict[str, CarrierPlacementDraft]) -> None:
        self._plans = plans
        for selector in self.selectors.values():
            selector.blockSignals(True)
        self.selectors.clear()
        self.badges.clear()
        clear_layout(self._layout)
        if not self._plans:
            self._layout.addWidget(
                empty_state(
                    "No loaded label files. This import will use internal EEG "
                    "events only if they can be interpreted.",
                )
            )
            return
        eeg_files = self._recordings.values()
        if not eeg_files:
            self._layout.addWidget(
                empty_state(
                    "No selected EEG files are available for label matching.",
                )
            )
            return
        header = self._pairing_header_row()
        self._layout.addWidget(header)
        # Options belong to this set of rows. Only the selection is per recording.
        options = QStandardItemModel(header)
        keys = file_choice_keys(self._plans)
        placeholder = QStandardItem("Choose label file")
        placeholder.setData("", Qt.ItemDataRole.UserRole)
        options.appendRow(placeholder)
        for key, draft in self._plans.items():
            name = key if keys[key] == key else self._label_file_display(draft.original)
            option = QStandardItem(name)
            option.setData(key, Qt.ItemDataRole.UserRole)
            options.appendRow(option)
        indices = self._pairing_indices()
        for eeg_file in eeg_files:
            self._layout.addWidget(
                self._pairing_row(eeg_file, options, indices.get(eeg_file, 0))
            )
        self._notice = QLabel()
        self._notice.setWordWrap(True)
        self._notice.setObjectName("DataImportPairingNotice")
        self._layout.addWidget(self._notice)

    def _pairing_header_row(self) -> QFrame:
        header = QFrame()
        header.setObjectName("DataImportPairingHeader")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(10, 2, 10, 2)
        layout.setSpacing(10)
        layout.addWidget(pairing_header_label("EEG file"), stretch=3)
        layout.addWidget(pairing_header_label("Label file"), stretch=3)
        layout.addWidget(pairing_header_label("Status", 92))
        return header

    def _pairing_row(
        self, eeg_file: str, options: QStandardItemModel, index: int
    ) -> QFrame:
        row = QFrame()
        row.setObjectName("DataImportPairingRow")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(10)

        eeg_label = QLabel(eeg_file)
        eeg_label.setObjectName("DataImportPairingFile")
        eeg_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(eeg_label, stretch=3)

        selector = QComboBox(self.rows)
        prepare_table_combo(selector)
        selector.setToolTip("Choose the label file that applies to this EEG file.")
        selector.setModel(options)
        selector.setCurrentIndex(index)
        self.selectors[eeg_file] = selector
        selector.currentIndexChanged.connect(
            lambda _index, eeg=eeg_file, widget=selector: self._assign_label_to_eeg(
                eeg,
                widget,
            )
        )
        layout.addWidget(selector, stretch=3)

        badge = QLabel()
        badge.setObjectName("DataImportPairingBadge")
        badge.setFixedWidth(92)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badges[eeg_file] = badge
        layout.addWidget(badge)
        return row

    def _pairing_indices(self) -> dict[str, int]:
        # Index zero is the placeholder. Preserve the first matching file.
        indices: dict[str, int] = {}
        for index, draft in enumerate(self._plans.values(), 1):
            for target in draft.targets:
                indices.setdefault(target, index)
        return indices

    def _assign_label_to_eeg(self, eeg_file: str, selector: QComboBox) -> None:
        selected_key = str(selector.currentData() or "")
        for key, draft in self._plans.items():
            if key == selected_key:
                # Only a reviewed shared source may retain multiple assignments.
                if eeg_file in draft.initial_targets and len(draft.initial_targets) > 1:
                    draft.targets = tuple(
                        target
                        for target in draft.initial_targets
                        if target == eeg_file or target in draft.targets
                    )
                else:
                    draft.targets = (eeg_file,)
            elif eeg_file in draft.targets:
                draft.targets = tuple(t for t in draft.targets if t != eeg_file)
        self._changed()

    @staticmethod
    def _label_file_display(original: dict[str, Any]) -> str:
        return str(original.get("name") or Path(str(original.get("path") or "")).name)

    def refresh(self, fallback: str) -> None:
        indices = self._pairing_indices()
        for eeg_file, selector in self.selectors.items():
            index = indices.get(eeg_file, 0)
            if selector.currentIndex() != index:
                with QSignalBlocker(selector):
                    selector.setCurrentIndex(index)

        unused = [
            draft.original
            for draft in self._plans.values()
            if not any(t in self.selectors for t in draft.targets)
        ]
        if self.selectors:
            names = [self._label_file_display(row) for row in unused[:4]]
            self._notice.setText(
                "Unused label file(s): " + list_preview(names, total=len(unused))
                if unused
                else ""
            )
            self._notice.setVisible(bool(unused))
        self.summary.setText(self._pairing_summary_text(fallback, len(unused)))
        paired = ("Needs setup", "review") if fallback else ("Paired", "matched")
        for eeg_file, selector in self.selectors.items():
            badge = self.badges[eeg_file]
            text, state = (
                paired if selector.currentData() else ("Needs label", "review")
            )
            if badge.text() != text:
                badge.setText(text)
            if badge.property("pairingState") != state:
                badge.setProperty("pairingState", state)
                style = badge.style()
                if style is not None:
                    style.unpolish(badge)
                    style.polish(badge)

    def _pairing_summary_text(self, fallback_reason: str, unassigned: int) -> str:
        if not self._plans:
            return "No label files loaded."
        total = len(self._recordings)
        matched = self.matched_count()
        needs_review = total - matched
        parts = [f"{matched}/{total} EEG files paired"]
        if needs_review:
            parts.append(f"{needs_review} need label")
        if unassigned:
            parts.append(f"{unassigned} unused label file(s)")
        if fallback_reason:
            parts.append("label format needs conversion")
        elif len(parts) == 1:
            parts.append("ready to place on EEG")
        return " · ".join(parts)

    def selection(self) -> LabelPairingResult:
        mapping = {
            path: str(key)
            for path, name in self._recordings.items()
            if (key := self.selectors[name].currentData())
        }
        used = set(mapping.values())
        return LabelPairingResult(
            file_mapping=mapping,
            unmatched_eeg_files=tuple(
                path for path in self._recordings if path not in mapping
            ),
            unused_label_carriers=tuple(key for key in self._plans if key not in used),
        )

    def matched_count(self) -> int:
        return sum(selector.currentIndex() > 0 for selector in self.selectors.values())
