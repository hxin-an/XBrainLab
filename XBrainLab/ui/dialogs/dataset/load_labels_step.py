"""Load Labels step helpers for the Data Import wizard."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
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
    QWidget,
)

from XBrainLab.backend.load_data.path_identity import (
    normalized_path_identity,
    path_basename,
)
from XBrainLab.ui.components.presentation import ElidingLabel
from XBrainLab.ui.dialogs.dataset.wizard_state import WizardStepHost


class LoadLabelsStepMixin(WizardStepHost):
    """Render and mutation helpers for the Load Labels step."""

    def _add_label_source_rows(self, layout: QVBoxLayout) -> None:
        folder_sources, carriers, unmatched_file_sources = (
            self._label_sources.source_rows()
        )
        dense_rows = len(carriers) + len(unmatched_file_sources) > 6
        for source in folder_sources:
            layout.addWidget(self._source_scope_row(source))
        for carrier in carriers:
            name = str(
                carrier.get("name")
                or Path(str(carrier.get("path", ""))).name
                or "Label source"
            )
            carrier_path = str(carrier.get("path") or "").strip()
            full_detail, compact_detail = self._label_source_details(
                carrier, carrier_path
            )
            layout.addWidget(
                self._source_row(
                    name,
                    full_detail,
                    compact_detail,
                    compact=dense_rows,
                    remove_tooltip="Remove this label file from the import.",
                    remove_callback=partial(self._remove_label_carrier, carrier_path)
                    if carrier_path
                    else None,
                )
            )

        for source in unmatched_file_sources:
            title = path_basename(source) or source
            full_detail = f"File path: {source}"
            folder_name = Path(source.replace("\\", "/")).parent.name
            layout.addWidget(
                self._source_row(
                    title,
                    full_detail,
                    f"Loaded · {folder_name}" if folder_name else "Loaded",
                    compact=dense_rows,
                    remove_tooltip="Remove this loaded label file from the import.",
                    remove_callback=partial(self._remove_label_source, source),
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
    def _clear_layout(layout: QVBoxLayout, *, keep: QWidget | None = None) -> None:
        # The event tree stays mounted between the heading and the editable rows.
        index = 0
        while index < layout.count():
            item = layout.itemAt(index)
            widget = item.widget() if item is not None else None
            if keep is not None and widget is keep:
                index += 1
                continue
            layout.takeAt(index)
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
        remove_btn.clicked.connect(partial(self._remove_label_source, source))
        layout.addWidget(remove_btn)
        return row

    @staticmethod
    def _source_row(
        title: str,
        full_detail: str,
        compact_detail: str,
        *,
        compact: bool,
        remove_tooltip: str,
        remove_callback: Callable[[], None] | None,
    ) -> QFrame:
        detail = compact_detail if compact else full_detail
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
        detail_label.setToolTip(full_detail or detail)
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
            remove_btn = QPushButton("Remove file")
            remove_btn.setObjectName("DataImportTertiaryButton")
            remove_btn.setToolTip(remove_tooltip)
            remove_btn.clicked.connect(remove_callback)
            layout.addWidget(remove_btn)
        return row

    def _remove_label_source(self, source: str) -> None:
        if self._label_sources.remove_source(source):
            self._refresh_label_sources("Removed label source.")

    def _remove_label_carrier(self, carrier_path: str) -> None:
        if self._label_sources.remove_carrier(carrier_path):
            self._refresh_label_sources("Removed label file.")

    def _refresh_label_sources(
        self, message: str, *, select_loaded: bool = False
    ) -> None:
        self._set_skip_labels(False)
        self._refresh_label_source_rows()
        self._refresh_label_detection()
        self._sync_label_placement_after_label_sources_changed()
        if select_loaded and self._carrier_plans:
            self._set_combo_current_data(
                self.label_source_mode_combo, "loaded_label_files"
            )
        self.label_sources_label.setText(message)
        self.label_sources_label.setVisible(bool(message))
        self._sync_scroll_policy()

    def _refresh_label_detection(self) -> None:
        message = self._label_detection_text()
        self.label_detection_label.setText(message)
        self.label_detection_label.setVisible(bool(message))

    @staticmethod
    def _empty_state(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("DataImportEmptyState")
        label.setWordWrap(True)
        return label

    @staticmethod
    def _label_source_details(
        carrier: dict[str, Any], carrier_path: str
    ) -> tuple[str, str]:
        if carrier.get("format") == "BIDS events":
            paired_name = LoadLabelsStepMixin._bids_paired_eeg_name(carrier)
            text = (
                f"Paired with {paired_name}" if paired_name else "Pairing needs review"
            )
            return text, text

        added = carrier.get("source_kind") == "user_added"
        location = str(carrier.get("source_location") or "").strip()
        parent = Path(carrier_path.replace("\\", "/")).parent
        if location:
            # The scanner records the selected source: the carrier itself or its folder.
            selected_file = normalized_path_identity(
                location
            ) == normalized_path_identity(carrier_path)
            kind = "file" if selected_file else "folder"
            action = "Added from" if added else "Found in"
            detail = f"{action} {kind}: {location}"
            folder = parent.name if selected_file else path_basename(location)
        else:
            detail = f"Found in folder: {parent.as_posix()}" if carrier_path else ""
            folder = parent.name
        origin = "Loaded" if added else "Detected nearby"
        return detail, f"{origin} · {folder}" if folder else origin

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
