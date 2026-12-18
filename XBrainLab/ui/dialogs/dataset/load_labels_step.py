"""Load Labels step helpers for the Data Import wizard."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QFileDialog,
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
from XBrainLab.ui.dialogs.dataset.wizard_state import LabelSourceState
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    card,
    clear_layout,
    panel_header,
    wrapped_label,
)


class LoadLabelsStep(QObject):
    """Present source edits and request navigation from the wizard."""

    changed = pyqtSignal(bool)
    skipped = pyqtSignal()
    restore_requested = pyqtSignal()
    resized = pyqtSignal()

    def __init__(
        self,
        parent: QWidget,
        sources: LabelSourceState,
        preview: dict[str, Any],
        *,
        bids: bool,
        reviewed_skip: bool,
    ) -> None:
        super().__init__(parent)
        self._dialog = parent
        self._label_sources = sources
        self._bids = bids
        self._reviewed_skip = reviewed_skip
        self._internal = preview.get("internal_event_preview")

    def set_skip(self, skip: bool) -> None:
        self._label_sources.skip_labels = skip
        self._sync_skip_labels_action()

    def restore_labels(self) -> None:
        self.set_skip(False)
        self.label_sources_label.clear()
        self.label_sources_label.hide()

    def _sync_skip_labels_action(self) -> None:
        self.skip_labels_btn.setText(
            "Use labels"
            if self._label_sources.skip_labels
            else "Continue without labels"
        )
        self.skip_labels_btn.setToolTip(
            "Use the selected label sources."
            if self._label_sources.skip_labels
            else "Continue without labels; supervised workflows may be limited."
        )

    def build(self, title: str, layout: QVBoxLayout) -> None:
        self.skip_labels_btn = QPushButton()
        self.skip_labels_btn.setObjectName("DataImportTertiaryButton")
        self._sync_skip_labels_action()
        self.skip_labels_btn.clicked.connect(self._toggle_skip_labels)
        layout.addWidget(panel_header(title, action=self.skip_labels_btn))
        label_sources_card, label_sources_layout = card(
            "BIDS events.tsv" if self._bids else "Label files"
        )
        label_button_layout = QHBoxLayout()
        label_button_layout.setContentsMargins(0, 0, 0, 0)
        label_button_layout.setSpacing(8)
        self.add_label_file_btn = QPushButton("Load label file")
        self.add_label_file_btn.setObjectName("DataImportToolButton")
        self.add_label_file_btn.setToolTip("Load a label file from another location.")
        self.add_label_file_btn.clicked.connect(self._add_label_file)
        self.add_label_folder_btn = QPushButton("Load label folder")
        self.add_label_folder_btn.setObjectName("DataImportToolButton")
        self.add_label_folder_btn.setToolTip(
            "Load a folder of label files from another location.",
        )
        self.add_label_folder_btn.clicked.connect(self._add_label_folder)
        label_button_layout.addWidget(self.add_label_file_btn)
        label_button_layout.addWidget(self.add_label_folder_btn)
        label_button_layout.addStretch()
        label_sources_layout.addLayout(label_button_layout)
        self.add_label_file_btn.setVisible(not self._bids)
        self.add_label_folder_btn.setVisible(not self._bids)
        self.label_detection_label = wrapped_label("")
        label_sources_layout.addWidget(self.label_detection_label)
        self._refresh_label_detection()
        self.label_sources_label = QLabel(self._label_sources_status_text())
        self.label_sources_label.setObjectName("DataImportStatusLabel")
        self.label_sources_label.setWordWrap(True)
        label_sources_layout.addWidget(self.label_sources_label)
        self.label_sources_label.setVisible(bool(self.label_sources_label.text()))
        self.label_source_rows_widget = QWidget()
        self.label_source_rows_widget.setObjectName("DataImportSourceRows")
        self.label_source_rows_layout = QVBoxLayout(self.label_source_rows_widget)
        self.label_source_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.label_source_rows_layout.setSpacing(8)
        label_sources_layout.addWidget(self.label_source_rows_widget)
        self._refresh_label_source_rows()
        layout.addWidget(label_sources_card)

    def _label_detection_text(self) -> str:
        if (
            self._label_sources.skip_labels
            or self._label_sources.extra_sources
            or self._label_sources.visible_carriers()
        ):
            return ""
        if self._has_internal_event_evidence():
            return "Events are available inside the EEG files."
        if self._bids:
            return (
                "No events.tsv is selected. Continue without labels for "
                "inspection and preprocessing, or choose a source with labels."
            )
        return "No label file selected."

    def _label_sources_status_text(self) -> str:
        if self._label_sources.skip_labels:
            return (
                "Skipped labels for now. Supervised dataset generation and "
                "training remain limited until labels or events are added."
            )
        return ""

    def _add_label_file(self) -> None:
        paths, _selected_filter = QFileDialog.getOpenFileNames(
            self._dialog,
            "Load label file",
            "",
            "Label/Event Files (*.mat *.csv *.tsv *.txt);;All Files (*)",
        )
        self._add_label_sources(paths)

    def _add_label_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self._dialog,
            "Load label folder",
            "",
        )
        self._add_label_sources([path] if path else [], folder=True)

    def _add_label_sources(self, paths: list[str], *, folder: bool = False) -> None:
        outcomes = self._label_sources.add_sources(paths, folder=folder)
        skipped_duplicate = "duplicate" in outcomes
        restored_source = "restored" in outcomes
        changed = (
            restored_source
            or "added" in outcomes
            or (skipped_duplicate and self._label_sources.skip_labels)
        )
        if changed:
            if (
                self._label_sources.skip_labels
                and self._reviewed_skip
                and not self._label_sources.changed
            ):
                self._toggle_skip_labels()
                return
            self._refresh_label_sources(
                "Label source restored."
                if restored_source
                else "Already included sources were skipped."
                if skipped_duplicate
                else "",
                select_loaded=True,
            )
            return
        if skipped_duplicate:
            self.label_sources_label.setText(
                "Already included. No new label source added."
            )
            self.label_sources_label.setVisible(True)
        self.resized.emit()

    def _toggle_skip_labels(self) -> None:
        self.set_skip(not self._label_sources.skip_labels)
        self._refresh_label_detection()
        self.label_sources_label.setText(self._label_sources_status_text())
        self.label_sources_label.setVisible(bool(self.label_sources_label.text()))
        if self._label_sources.skip_labels:
            self.skipped.emit()
        elif self._reviewed_skip:
            # A validated skip preview has no carrier plans to restore locally.
            self.restore_requested.emit()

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
        preview = self._internal
        if not isinstance(preview, dict):
            return False
        return any(
            isinstance(preview.get(key), list) and bool(preview[key])
            for key in ("candidate_label_events", "not_used_events")
        )

    def _refresh_label_source_rows(self) -> None:
        clear_layout(self.label_source_rows_layout)
        self._add_label_source_rows(self.label_source_rows_layout)
        self.label_source_rows_widget.setVisible(
            self.label_source_rows_layout.count() > 0
        )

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
        self.set_skip(False)
        self._refresh_label_source_rows()
        self._refresh_label_detection()
        self.changed.emit(select_loaded)
        self.label_sources_label.setText(message)
        self.label_sources_label.setVisible(bool(message))
        self.resized.emit()

    def _refresh_label_detection(self) -> None:
        message = self._label_detection_text()
        self.label_detection_label.setText(message)
        self.label_detection_label.setVisible(bool(message))

    @staticmethod
    def _label_source_details(
        carrier: dict[str, Any], carrier_path: str
    ) -> tuple[str, str]:
        if carrier.get("format") == "BIDS events":
            paired_name = LoadLabelsStep._bids_paired_eeg_name(carrier)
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
