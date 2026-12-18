"""Internal EEG event step helpers for the Data Import wizard."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QGroupBox,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.event_semantics import (
    EVENT_COUNT_KEYS,
    event_code_sort_key,
    internal_event_code_from_row,
)
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    grid_text,
    list_preview,
    wrapped_label,
)

from .event_editors import EventEditors, staged_roles
from .source_summary import SourceSummary
from .wizard_tables import configure_tree, fit_compact_height
from .wizard_widgets import clear_layout


def event_code_list_text(codes: Iterable[str], *, limit: int = 6) -> str:
    values = [str(code).strip() for code in codes if str(code).strip()]
    return list_preview(values[:limit], total=len(values))


def event_count(row: dict[str, Any], keys: tuple[str, ...]) -> int | str | None:
    """Keep a digit string's spelling for the preview, including leading zeroes."""
    for key in keys:
        value = row.get(key)
        if isinstance(value, int) and value >= 0:
            return value
        text = str(value or "").strip()
        if text.isdigit():
            return text
    return None


def event_count_text(row: dict[str, Any]) -> str:
    count = event_count(row, EVENT_COUNT_KEYS)
    if count is not None:
        return f"{count} events"
    file_counts = row.get("file_counts") or row.get("per_file_counts")
    if isinstance(file_counts, (dict, list)):
        counts = file_counts.values() if isinstance(file_counts, dict) else file_counts
        total = sum(value for value in counts if isinstance(value, int))
        return f"{total} events" if total >= 0 else ""
    return ""


@dataclass(frozen=True, slots=True)
class _EventRow:
    code: str
    coverage: str
    evidence: str
    class_name: str = ""


class InternalEventStep:
    """Display the event and class editors for the active label mode."""

    def __init__(
        self,
        source: SourceSummary,
        choices: dict[str, Any],
        changed: Callable[[], None],
        resized: Callable[[], None],
        advanced: Callable[[QLabel], None],
    ) -> None:
        self.source = source
        self._changed = changed
        self._resized = resized
        self._advanced = advanced
        self.events = EventEditors(source.preview, choices, changed)
        self._internal_event_user_roles = staged_roles(choices)
        self.codes: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())

    @property
    def payload(self) -> dict[str, Any]:
        preview = self.source.preview
        payload = preview.get("internal_event_preview") or preview.get(
            "inside_eeg_events"
        )
        return payload if isinstance(payload, dict) else {}

    def build(self, layout: QVBoxLayout) -> None:
        self.event_group = QGroupBox("Class names and event use")
        # Cancel the pending layout pass when the dialog destroys this group.
        self._layout_timer = QTimer(self.event_group)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.timeout.connect(self._resized)
        self.event_group.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )
        self.event_layout = QVBoxLayout(self.event_group)
        self.event_layout.setContentsMargins(12, 10, 12, 12)
        self.event_layout.setSpacing(6)
        self.event_tree = QTreeWidget()
        self.event_tree.setHeaderLabels(["Label or EEG event", "Use as", "Class name"])
        self.event_tree.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed,
        )
        self.event_layout.addWidget(self.event_tree)
        layout.addWidget(self.event_group)

    def refresh(self, *, internal: bool, value_editor: bool) -> None:
        self._internal = internal
        self._value_editor = value_editor
        self._refresh_event_detail_view()

    def _refresh_event_detail_view(self) -> None:
        clear_layout(self.event_layout, keep=self.event_tree)
        internal = self._internal
        self.events.reset(self.event_tree, internal=internal)
        unread_bids = internal and self.source.is_bids and not self.payload
        value_editor = self._value_editor
        # An unread BIDS preview may still carry staged roles. Keep the reviewed
        # codes even when no class editors are mounted until the next refresh.
        names = {} if value_editor else self.events.class_map()
        training, other = self._internal_event_rows(names) if internal else ([], [])
        self.codes = (
            tuple(row.code.strip() for row in training),
            tuple(row.code.strip() for row in other),
        )
        if not value_editor and not unread_bids:
            if names:
                if not internal:
                    names = dict(
                        sorted(names.items(), key=lambda item: item[0].casefold())
                    )
                self.events.names = names
            elif not training:
                self.event_group.setTitle("Event use")
                self.events.populate_roles(
                    self.event_tree,
                    has_carriers=bool(self.source.scan_result.get("label_carriers")),
                )
        configure_tree(self.event_tree, self.events.roles)
        self.fit_tree()
        self.event_tree.setVisible(bool(self.events.roles))
        if internal and not unread_bids:
            self._build_internal_event_rules_view(training, other)
            # Newly inserted rows enter the layout on the next Qt event turn.
            if (window := self.event_group.window()) and window.isVisible():
                self._layout_timer.start(0)
        elif self.events.names:
            self.event_group.setTitle("")
            self._add_event_section_title("Class names")
            class_map_rows_widget = self.events.class_table()
            self.event_layout.addWidget(class_map_rows_widget)
            class_map_rows_widget.setVisible(True)
            self.event_group.setMaximumHeight(
                class_map_rows_widget.sizeHint().height() + 68,
            )
        else:
            self.event_group.setMaximumHeight(16777215)
        self.internal_event_status_label.setText(self._internal_event_status_text())

    def fit_tree(self) -> None:
        fit_compact_height(
            self.event_tree,
            min_height=72,
            row_height_extra=1,
        )
        if self.event_tree.isVisible() and self.event_layout.count() == 1:
            self.event_group.setMaximumHeight(self.event_tree.maximumHeight() + 36)
        else:
            self.event_group.setMaximumHeight(16777215)
            self.event_group.updateGeometry()

    _NO_SOURCE_EVIDENCE = "No source evidence was provided by the import preview."

    def _build_internal_event_rules_view(
        self, candidate_rows: list[_EventRow], not_used_rows: list[_EventRow]
    ) -> None:
        self.event_group.setTitle("")
        group_title = QLabel("Labels inside EEG files")
        group_title.setObjectName("DataImportInternalGroupTitle")
        self.event_layout.insertWidget(0, group_title)
        summary = QLabel(self._internal_event_summary_text(bool(candidate_rows)))
        summary.setObjectName("DataImportInternalSummaryLine")
        summary.setWordWrap(True)
        self.event_layout.insertWidget(1, summary)

        # The summary describes the source. Only selected rows supply class editors.
        self.events.names = {
            row.code: self.events.names.get(row.code, row.class_name)
            for row in candidate_rows
        }

        for rows, training, title, detail in (
            (
                candidate_rows,
                True,
                "Suggested training labels",
                "Confirm which EEG events become training labels.",
            ),
            (
                not_used_rows,
                False,
                "Other EEG events",
                "These EEG events remain available and can be added as training "
                "labels.",
            ),
        ):
            if not rows:
                continue
            self._add_event_section_spacing(7 if training else 9)
            self._add_event_section_title(title)
            help_label = QLabel(detail)
            help_label.setObjectName("DataImportSourceDetail")
            help_label.setWordWrap(True)
            self.event_layout.addWidget(help_label)
            self.event_layout.addWidget(
                self._internal_event_table(rows, training=training)
            )
        if candidate_rows or not_used_rows:
            self._add_event_section_spacing(7)
            selection_preview = QLabel(
                self._internal_event_selection_preview_text(
                    candidate_rows, not_used_rows
                )
            )
            selection_preview.setObjectName("DataImportInternalCheckLine")
            selection_preview.setWordWrap(True)
            self.event_layout.addWidget(selection_preview)
        self.event_group.setMaximumHeight(16777215)

    def _add_event_section_spacing(self, height: int) -> None:
        spacer = QWidget()
        spacer.setObjectName("DataImportEventSectionSpacer")
        spacer.setFixedHeight(height)
        self.event_layout.addWidget(spacer)

    def _add_event_section_title(self, text: str) -> None:
        label = QLabel(text)
        label.setObjectName("DataImportSourceTitle")
        self.event_layout.addWidget(label)

    def _internal_event_table(
        self, rows: list[_EventRow], *, training: bool
    ) -> QWidget:
        table = QFrame()
        table.setObjectName(
            "DataImportInternalLabelsTable"
            if training
            else "DataImportInternalOtherEventsTable"
        )
        table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        table.setMinimumHeight(42 + len(rows) * (38 if training else 36))
        grid = QGridLayout(table)
        grid.setContentsMargins(10, 12, 10, 13)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(11 if training else 10)
        headers = ["Event", "Use as", "Occurrences"]
        if training:
            headers.append("Class name")
        action_column = len(headers)
        evidence_column = action_column + 1
        headers.extend(["Action", "Source evidence"])
        for column, header in enumerate(headers):
            label = grid_text(
                grid, 0, column, header, word_wrap=column in {1, evidence_column}
            )
            if column == evidence_column:
                self._advanced(label)

        for row_index, row in enumerate(rows, start=1):
            code = row.code.strip()
            grid_text(grid, row_index, 0, code)
            grid_text(
                grid, row_index, 1, "Training class" if training else "EEG event only"
            )
            grid_text(grid, row_index, 2, row.coverage)
            if training:
                selector = self.events.editor(code, table)
                selector.setMinimumHeight(28)
                grid.addWidget(selector, row_index, 3)
            button = self._internal_event_action_button(
                "Exclude from training" if training else "Use for training",
                code,
                "not a label" if training else "class label",
                table,
            )
            grid.addWidget(button, row_index, action_column)
            evidence = grid_text(
                grid,
                row_index,
                evidence_column,
                row.evidence or self._NO_SOURCE_EVIDENCE,
                word_wrap=True,
            )
            self._advanced(evidence)
        stretches = [1, 2, 2, 3] if training else [1, 2, 2]
        for column, stretch in enumerate([*stretches, 0, 4]):
            grid.setColumnStretch(column, stretch)
        return table

    def _internal_event_action_button(
        self,
        text: str,
        code: str,
        role: str,
        parent: QWidget,
    ) -> QPushButton:
        button = QPushButton(text, parent)
        button.setObjectName("DataImportInlineAction")
        button.setProperty("event_code", code)
        button.setFlat(True)
        button.setMinimumHeight(24)
        button.setMinimumWidth(max(104, button.sizeHint().width()))
        button.setToolTip(
            "Move this EEG event into training labels."
            if role == "class label"
            else "Keep this EEG event, but do not use it as a training label."
        )
        button.clicked.connect(
            lambda _checked=False, event_code=code, event_role=role: (
                self._set_internal_event_role(event_code, event_role)
            )
        )
        return button

    def _set_internal_event_role(self, code: str, role: str) -> None:
        code = str(code).strip()
        if not code:
            return
        self._internal_event_user_roles[code] = role
        self._refresh_event_detail_view()
        self.event_group.setVisible(True)
        self._changed()
        self._resized()

    def _internal_event_selection_preview_text(
        self,
        candidate_rows: list[_EventRow],
        not_used_rows: list[_EventRow],
    ) -> str:
        training = event_code_list_text(row.code for row in candidate_rows)
        excluded = event_code_list_text(row.code for row in not_used_rows)
        if training and excluded:
            return f"Selection preview: train on {training}; other events: {excluded}."
        if training:
            return f"Selection preview: train on {training}."
        if excluded:
            return (
                "Selection preview: no training labels selected; "
                f"other events: {excluded}."
            )
        return "Selection preview: no EEG events are selected yet."

    def build_status(self, layout: QVBoxLayout) -> None:
        self.internal_event_status_label = wrapped_label(
            self._internal_event_status_text()
        )
        layout.addWidget(self.internal_event_status_label)

    def _internal_event_status_text(self) -> str:
        if self.source.is_bids and not self.payload:
            return (
                "Use Refresh label preview to read events from the selected EEG "
                "files, then confirm which events become training labels."
            )
        if self.events.roles or self.events.names:
            return (
                "Detected event or class information inside the EEG import preview. "
                "Use the confirmation rows below to keep the choices and names clear."
            )
        return (
            "No internal event candidates are available in this preview yet. If the "
            "recording contains usable events, they can still be reviewed after load "
            "before creating EEG epochs."
        )

    def _internal_event_summary_text(self, has_candidates: bool) -> str:
        payload = self.payload
        file_count = len(self.source.recordings)
        parts = [
            f"{file_count} EEG file(s) selected"
            if file_count
            else "No selected EEG files",
        ]
        pattern_status = str(payload.get("pattern_status") or "").strip()
        if pattern_status:
            parts.append(pattern_status)
        elif has_candidates:
            parts.append("Event pattern ready for review")
        elif self.events.roles or self.events.names:
            parts.append("Internal event information available")
        else:
            parts.append("No internal label events detected yet")
        if payload.get("names_reliable") is False:
            parts.append("Event names need review")
        return " · ".join(parts)

    def _internal_event_rows(
        self, names: dict[str, str]
    ) -> tuple[list[_EventRow], list[_EventRow]]:
        payload = self.payload
        training: list[_EventRow] = []
        other: list[_EventRow] = []
        for code, raw, candidate in self._preview_event_rows(payload, names):
            role = self._internal_event_user_roles.get(code)
            selected = role == "class label" if role else candidate
            if selected != candidate:
                evidence = "Changed by user"
            elif candidate:
                evidence = self._event_evidence_text(raw)
            else:
                evidence = str(raw.get("reason") or raw.get("meaning") or "")
            row = _EventRow(
                code,
                self._event_coverage_text(raw),
                evidence,
                self._internal_event_class_name(raw, payload)
                if selected and candidate
                else "",
            )
            (training if selected else other).append(row)
        for rows in (training, other):
            rows.sort(key=lambda row: event_code_sort_key(row.code))
        return training, other

    def selection(self) -> dict[str, Any]:
        """Use the displayed row order, giving training labels priority on overlap."""
        training, other = self.codes
        selected_codes = dict.fromkeys(training)
        excluded = dict.fromkeys(code for code in other if code not in selected_codes)
        return {
            "label_event_codes": list(selected_codes),
            "not_label_event_codes": list(excluded),
            "class_map": {
                code: name
                for code, name in self.events.current_names().items()
                if code in selected_codes and name
            },
        }

    def _preview_event_rows(
        self, payload: dict[str, Any], names: dict[str, str]
    ) -> Iterable[tuple[str, dict[str, Any], bool]]:
        """Read both source buckets before applying the user's role changes."""
        training = payload.get("candidate_label_events") or payload.get(
            "candidate_events"
        )
        other = (
            payload.get("not_used_events")
            or payload.get("non_label_events")
            or payload.get("excluded_events")
        )
        if not other and not (isinstance(training, list) and training):
            for code, name in names.items():
                yield code, {"class_name": name, "evidence": "Existing class map"}, True
            return
        for rows, candidate in ((training, True), (other, False)):
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and (
                        code := internal_event_code_from_row(row)
                    ):
                        yield code, row, candidate

    def _event_coverage_text(self, row: dict[str, Any]) -> str:
        coverage = str(row.get("coverage") or "").strip()
        if not coverage:
            present = row.get("present_files")
            total = row.get("total_files")
            if isinstance(present, int) and isinstance(total, int) and total > 0:
                coverage = f"{present}/{total} files"
            elif count := len(self.source.recordings):
                missing = row.get("missing_files")
                seen = (
                    max(count - len(missing), 0) if isinstance(missing, list) else count
                )
                coverage = f"{seen}/{count} files"
        return " · ".join(filter(None, (event_count_text(row), coverage)))

    @staticmethod
    def _internal_event_class_name(
        row: dict[str, Any],
        payload: dict[str, Any],
    ) -> str:
        if payload.get("names_reliable") is False:
            return ""
        return str(row.get("class_name") or row.get("name") or "").strip()

    def _event_evidence_text(self, row: dict[str, Any]) -> str:
        return str(
            row.get("evidence") or row.get("reason") or self._NO_SOURCE_EVIDENCE
        ).strip()

    def edits(self) -> dict[str, Any]:
        selection = None
        if self._internal and (
            self.payload
            or (self._internal_event_user_roles and self.events.class_map())
        ):
            selection = self.selection()
        return self.events.edits(selection)

    def needs_review(self, selection: dict[str, Any] | None) -> bool:
        if not self.payload:
            return not bool(self.events.names or self.events.roles)
        current = selection if selection is not None else self.selection()
        selected = current["label_event_codes"]
        return not (selected or current["not_label_event_codes"]) or not all(
            str(current["class_map"].get(code) or "").strip() for code in selected
        )
