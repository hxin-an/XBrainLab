"""Transient action cards shown inside the assistant message area."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

from PyQt6.QtCore import QRect, Qt, pyqtSignal
from PyQt6.QtGui import QContextMenuEvent, QKeyEvent, QKeySequence
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFrame,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.llm.agent.confirmation import AgentConfirmationRequest
from XBrainLab.product_language import tool_action_label

from .styles import (
    ACTION_CARD_CONTEXT_WARNING_STYLE,
    ACTION_CARD_DESTRUCTIVE_BUTTON_STYLE,
    ACTION_CARD_FRAME_STYLE,
    ACTION_CARD_PRIMARY_BUTTON_STYLE,
    ACTION_CARD_PROPOSAL_ROW_STYLE,
    ACTION_CARD_SECONDARY_BUTTON_STYLE,
    ACTION_CARD_TEXT_STYLE,
    ACTION_CARD_TITLE_STYLE,
)

_SOFT_WRAP_MARK = "\u200b"
_MAX_UNBROKEN_DISPLAY_CHARS = 12
_PARAMETER_LABELS = {
    "batch size": "Batch size",
    "checkpoint policy": "Checkpoint saving",
    "device": "Compute device",
    "epoch": "Training epochs",
    "evaluation option": "Model selection",
    "learning rate": "Learning rate",
    "low freq": "Low cutoff",
    "high freq": "High cutoff",
    "freq": "Frequency",
    "rate": "Sampling rate",
    "panel name": "Panel",
    "view mode": "View",
    "model": "Model",
    "model name": "Model",
    "optimizer": "Optimizer",
    "output dir": "Output folder",
    "output directory": "Output folder",
    "repeat": "Training runs",
    "save checkpoints every": "Checkpoint interval",
}
_ACTION_BUTTONS = {
    "apply_bandpass_filter": "Apply filter",
    "apply_notch_filter": "Apply filter",
    "clear_training_history": "Clear history",
}
_DISPLAY_ACRONYMS = {
    "amsgrad": "AMSGrad",
    "auc": "AUC",
    "cpu": "CPU",
    "eeg": "EEG",
    "gpu": "GPU",
    "id": "ID",
    "url": "URL",
}
_DISPLAY_VALUES = {
    "adam": "Adam",
    "adamw": "AdamW",
    "cpu": "CPU",
    "cuda": "CUDA",
    "average": "Average",
    "min-max": "Min-max",
    "z-score": "Z-score",
    "false": "No",
    "last_epoch": "Last training epoch",
    "none": "Not set",
    "null": "Not set",
    "sgd": "SGD",
    "true": "Yes",
    "val_acc": "Validation accuracy",
    "val_auc": "Validation AUC",
    "val_loss": "Validation loss",
}


def _add_soft_wrap_opportunities(text: str) -> str:
    """Let Qt wrap long paths, hashes, and identifiers without changing meaning."""

    def wrap_token(match: re.Match[str]) -> str:
        token = match.group(0)
        return _SOFT_WRAP_MARK.join(
            token[index : index + _MAX_UNBROKEN_DISPLAY_CHARS]
            for index in range(0, len(token), _MAX_UNBROKEN_DISPLAY_CHARS)
        )

    return re.sub(
        rf"[^\s{_SOFT_WRAP_MARK}]{{{_MAX_UNBROKEN_DISPLAY_CHARS + 1},}}",
        wrap_token,
        text,
    )


def _normalized_words(text: str) -> list[str]:
    normalized = re.sub(r"[_\-.]+", " ", str(text or "").strip())
    return normalized.split()


def _humanize_parameter_label(label: str) -> str:
    """Return deterministic first-layer copy for one parameter identifier."""
    words = _normalized_words(label)
    key = " ".join(words).casefold()
    if key in _PARAMETER_LABELS:
        return _PARAMETER_LABELS[key]
    if not words:
        return "Setting"
    rendered = [
        _DISPLAY_ACRONYMS.get(word.casefold(), word.casefold()) for word in words
    ]
    if rendered[0] not in _DISPLAY_ACRONYMS.values():
        rendered[0] = rendered[0].capitalize()
    return " ".join(rendered)


def _humanize_scalar(value: object) -> str:
    if value is None:
        return "Not set"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if not isinstance(value, str):
        return str(value)
    stripped = value.strip()
    known = _DISPLAY_VALUES.get(stripped.casefold())
    if known is not None:
        return known
    if re.fullmatch(r"[a-z][a-z0-9_]*", stripped) and "_" in stripped:
        return _humanize_parameter_label(stripped)
    return value


def _format_structured_value(value: object) -> str:
    if isinstance(value, Mapping):
        if not value:
            return "No values"
        lines: list[str] = []
        for key in sorted(value, key=lambda item: str(item)):
            label = _humanize_parameter_label(str(key))
            rendered = _format_structured_value(value[key])
            if "\n" in rendered:
                indented = "\n".join(f"  {line}" for line in rendered.splitlines())
                lines.append(f"{label}:\n{indented}")
            else:
                lines.append(f"{label}: {rendered}")
        return "\n".join(lines)
    if isinstance(value, list):
        if not value:
            return "No values"
        rendered_items = [_format_structured_value(item) for item in value]
        if all("\n" not in item for item in rendered_items):
            return ", ".join(rendered_items)
        return "\n".join("- " + item.replace("\n", "\n  ") for item in rendered_items)
    return _humanize_scalar(value)


def _format_display_value(raw_value: str) -> str:
    """Present structured values without exposing raw JSON punctuation."""
    stripped = raw_value.strip()
    if stripped.startswith(("{", "[")):
        try:
            decoded = json.loads(stripped)
        except ValueError:
            pass
        else:
            return _format_structured_value(decoded)
    return _humanize_scalar(raw_value)


class _SoftWrappingValueLabel(QLabel):
    """Wrap long tokens visually while copying the exact original value."""

    def set_wrapped_text(self, text: str) -> None:
        self.setText(_add_soft_wrap_opportunities(text))
        self.setAccessibleDescription(text)

    def fit_height_to_current_width(self) -> None:
        """Recompute wrapped text height after the parameter row is sized."""
        if not self.isVisible() or not self.text():
            self.setMinimumHeight(0)
            return
        available_width = max(self.contentsRect().width(), 1)
        needed = self.fontMetrics().boundingRect(
            QRect(0, 0, available_width, 10_000),
            int(
                Qt.AlignmentFlag.AlignLeft
                | Qt.AlignmentFlag.AlignTop
                | Qt.TextFlag.TextWordWrap
            ),
            self.text(),
        )
        self.setMinimumHeight(max(needed.height(), self.fontMetrics().height()))

    def keyPressEvent(self, event: QKeyEvent | None) -> None:  # noqa: N802
        if event is None:
            super().keyPressEvent(event)
            return
        if event.matches(QKeySequence.StandardKey.Copy):
            self._copy_selection()
            event.accept()
            return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent | None) -> None:  # noqa: N802
        if event is None:
            super().contextMenuEvent(event)
            return
        menu = QMenu(self)
        copy_action = menu.addAction("Copy")
        if copy_action is None:
            return
        copy_action.setEnabled(bool(self.selectedText()))
        copy_action.triggered.connect(self._copy_selection)
        menu.exec(event.globalPos())

    def _copy_selection(self) -> None:
        selected = self.selectedText()
        if not selected:
            return
        clipboard = QApplication.clipboard()
        if clipboard is None:
            return
        clipboard.setText(selected.replace(_SOFT_WRAP_MARK, "").replace("\u2029", "\n"))


class _ProposalRow(QWidget):
    """A parameter and its value share one line whenever they fit."""

    def __init__(self, label: str, proposed: str, parent: QWidget) -> None:
        super().__init__(parent)
        self.setStyleSheet(ACTION_CARD_PROPOSAL_ROW_STYLE)
        self.fields = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.fields.setContentsMargins(0, 0, 0, 0)
        self.label = _SoftWrappingValueLabel(self)
        self.proposed_value = _SoftWrappingValueLabel(self)
        for field, name, text in (
            (self.label, "AssistantProposalLabel", label),
            (self.proposed_value, "AssistantProposalValue", proposed),
        ):
            field.setObjectName(name)
            field.setTextFormat(Qt.TextFormat.PlainText)
            field.set_wrapped_text(text)
            field.setWordWrap(True)
            self.fields.addWidget(field)
        self.proposed_value.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )

    def fit_width(self, width: int) -> int:
        self.setFixedWidth(width)
        fields = (self.label, self.proposed_value)
        stacked = (
            any("\n" in field.text() for field in fields)
            or sum(
                field.fontMetrics().horizontalAdvance(field.text()) for field in fields
            )
            + 12
            > width
        )
        self.fields.setDirection(
            QBoxLayout.Direction.TopToBottom
            if stacked
            else QBoxLayout.Direction.LeftToRight
        )
        self.fields.setSpacing(2 if stacked else 12)
        self.proposed_value.setAlignment(
            Qt.AlignmentFlag.AlignLeft if stacked else Qt.AlignmentFlag.AlignRight
        )
        for field in fields:
            field.setMinimumHeight(0)
        self.fields.activate()
        for field in fields:
            field.fit_height_to_current_width()
        self.fields.activate()
        return self.fields.sizeHint().height()


class AssistantConfirmationCard(QFrame):
    """Present one exact correlated assistant action for user approval."""

    decision_requested = pyqtSignal(object, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._request: AgentConfirmationRequest | None = None
        self.setObjectName("AssistantConfirmationCard")
        self.setStyleSheet(ACTION_CARD_FRAME_STYLE)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Maximum,
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.title_label = QLabel("Confirmation required")
        self.title_label.setObjectName("AssistantActionCardTitle")
        self.title_label.setStyleSheet(ACTION_CARD_TITLE_STYLE)
        self.title_label.setWordWrap(True)
        layout.addWidget(self.title_label)

        self.impact_label = QLabel("")
        self.impact_label.setObjectName("AssistantActionCardImpact")
        self.impact_label.setStyleSheet(ACTION_CARD_TEXT_STYLE)
        self.impact_label.setTextFormat(Qt.TextFormat.PlainText)
        self.impact_label.setWordWrap(True)
        self.impact_label.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Minimum,
        )
        self.impact_label.setVisible(False)
        layout.addWidget(self.impact_label)

        self.context_warning = QLabel("")
        self.context_warning.setObjectName("AssistantActionContextWarning")
        self.context_warning.setStyleSheet(ACTION_CARD_CONTEXT_WARNING_STYLE)
        self.context_warning.setWordWrap(True)
        self.context_warning.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Minimum,
        )
        self.context_warning.setVisible(False)
        layout.addWidget(self.context_warning)

        self.proposal_rows_widget = QWidget(self)
        self.proposal_rows_widget.setObjectName("AssistantProposalRows")
        self.proposal_rows_widget.setStyleSheet(
            "background: transparent; border: none;"
        )
        self.proposal_rows_layout = QVBoxLayout(self.proposal_rows_widget)
        self.proposal_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.proposal_rows_layout.setSpacing(6)
        self.proposal_rows: list[_ProposalRow] = []

        self.proposal_rows_widget.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )
        layout.addWidget(self.proposal_rows_widget)

        button_row = QWidget(self)
        button_row.setObjectName("AssistantActionCardButtons")
        button_row.setStyleSheet("background: transparent; border: none;")
        button_layout = QBoxLayout(
            QBoxLayout.Direction.LeftToRight,
            button_row,
        )
        self.button_layout = button_layout
        button_layout.setContentsMargins(0, 2, 0, 0)
        button_layout.setSpacing(8)

        self.secondary_button = QPushButton("Cancel")
        self.secondary_button.setAccessibleName(self.secondary_button.text())
        self.secondary_button.setObjectName("AssistantActionCardSecondary")
        self.secondary_button.setStyleSheet(ACTION_CARD_SECONDARY_BUTTON_STYLE)
        self.secondary_button.setMinimumHeight(34)
        self.secondary_button.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.secondary_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.secondary_button.clicked.connect(
            lambda _checked=False: self._resolve(False)
        )
        button_layout.addWidget(self.secondary_button)

        self._action_text = ""
        self.primary_button = QPushButton()
        self.primary_button.setObjectName("AssistantActionCardPrimary")
        self.primary_button.setStyleSheet(ACTION_CARD_PRIMARY_BUTTON_STYLE)
        self.primary_button.setMinimumHeight(34)
        self.primary_button.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.primary_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.primary_button.clicked.connect(lambda _checked=False: self._resolve(True))
        button_layout.addWidget(self.primary_button)
        layout.addWidget(button_row)
        self.proposal_rows_widget.hide()
        self.setVisible(False)

    @property
    def request_id(self) -> str | None:
        """Return the id of the request currently leased to this card."""
        return self._request.request_id if self._request is not None else None

    @property
    def command_name(self) -> str | None:
        """Return the command identity currently leased to this card."""
        return self._request.command_name if self._request is not None else None

    def present(
        self,
        request: AgentConfirmationRequest,
        *,
        current_context_changed: bool = False,
    ) -> None:
        """Render a request without changing or reconstructing its parameters."""
        if not isinstance(request, AgentConfirmationRequest):
            raise TypeError("Assistant confirmation cards require a typed request.")
        self._request = request
        self.setProperty("destructive", request.destructive)
        self.setProperty("riskHighImpact", request.high_impact)
        self.setProperty("riskLongRunning", request.long_running)
        self.setProperty("decisionBoundary", request.decision_boundary)
        self.title_label.setText(request.action_label)
        impact = request.impact_text
        if request.confirmation_kind == "resource_preflight" or (
            not impact and (request.destructive or request.high_impact)
        ):
            impact = request.description
        self.impact_label.setText(impact or "")
        self.impact_label.setVisible(bool(impact))
        self.context_warning.setText(
            "The workflow changed after this suggestion. XBrainLab will validate "
            "the action again before applying it."
            if current_context_changed
            else ""
        )
        self.context_warning.setVisible(current_context_changed)
        self._render_proposal_rows(request)
        self._action_text = _ACTION_BUTTONS.get(
            request.command_name, tool_action_label(request.command_name)
        )
        self.primary_button.setAccessibleDescription(request.action_label)
        self.primary_button.setToolTip(
            request.action_label if request.action_label != self._action_text else ""
        )
        self.primary_button.setStyleSheet(
            ACTION_CARD_DESTRUCTIVE_BUTTON_STYLE
            if request.destructive
            else ACTION_CARD_PRIMARY_BUTTON_STYLE
        )
        self.set_submitting(False)
        self._update_button_layout_direction()
        self.setVisible(True)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)

    def _render_proposal_rows(
        self,
        request: AgentConfirmationRequest,
    ) -> None:
        """Render a human-facing projection without changing the typed request."""
        while self.proposal_rows:
            row = self.proposal_rows.pop()
            self.proposal_rows_layout.removeWidget(row)
            row.deleteLater()
        rows = request.parameter_rows
        if request.command_name == "start_training":
            rows = ()
        elif request.command_name == "apply_bandpass_filter":
            rows = tuple(sorted(rows, key=lambda pair: pair[0] != "Low freq"))
        for raw_label, proposed in rows:
            label = _humanize_parameter_label(raw_label)
            if request.command_name == "set_reference" and proposed != "average":
                # Only lowercase "average" is a method. Channel IDs are literal.
                label, value = "Channel", proposed
            elif request.command_name == "switch_panel":
                value = proposed.replace("_", " ").title()
            else:
                value = _format_display_value(proposed)
                if raw_label in {"Low freq", "High freq", "Freq", "Rate"}:
                    value += " Hz"
            row = _ProposalRow(label, value, self.proposal_rows_widget)
            self.proposal_rows.append(row)
            self.proposal_rows_layout.addWidget(row)
        self.proposal_rows_widget.setVisible(bool(self.proposal_rows))
        self._layout_proposal_rows()

    def resizeEvent(self, event) -> None:  # noqa: N802
        """Stack actions when both labels cannot remain readable."""
        super().resizeEvent(event)
        self._layout_proposal_rows()
        self._update_button_layout_direction()

    def _layout_proposal_rows(self) -> None:
        """Give proposal rows their natural height; the transcript owns scrolling."""
        if not self.proposal_rows:
            return
        layout = self.layout()
        if layout is None:
            return
        margins = layout.contentsMargins()
        width = max(self.contentsRect().width() - margins.left() - margins.right(), 80)
        height = sum(row.fit_width(width) for row in self.proposal_rows)
        spacing = self.proposal_rows_layout.spacing() * (len(self.proposal_rows) - 1)
        self.proposal_rows_widget.setFixedHeight(height + spacing)

    def _update_button_layout_direction(self) -> None:
        """Choose the action layout from rendered labels, not a viewport guess."""
        self.ensurePolished()
        self.primary_button.ensurePolished()
        self.secondary_button.ensurePolished()
        card_layout = self.layout()
        card_margins = (
            card_layout.contentsMargins() if card_layout is not None else None
        )
        button_margins = self.button_layout.contentsMargins()
        horizontal_padding = (
            ((card_margins.left() + card_margins.right()) if card_margins else 0)
            + button_margins.left()
            + button_margins.right()
        )
        available_width = max(self.width() - horizontal_padding, 1)
        required_horizontal_width = (
            self.primary_button.sizeHint().width()
            + self.secondary_button.sizeHint().width()
            + self.button_layout.spacing()
        )
        self.button_layout.setDirection(
            QBoxLayout.Direction.TopToBottom
            if available_width < required_horizontal_width
            else QBoxLayout.Direction.LeftToRight
        )

    def set_submitting(self, submitting: bool) -> None:
        """Prevent duplicate decisions while the runtime accepts the response."""
        self.primary_button.setEnabled(not submitting)
        self.secondary_button.setEnabled(not submitting)
        label = "Working..." if submitting else self._action_text
        self.primary_button.setText(label)
        self.primary_button.setAccessibleName(label)
        self._update_button_layout_direction()

    def clear(self) -> None:
        """Release the UI lease without creating any backend resolution."""
        self._request = None
        self.setVisible(False)

    def _resolve(self, approved: bool) -> None:
        request = self._request
        if request is None or not self.primary_button.isEnabled():
            return
        self.set_submitting(True)
        self.decision_requested.emit(request, approved)
