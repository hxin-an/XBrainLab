"""Recording identities and the read-only source summary shown in step one."""

from __future__ import annotations

from typing import Any

from PyQt6.QtWidgets import QFrame, QGridLayout, QLabel, QSizePolicy, QVBoxLayout

from XBrainLab.backend.load_data.choices import choice_strings
from XBrainLab.backend.load_data.pairing import reviewed_target_paths
from XBrainLab.backend.load_data.path_identity import file_choice_keys
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    card,
    event_rules_table,
    list_preview,
    panel_header,
    wrapped_label,
)


def reviewed_recordings(
    scan: dict[str, Any], preview: dict[str, Any], choices: dict[str, Any]
) -> dict[str, str]:
    """An explicit backend selection, including an empty one, supersedes scan scope."""
    selected = preview.get("selected_eeg_files")
    if isinstance(selected, list):
        return file_choice_keys(choice_strings(selected))
    scanned = choice_strings(scan.get("eeg_files"))
    # A scanner-only preview can have staged files or identified metadata rows.
    names = choice_strings(choices.get("eeg_files", choices.get("selected_eeg_files")))
    if not names:
        names = [
            str(row["file"])
            for row in preview.get("metadata_preview") or []
            if isinstance(row, dict) and row.get("file")
        ]
    if not names:
        return file_choice_keys(scanned)
    matched = reviewed_target_paths(names, scanned)
    return file_choice_keys(matched.get(name, name) for name in names)


class SourceSummary:
    """Project one reviewed selection into counts, BIDS details and file captions."""

    def __init__(
        self, scan: dict[str, Any], preview: dict[str, Any], choices: dict[str, Any]
    ) -> None:
        self.scan_result = scan
        self.preview = preview
        self.recordings = reviewed_recordings(scan, preview, choices)
        bids = scan.get("bids")
        self._bids = bids if isinstance(bids, dict) else {}
        self.is_bids = str(scan.get("source_kind") or "").lower() == "bids" and bool(
            self._bids.get("is_bids")
        )
        count = preview.get("file_count")
        self.file_count = len(self.recordings) if count is None else int(count or 0)

    def build(self, title: str, layout: QVBoxLayout) -> None:
        source_path = str(self.scan_result.get("source_path", ""))
        layout.addWidget(panel_header(title))
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        scope = self._metric_card(
            "Selected scope",
            self._source_selection_text(),
            self._source_file_preview_text(),
        )
        location = self._metric_card("Scan location", source_path or "Unknown source")
        carriers = self.preview.get("label_carrier_count")
        if carriers is None:
            carriers = len(self.scan_result.get("label_carriers") or [])
        grid.addWidget(scope, 0, 0, 1, 2)
        grid.addWidget(location, 0, 2, 1, 2)
        grid.addWidget(self._metric_card("EEG files", str(self.file_count)), 1, 0)
        grid.addWidget(self._metric_card("Label carriers", str(carriers)), 1, 1)
        grid.addWidget(self._metric_card("BIDS", self._bids_status()), 1, 2, 1, 2)
        layout.addLayout(grid)
        if self.is_bids:
            bids_source_card, bids_source_layout = card("BIDS folder import")
            self._build_bids_source_card(bids_source_layout)
            layout.addWidget(bids_source_card)

    def _metric_card(self, title: str, value: str, detail: str = "") -> QFrame:
        card = QFrame()
        card.setObjectName("DataImportMetricCard")
        card.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Maximum,
        )
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(2)
        title_label = QLabel(title)
        title_label.setObjectName("DataImportMetricTitle")
        layout.addWidget(title_label)
        fields = [(value, "DataImportMetricValue")]
        if detail:
            fields.append((detail, "DataImportMetricDetail"))
        for text, name in fields:
            label = wrapped_label(text)
            label.setObjectName(name)
            layout.addWidget(label)
        return card

    def _source_file_preview_text(self) -> str:
        files = list(self.recordings.values())
        if not files:
            return "No EEG files discovered yet."
        return list_preview(files[:3], total=len(files))

    def _source_selection_text(self) -> str:
        selection = str(self.preview.get("source_selection") or "").strip()
        if selection:
            return selection
        source_kind = str(self.scan_result.get("source_kind") or "").lower()
        if source_kind == "file":
            return "Single file"
        if source_kind == "bids":
            return "BIDS folder"
        if source_kind == "folder":
            return "Folder"
        return source_kind or "Unknown source"

    def _bids_status(self) -> str:
        if not self._bids.get("is_bids"):
            return "Not detected"
        return f"{self._bids_entities_summary_text()} · {self._bids_event_count_text()}"

    def _build_bids_source_card(self, layout: QVBoxLayout) -> None:
        layout.addWidget(
            event_rules_table(
                ["Item", "Detected", "Import behavior"],
                self._bids_source_rows(),
            )
        )

    def _bids_source_rows(self) -> list[tuple[str, str, str]]:
        return [
            (
                "BIDS folder",
                self._bids_entities_summary_text(),
                "All detected EEG runs in the selected folder are included.",
            ),
            (
                "events.tsv",
                self._bids_event_count_text(),
                "Used as the default label and timing source.",
            ),
        ]

    def _bids_entities_summary_text(self) -> str:
        parts: list[str] = []
        for key, label in (
            ("subjects", "subject"),
            ("sessions", "session"),
            ("tasks", "task"),
            ("runs", "run"),
        ):
            values = self._bids_values(key)
            if values:
                parts.append(f"{len(values)} {label}")
        return " · ".join(parts) or "Entities pending"

    def _bids_event_count_text(self) -> str:
        events = self._bids_values("events_files")
        if not events:
            return "No events.tsv"
        file_word = "file" if len(events) == 1 else "files"
        return f"{len(events)} events.tsv {file_word}"

    def _bids_values(self, key: str) -> list[str]:
        values = self._bids.get(key) or []
        if not isinstance(values, list):
            return []
        return [str(value).strip() for value in values if str(value).strip()]
