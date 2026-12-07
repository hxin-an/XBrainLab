"""Load Labels step helpers for the Data Import wizard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from XBrainLab.ui.components.presentation import ElidingLabel
from XBrainLab.ui.dialogs.dataset.wizard_state import WizardStepHost, is_file_source


class LoadLabelsStepMixin(WizardStepHost):
    """Render and mutation helpers for the Load Labels step."""

    def _add_label_source_rows(self, layout: QVBoxLayout) -> None:
        carriers = self._label_sources.visible_carriers()
        unmatched_file_sources = [
            source
            for source in self._label_sources.extra_sources
            if is_file_source(source)
            and not self._label_sources.has_visible_carrier(source)
        ]
        dense_rows = len(carriers) + len(unmatched_file_sources) > 6
        folder_sources = [
            source
            for source in self._label_sources.extra_sources
            if not is_file_source(source)
        ]
        for source in folder_sources:
            layout.addWidget(self._source_scope_row(source))
        for carrier in carriers:
            name = str(
                carrier.get("name")
                or Path(str(carrier.get("path", ""))).name
                or "Label source"
            )
            carrier_path = str(carrier.get("path") or "").strip()
            full_detail = self._label_source_detail(carrier, carrier_path)
            layout.addWidget(
                self._source_row(
                    name,
                    (
                        self._compact_label_source_detail(carrier, carrier_path)
                        if dense_rows
                        else full_detail
                    ),
                    remove_button_text="Remove file",
                    remove_tooltip="Remove this label file from the import.",
                    detail_tooltip=full_detail,
                    compact=dense_rows,
                    remove_callback=(
                        lambda _checked=False, item=carrier_path: (
                            self._remove_label_carrier(item)
                        )
                    )
                    if carrier_path
                    else None,
                )
            )

        for source in unmatched_file_sources:
            title, full_detail = self._user_label_source_row(source)
            layout.addWidget(
                self._source_row(
                    title,
                    (
                        self._compact_label_source_detail(
                            {
                                "source_kind": "user_added",
                                "source_location": source,
                            },
                            source,
                        )
                        if dense_rows
                        else full_detail
                    ),
                    remove_button_text="Remove file",
                    remove_tooltip="Remove this loaded label file from the import.",
                    detail_tooltip=full_detail,
                    compact=dense_rows,
                    remove_callback=lambda _checked=False, item=source: (
                        self._remove_label_source(item)
                    ),
                )
            )

    def _has_internal_event_evidence(self) -> bool:
        preview = self.preview.get("internal_event_preview")
        if not isinstance(preview, dict):
            return False
        return any(
            isinstance(preview.get(key), list) and bool(preview[key])
            for key in ("candidate_label_events", "not_used_events")
        )

    def _refresh_label_source_rows(self) -> None:
        self._clear_layout(self.label_source_rows_layout)
        self._add_label_source_rows(self.label_source_rows_layout)
        self.label_source_rows_widget.setVisible(
            self.label_source_rows_layout.count() > 0
        )

    @staticmethod
    def _clear_layout(layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if item is None:
                continue
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def _source_scope_row(self, source: str) -> QFrame:
        row = QFrame()
        row.setObjectName("DataImportSourceScopeRow")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(10)
        source_label = QLabel(f"Label source: {source}")
        source_label.setObjectName("DataImportSourceScopeText")
        source_label.setWordWrap(True)
        source_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        source_label.setToolTip(source)
        source_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(source_label, stretch=1)
        remove_btn = QPushButton("Remove all from this folder")
        remove_btn.setObjectName("DataImportTertiaryButton")
        remove_btn.setToolTip("Remove this folder and all label files it contributed.")
        remove_btn.clicked.connect(
            lambda _checked=False, item=source: self._remove_label_source(item)
        )
        layout.addWidget(remove_btn)
        return row

    def _source_row(
        self,
        title: str,
        detail: str,
        *,
        remove_button_text: str = "Remove",
        remove_tooltip: str = "Remove this loaded label source from the import.",
        detail_tooltip: str | None = None,
        compact: bool = False,
        remove_callback: Any | None = None,
    ) -> QFrame:
        row = QFrame()
        row.setObjectName("DataImportSourceRow")
        row.setProperty("dense", compact)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(10, 6 if compact else 8, 10, 6 if compact else 8)
        layout.setSpacing(10)
        title_label = ElidingLabel(title, row, mode=Qt.TextElideMode.ElideMiddle)
        title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        title_label.setObjectName("DataImportSourceTitle")
        title_label.setToolTip(title)
        detail_label = ElidingLabel(detail, row) if compact else QLabel(detail, row)
        detail_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        detail_label.setObjectName("DataImportSourceDetail")
        detail_label.setWordWrap(not compact)
        detail_label.setToolTip(detail_tooltip or detail)
        detail_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        if compact:
            title_label.setMinimumWidth(150)
            layout.addWidget(title_label, stretch=1)
            if detail:
                layout.addWidget(detail_label, stretch=1)
            else:
                layout.addStretch()
        else:
            text_layout = QVBoxLayout()
            text_layout.setContentsMargins(0, 0, 0, 0)
            text_layout.setSpacing(2)
            text_layout.addWidget(title_label)
            if detail:
                text_layout.addWidget(detail_label)
            layout.addLayout(text_layout, stretch=1)
        if remove_callback is not None:
            remove_btn = QPushButton(remove_button_text)
            remove_btn.setObjectName("DataImportTertiaryButton")
            remove_btn.setToolTip(remove_tooltip)
            remove_btn.clicked.connect(remove_callback)
            layout.addWidget(remove_btn)
        return row

    def _remove_label_source(self, source: str) -> None:
        if self._label_sources.remove_source(source):
            self._refresh_after_label_removal("Removed label source.")

    def _remove_label_carrier(self, carrier_path: str) -> None:
        if self._label_sources.remove_carrier(carrier_path):
            self._refresh_after_label_removal("Removed label file.")

    def _refresh_after_label_removal(self, message: str) -> None:
        self._set_skip_labels(False)
        self._refresh_label_source_rows()
        self._sync_steps_after_label_source_change()
        self.label_sources_label.setText(message)
        self.label_sources_label.setVisible(True)
        self._sync_scroll_policy()

    def _refresh_label_detection(self) -> None:
        message = self._label_detection_text()
        self.label_detection_label.setText(message)
        self.label_detection_label.setVisible(bool(message))

    def _refresh_load_labels_static_state(self) -> None:
        is_bids_source = self._is_bids_source()
        if hasattr(self, "label_sources_card_title_label"):
            self.label_sources_card_title_label.setText(
                "BIDS events.tsv" if is_bids_source else "Label files"
            )
        if hasattr(self, "label_detection_label"):
            self._refresh_label_detection()
        if hasattr(self, "add_label_file_btn"):
            self.add_label_file_btn.setText("Load label file")
            self.add_label_file_btn.setVisible(not is_bids_source)
        if hasattr(self, "add_label_folder_btn"):
            self.add_label_folder_btn.setText("Load label folder")
            self.add_label_folder_btn.setVisible(not is_bids_source)
        if hasattr(self, "label_source_mode_combo"):
            loaded_label = "BIDS events.tsv" if is_bids_source else "Loaded label files"
            for index in range(self.label_source_mode_combo.count()):
                if self.label_source_mode_combo.itemData(index) == "loaded_label_files":
                    self.label_source_mode_combo.setItemText(index, loaded_label)

    def _select_loaded_label_source_if_available(self) -> None:
        if not hasattr(self, "label_source_mode_combo") or not self._carrier_plans:
            return
        self._set_combo_current_data(
            self.label_source_mode_combo,
            "loaded_label_files",
        )

    @staticmethod
    def _empty_state(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("DataImportEmptyState")
        label.setWordWrap(True)
        return label

    @staticmethod
    def _label_source_detail(carrier: dict[str, Any], carrier_path: str) -> str:
        if str(carrier.get("format") or "") == "BIDS events":
            paired_name = LoadLabelsStepMixin._bids_paired_eeg_name(carrier)
            return (
                f"Paired with {paired_name}" if paired_name else "Pairing needs review"
            )
        source_kind = str(carrier.get("source_kind") or "").strip().lower()
        source_location = str(carrier.get("source_location") or "").strip()
        if source_location:
            location_type = "file" if Path(source_location).suffix else "folder"
            action = "Added from" if source_kind == "user_added" else "Found in"
            return f"{action} {location_type}: {source_location}"
        if carrier_path:
            parent = Path(carrier_path).parent.as_posix()
            return f"Found in folder: {parent}"
        return ""

    @staticmethod
    def _compact_label_source_detail(
        carrier: dict[str, Any],
        carrier_path: str,
    ) -> str:
        if str(carrier.get("format") or "") == "BIDS events":
            paired_name = LoadLabelsStepMixin._bids_paired_eeg_name(carrier)
            return (
                f"Paired with {paired_name}" if paired_name else "Pairing needs review"
            )
        source_kind = str(carrier.get("source_kind") or "").strip().lower()
        source_location = str(carrier.get("source_location") or "").strip()
        location = source_location or str(Path(carrier_path).parent)
        location_path = Path(location)
        folder = (
            location_path.parent.name if location_path.suffix else location_path.name
        )
        origin = "Loaded" if source_kind == "user_added" else "Detected nearby"
        return f"{origin} · {folder}" if folder else origin

    @staticmethod
    def _bids_paired_eeg_name(carrier: dict[str, Any]) -> str:
        targets = carrier.get("selected_target_files")
        if isinstance(targets, list):
            names = [
                Path(str(target)).name for target in targets if str(target).strip()
            ]
            if names:
                return ", ".join(names)
        target = str(
            carrier.get("selected_target_file")
            or carrier.get("bids_expected_target_file")
            or ""
        ).strip()
        return Path(target).name if target else ""
