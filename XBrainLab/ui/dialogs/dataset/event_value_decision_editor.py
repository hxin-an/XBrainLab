"""Compact editor for per-value semantics in external label carriers."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.components.presentation import ElidingLabel

_ROLE_CHOICES = (
    ("Choose role", ""),
    ("Stimulus", "stimulus"),
    ("Response", "response"),
    ("Artifact", "artifact"),
    ("Boundary", "boundary"),
    ("System", "system"),
    ("Annotation", "annotation"),
    ("Other", "unknown"),
)

_USE_CHOICES = (
    ("Choose use", ""),
    ("Training class", "class"),
    ("Do not use", "ignore"),
)


@dataclass(frozen=True)
class _Occurrence:
    carrier_key: str
    carrier_name: str
    raw_value: str
    role: str
    use: str
    class_name: str
    suggestion: str
    evidence: str
    count: int
    staged: bool
    discarded: bool

    @property
    def editor_key(self) -> tuple[str, ...]:
        return self.role, self.use, self.class_name, self.suggestion

    def matches(self, role: str, use: str, name: str) -> bool:
        # Legacy discarded events share the Ignore display but editing one
        # explicitly keeps the event. Do not normalize untouched recordings.
        return (
            not self.discarded
            and self.role == role
            and self.use == use
            and (use != "class" or self.class_name == name)
        )


@dataclass
class _DecisionRow:
    occurrences: tuple[_Occurrence, ...]
    role_selector: QComboBox
    use_selector: QComboBox
    class_name_editor: QLineEdit
    coverage_label: QLabel
    evidence_label: QLabel
    edited: bool = False

    @property
    def raw_value(self) -> str:
        return self.occurrences[0].raw_value


class EventValueDecisionEditor(QWidget):
    """Edit event role and supervised-class use without losing file identity."""

    decisions_changed = pyqtSignal()

    def __init__(
        self,
        carrier_plans: list[dict[str, Any]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("EventValueDecisionEditor")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._carrier_count = 0
        self._rows: list[_DecisionRow] = []
        self._advanced_visible = False
        self._advanced_widgets: list[QWidget] = []
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 2, 0, 0)
        self._layout.setSpacing(7)
        self.set_carrier_plans(carrier_plans)

    def set_carrier_plans(self, carrier_plans: list[dict[str, Any]]) -> None:
        """Replace the observed values while preserving only backend-owned truth."""
        self._rows.clear()
        self._advanced_widgets.clear()
        self._clear_layout()
        occurrences = self._occurrences(carrier_plans)
        self._carrier_count = len(
            {occurrence.carrier_key for occurrence in occurrences}
        )
        if not occurrences:
            self.setVisible(False)
            return

        self.setVisible(True)
        title = QLabel("Event value decisions")
        title.setObjectName("DataImportSubsectionTitle")
        self._layout.addWidget(title)

        table = QFrame()
        table.setObjectName("DataImportValueDecisionTable")
        grid = QGridLayout(table)
        grid.setContentsMargins(10, 8, 10, 9)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(7)
        headers = (
            "Label value",
            "Use as",
            "Class name",
            "Occurrences",
            "Event role",
            "Source evidence",
        )
        for column, header in enumerate(headers):
            label = QLabel(header)
            label.setObjectName("DataImportPairingHeaderLabel")
            grid.addWidget(label, 0, column)
            if column >= 4:
                self._advanced_widgets.append(label)

        grouped_occurrences = self._group_occurrences(occurrences)
        grouped_value_counts = Counter(
            grouped[0].raw_value for grouped in grouped_occurrences
        )
        for row_index, grouped in enumerate(grouped_occurrences, start=1):
            row = self._build_row(grouped)
            self._rows.append(row)
            value_cell = self._value_cell(
                grouped,
                show_source=grouped_value_counts[grouped[0].raw_value] > 1,
            )
            grid.addWidget(value_cell, row_index, 0)
            grid.addWidget(row.use_selector, row_index, 1)
            grid.addWidget(row.class_name_editor, row_index, 2)
            grid.addWidget(row.coverage_label, row_index, 3)
            grid.addWidget(row.role_selector, row_index, 4)
            grid.addWidget(row.evidence_label, row_index, 5)
            self._advanced_widgets.extend((row.role_selector, row.evidence_label))

        grid.setColumnStretch(0, 5)
        grid.setColumnMinimumWidth(1, 110)
        grid.setColumnStretch(1, 0)
        grid.setColumnMinimumWidth(2, 115)
        grid.setColumnStretch(2, 3)
        grid.setColumnMinimumWidth(3, 96)
        grid.setColumnStretch(3, 2)
        grid.setColumnStretch(4, 3)
        grid.setColumnStretch(5, 4)
        self._layout.addWidget(table)
        self.set_advanced_visible(self._advanced_visible)
        self.updateGeometry()

    def has_rows(self) -> bool:
        return bool(self._rows)

    def row_count(self) -> int:
        return len(self._rows)

    def is_complete(self) -> bool:
        return bool(self._rows) and all(self._row_complete(row) for row in self._rows)

    def unresolved_values(self) -> list[str]:
        return sorted(
            {row.raw_value for row in self._rows if not self._row_complete(row)},
            key=str.casefold,
        )

    def set_advanced_visible(self, visible: bool) -> None:
        """Show backend role and source evidence only on explicit request."""
        self._advanced_visible = bool(visible)
        for widget in self._advanced_widgets:
            widget.setVisible(self._advanced_visible)
        self.updateGeometry()

    def set_value_decision(
        self,
        raw_value: str,
        *,
        role: str,
        use: str,
        class_name: str = "",
        carrier_key: str | None = None,
    ) -> None:
        """Set one visible value decision, optionally for a single carrier."""
        matched = False
        for row in self._rows:
            if row.raw_value != str(raw_value):
                continue
            if carrier_key is not None and not any(
                occurrence.carrier_key == carrier_key for occurrence in row.occurrences
            ):
                continue
            row.edited = True
            self._set_combo_data(row.role_selector, role)
            self._set_combo_data(
                row.use_selector,
                "ignore" if use == "event" else use,
            )
            if class_name:
                row.class_name_editor.setText(class_name)
                row.class_name_editor.setCursorPosition(0)
            self._sync_class_name_editor(row)
            matched = True
        if not matched:
            raise KeyError(f"Unknown event value decision: {raw_value}")
        self.decisions_changed.emit()

    def has_edits(self) -> bool:
        """Readiness needs only the first change, without building recipe payloads."""
        return next(self._edits(), None) is not None

    def _edits(self) -> Iterator[tuple[_Occurrence, str, str, str]]:
        for row in self._rows:
            role = str(row.role_selector.currentData() or "")
            use = str(row.use_selector.currentData() or "")
            name = row.class_name_editor.text().strip() if use == "class" else ""
            for item in row.occurrences:
                if item.staged or (row.edited and not item.matches(role, use, name)):
                    yield item, role, use, name

    def changed_decisions_by_carrier(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Return edited or reopened staged choices, keyed by carrier and value."""
        changed: dict[str, dict[str, dict[str, Any]]] = {}
        for item, role, use, name in self._edits():
            payload: dict[str, Any] = {
                "role": role,
                "decision_source": "user_choice",
                "provenance": "ui_event_value_editor",
            }
            if use in {"class", "ignore"}:
                payload.update(keep_event=True, use_as_class=use == "class")
            if name:
                payload["class_name"] = name
            if suggestion := item.suggestion.strip():
                payload["suggested_name"] = suggestion
            changed.setdefault(item.carrier_key, {})[item.raw_value] = payload
        return changed

    def _build_row(self, occurrences: tuple[_Occurrence, ...]) -> _DecisionRow:
        initial = occurrences[0]
        role_selector = self._selector(
            "EventValueRoleSelector", _ROLE_CHOICES, 100, initial.role
        )
        use_selector = self._selector(
            "EventValueUseSelector", _USE_CHOICES, 110, initial.use
        )
        use_selector.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        class_name_editor = QLineEdit(self)
        class_name_editor.setObjectName("EventValueClassNameEditor")
        class_name_editor.setPlaceholderText("Required for class labels")
        class_name_editor.setMinimumWidth(115)
        class_name_editor.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        class_name_editor.setText(initial.class_name)
        class_name_editor.setCursorPosition(0)
        class_name_editor.setToolTip(initial.class_name)

        count = sum(item.count for item in occurrences)
        file_count = len({item.carrier_key for item in occurrences})
        total_files = max(self._carrier_count, 1)
        full_coverage_text = f"{count} occurrences · {file_count}/{total_files} files"
        coverage_label = QLabel(f"{count} · {file_count}/{total_files}")
        coverage_label.setObjectName("DataImportValueDecisionCoverage")
        coverage_label.setToolTip(full_coverage_text)
        coverage_label.setWordWrap(True)
        coverage_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )

        evidence = initial.evidence
        evidence_label = QLabel(evidence)
        evidence_label.setObjectName("DataImportValueDecisionEvidence")
        evidence_label.setWordWrap(True)
        evidence_label.setToolTip(evidence)
        evidence_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )

        row = _DecisionRow(
            occurrences=occurrences,
            role_selector=role_selector,
            use_selector=use_selector,
            class_name_editor=class_name_editor,
            coverage_label=coverage_label,
            evidence_label=evidence_label,
        )
        self._sync_class_name_editor(row)
        role_selector.currentIndexChanged.connect(
            lambda _index, current=row: self._row_changed(current)
        )
        use_selector.currentIndexChanged.connect(
            lambda _index, current=row: self._use_changed(current)
        )
        class_name_editor.textChanged.connect(
            lambda _text, current=row: self._row_changed(current)
        )
        class_name_editor.textChanged.connect(class_name_editor.setToolTip)
        class_name_editor.editingFinished.connect(
            lambda current=class_name_editor: current.setCursorPosition(0)
        )
        return row

    def _use_changed(self, row: _DecisionRow) -> None:
        if not row.role_selector.currentData():
            default_role = {
                "class": "stimulus",
                "ignore": "unknown",
            }.get(str(row.use_selector.currentData() or ""))
            if default_role:
                self._set_combo_data(row.role_selector, default_role)
        self._sync_class_name_editor(row)
        self._row_changed(row)

    def _row_changed(self, row: _DecisionRow) -> None:
        row.edited = True
        self.decisions_changed.emit()

    @staticmethod
    def _sync_class_name_editor(row: _DecisionRow) -> None:
        is_class = row.use_selector.currentData() == "class"
        row.class_name_editor.setReadOnly(not is_class)
        row.class_name_editor.setVisible(is_class)

    @staticmethod
    def _row_complete(row: _DecisionRow) -> bool:
        role = str(row.role_selector.currentData() or "")
        use = str(row.use_selector.currentData() or "")
        if not role or not use:
            return False
        return use != "class" or bool(row.class_name_editor.text().strip())

    def _selector(
        self, name: str, choices: tuple[tuple[str, str], ...], width: int, initial: str
    ) -> QComboBox:
        selector = QComboBox(self)
        selector.setObjectName(name)
        selector.setMinimumWidth(width)
        selector.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        for display, value in choices:
            selector.addItem(display, value)
        self._set_combo_data(selector, initial)
        return selector

    @staticmethod
    def _occurrence(
        key: str, name: str, value: str, decision: dict[str, Any]
    ) -> _Occurrence:
        source = str(decision.get("decision_source") or "")
        show_role = str(
            decision.get("decision") or ""
        ) == "resolved" or source.startswith("user_choice")
        keep = decision.get("keep_event")
        training = decision.get("use_as_class")
        use = ""
        if isinstance(keep, bool) and isinstance(training, bool):
            use = "class" if keep and training else "ignore"
        suggestion = str(decision.get("suggested_name") or "")
        return _Occurrence(
            carrier_key=key,
            carrier_name=name,
            raw_value=value,
            role=str(decision.get("role") or "") if show_role else "",
            use=use,
            class_name=str(decision.get("class_name") or suggestion).strip(),
            suggestion=suggestion,
            evidence=str(
                decision.get("provenance") or source or "No source evidence"
            ).strip(),
            count=EventValueDecisionEditor._safe_count(decision.get("count")),
            staged=decision.get("_staged_user_choice") is True,
            discarded=bool(use) and keep is False,
        )

    @staticmethod
    def _occurrences(carrier_plans: list[dict[str, Any]]) -> list[_Occurrence]:
        occurrences: list[_Occurrence] = []
        for carrier in carrier_plans:
            if not isinstance(carrier, dict):
                continue
            carrier_key = str(carrier.get("path") or carrier.get("name") or "").strip()
            decisions = carrier.get("value_decisions")
            if not carrier_key or not isinstance(decisions, dict):
                continue
            carrier_name = str(carrier.get("name") or Path(carrier_key).name)
            for raw_value, raw_decision in decisions.items():
                value = str(raw_value).strip()
                if not value or not isinstance(raw_decision, dict):
                    continue
                occurrences.append(
                    EventValueDecisionEditor._occurrence(
                        carrier_key, carrier_name, value, raw_decision
                    )
                )
        return sorted(
            occurrences,
            key=lambda item: (item.raw_value.casefold(), item.carrier_name.casefold()),
        )

    @staticmethod
    def _group_occurrences(
        occurrences: list[_Occurrence],
    ) -> list[tuple[_Occurrence, ...]]:
        # Occurrences arrive in display order. Keep exact values separate
        # even when their case-insensitive sorting keys coincide.
        groups: dict[str, dict[tuple[Any, ...], list[_Occurrence]]] = {}
        for occurrence in occurrences:
            by_signature = groups.setdefault(occurrence.raw_value, {})
            by_signature.setdefault(occurrence.editor_key, []).append(occurrence)
        return [tuple(group) for values in groups.values() for group in values.values()]

    def _value_cell(
        self,
        occurrences: tuple[_Occurrence, ...],
        *,
        show_source: bool,
    ) -> QWidget:
        cell = QWidget(self)
        cell.setObjectName("DataImportValueDecisionCell")
        layout = QVBoxLayout(cell)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        raw_value = occurrences[0].raw_value
        tooltip = self._value_tooltip(occurrences)
        value_label = ElidingLabel(raw_value, cell)
        value_label.setObjectName("DataImportValueDecisionValue")
        value_label.setToolTip(f"{tooltip}\nValue: {raw_value}".strip())
        value_label.setWordWrap(False)
        value_label.setMinimumWidth(
            min(value_label.fontMetrics().horizontalAdvance(raw_value) + 4, 180)
        )
        value_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        layout.addWidget(value_label)
        if show_source:
            source_label = QLabel(self._source_display(occurrences), cell)
            source_label.setObjectName("DataImportSourceDetail")
            source_label.setProperty("eventValueSource", True)
            source_label.setToolTip(tooltip)
            layout.addWidget(source_label)
        cell.setToolTip(tooltip)
        cell.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        return cell

    @staticmethod
    def _source_display(occurrences: tuple[_Occurrence, ...]) -> str:
        source_names = list(
            dict.fromkeys(occurrence.carrier_name for occurrence in occurrences)
        )
        source_label = "Source" if len(source_names) == 1 else "Sources"
        extra_count = len(source_names) - 1
        extra_text = f" +{extra_count}" if extra_count else ""
        return f"{source_label}: {source_names[0]}{extra_text}"

    @staticmethod
    def _value_tooltip(occurrences: tuple[_Occurrence, ...]) -> str:
        sources = ", ".join(item.carrier_name for item in occurrences)
        return f"Observed in: {sources}" if sources else ""

    @staticmethod
    def _safe_count(value: Any) -> int:
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _set_combo_data(selector: QComboBox, value: str) -> None:
        index = selector.findData(value)
        selector.setCurrentIndex(index if index >= 0 else 0)

    def _clear_layout(self) -> None:
        while self._layout.count():
            item = self._layout.takeAt(0)
            if item is None:
                continue
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
