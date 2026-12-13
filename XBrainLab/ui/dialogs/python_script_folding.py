"""Inline file-list disclosures for the editable Current study script."""

import ast
import tokenize
from collections import defaultdict, deque
from collections.abc import Iterator
from io import StringIO

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import (
    QKeyEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QTextBlock,
    QTextCursor,
)
from PyQt6.QtWidgets import QPlainTextEdit, QToolButton

from XBrainLab.scripting.render import FOLD_MIN_ITEMS

_FILE_FIELDS = {
    "label_sources": "External label files",
    "selected_eeg_files": "EEG files",
    "eeg_files": "EEG files",
    "required_label_carriers": "Required label files",
    "excluded_label_carriers": "Excluded label files",
    "label_carrier_choices": "Per-file label settings",
}


def _fold_size(literal: str, closing: str) -> int:
    try:
        items = ast.literal_eval(literal)
    except (SyntaxError, TypeError, ValueError, RecursionError, OverflowError):
        return 0
    if isinstance(items, dict if closing == "}" else list) and all(
        isinstance(item, str) for item in items
    ):
        return len(items)
    return 0


def _file_lists(source: str) -> Iterator[tuple[str, int, int, int]]:
    """Read standalone import literals even while another expression is unfinished."""
    if not any(key in source for key in _FILE_FIELDS):
        return
    lines = source.split("\n")
    # Each unfinished header used to rescan the entire remainder of the draft.
    endings: dict[str, deque[int]] = defaultdict(deque)
    for index, text in enumerate(lines):
        end = text.rstrip().removesuffix(",")
        if end.lstrip() in ("]", "}"):
            endings[end].append(index)
    try:
        tokens = tokenize.generate_tokens(StringIO(source).readline)
        for token in tokens:
            if token.type != tokenize.OP or token.string not in ("[", "{"):
                continue
            line, column = token.start
            header = lines[line - 1]
            prefix = header[:column].strip()
            if prefix == "label_sources=":
                key = "label_sources"
            elif prefix.endswith(":"):
                key = prefix[:-1].strip("'\"")
            else:
                continue
            if key not in _FILE_FIELDS or header[column:].rstrip() != token.string:
                continue
            closing = "}" if key == "label_carrier_choices" else "]"
            end = header[: len(header) - len(header.lstrip())] + closing
            candidates = endings[end]
            while candidates and candidates[0] < line:
                candidates.popleft()
            if candidates:
                last = candidates[0]
                literal = "\n".join([token.string, *lines[line:last], closing])
                count = _fold_size(literal, closing)
                if count >= FOLD_MIN_ITEMS:
                    yield _FILE_FIELDS[key], line - 1, last, count
    except (SyntaxError, tokenize.TokenError):
        # The local draft may end mid-expression while the user types.
        return


class StudyScriptEditor(QPlainTextEdit):
    """Fold document blocks in place; text, selections and undo stay in Qt."""

    def __init__(self, source: str):
        super().__init__()
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        # Reserve space for a column-zero arrow before loading the editable text.
        document = self.document()
        if document is not None:
            document.setDocumentMargin(20)
        self.setPlainText(source)
        self._ranges: dict[QToolButton, tuple[QTextBlock, QTextBlock]] = {}
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(120)
        self._refresh_timer.timeout.connect(self._refresh_folds)
        self.textChanged.connect(self._refresh_timer.start)
        self.updateRequest.connect(self._position_buttons)
        self.cursorPositionChanged.connect(self._reveal_selection)
        self.selectionChanged.connect(self._reveal_selection)
        self._refresh_folds(initial=True)

    def _refresh_folds(self, *, initial: bool = False) -> None:
        document = self.document()
        if document is None:
            return
        # Track the header block across insertions and deletions above a list.
        available = {
            header.blockNumber(): button
            for button, (header, _) in self._ranges.items()
            if header.isValid()
        }
        previous = self._ranges
        self._ranges = {}
        hidden: set[int] = set()
        for label, first, last, count in _file_lists(document.toPlainText()):
            button = available.pop(first, None)
            if button is None:
                button = QToolButton(self.viewport())
                button.setAutoRaise(True)
                button.setCheckable(True)
                button.setChecked(not initial)
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.clicked.connect(lambda _, b=button: self._toggle(b))
            button.setAccessibleName(f"{label} ({count})")
            button.setToolTip(f"{count} files")
            self._ranges[button] = (
                document.findBlockByNumber(first),
                document.findBlockByNumber(last),
            )
            if not button.isChecked():
                hidden.update(range(first + 1, last + 1))
            self._set_arrow(button)
        for button in previous.keys() - self._ranges.keys():
            button.hide()
            button.deleteLater()
        if previous or self._ranges:
            block = document.begin()
            while block.isValid():
                visible = block.blockNumber() not in hidden
                if visible != block.isVisible():
                    block.setVisible(visible)
                    block.setLineCount(int(visible))
                block = block.next()
            self._relayout()

    @staticmethod
    def _set_arrow(button: QToolButton) -> None:
        button.setArrowType(
            Qt.ArrowType.DownArrow if button.isChecked() else Qt.ArrowType.RightArrow
        )

    def _toggle(self, button: QToolButton) -> None:
        document = self.document()
        if document is None or button not in self._ranges:
            return
        header, closing = self._ranges[button]
        if not header.isValid() or not closing.isValid():
            return
        first, last = header.blockNumber(), closing.blockNumber()
        expanded = button.isChecked()
        cursor = self.textCursor()
        if (
            not expanded
            and cursor.selectionEnd() >= header.position() + header.length()
            and cursor.selectionStart() < closing.position() + closing.length()
        ):
            self.setTextCursor(QTextCursor(document.findBlockByNumber(first)))
        block = document.findBlockByNumber(first + 1)
        while block.isValid() and block.blockNumber() <= last:
            block.setVisible(expanded)
            block.setLineCount(int(expanded))
            block = block.next()
        self._set_arrow(button)
        self._relayout()

    def keyPressEvent(self, event: QKeyEvent | None) -> None:  # noqa: N802
        # A deletion across a collapsed boundary would join an unseen file line.
        cursor = self.textCursor()
        if event is not None and not cursor.hasSelection():
            neighbor = None
            if event.key() == Qt.Key.Key_Delete and cursor.atBlockEnd():
                neighbor = cursor.block().next()
            elif event.key() == Qt.Key.Key_Backspace and cursor.atBlockStart():
                neighbor = cursor.block().previous()
            if neighbor is not None and neighbor.isValid() and not neighbor.isVisible():
                self.reveal_line(neighbor.blockNumber())
                event.accept()
                return
        super().keyPressEvent(event)

    def _reveal_selection(self) -> None:
        cursor = self.textCursor()
        for button, (header, closing) in self._ranges.items():
            if (
                not button.isChecked()
                and header.isValid()
                and closing.isValid()
                and cursor.selectionEnd() >= header.position() + header.length()
                and cursor.selectionStart() < closing.position() + closing.length()
            ):
                button.setChecked(True)
                self._toggle(button)

    def reveal_line(self, number: int) -> None:
        if self._refresh_timer.isActive():
            self._refresh_timer.stop()
            self._refresh_folds()
        for button, (header, closing) in self._ranges.items():
            if (
                header.isValid()
                and closing.isValid()
                and header.blockNumber() < number <= closing.blockNumber()
                and not button.isChecked()
            ):
                button.click()
                break

    def _relayout(self) -> None:
        document = self.document()
        if document is not None:
            document.markContentsDirty(0, document.characterCount())
            layout = document.documentLayout()
            if layout is not None:
                layout.documentSizeChanged.emit(layout.documentSize())
        viewport = self.viewport()
        if viewport is not None:
            viewport.update()
        self._position_buttons()

    def _position_buttons(self) -> None:
        viewport = self.viewport()
        if viewport is None:
            return
        for button, (header, _) in self._ranges.items():
            if not header.isValid():
                button.hide()
                continue
            cursor = QTextCursor(header)
            indent = len(header.text()) - len(header.text().lstrip())
            cursor.setPosition(header.position() + indent)
            rect = self.cursorRect(cursor)
            width = min(16, rect.height())
            button.setGeometry(
                rect.left() - width - 2, rect.top(), width, rect.height()
            )
            button.setVisible(viewport.rect().intersects(button.geometry()))

    def paintEvent(self, event: QPaintEvent | None) -> None:  # noqa: N802
        super().paintEvent(event)
        viewport = self.viewport()
        if viewport is None or not self._ranges:
            return
        painter = QPainter(viewport)
        painter.setPen(self.palette().color(QPalette.ColorRole.PlaceholderText))
        for button, (header, closing) in self._ranges.items():
            if button.isChecked() or not header.isValid() or not closing.isValid():
                continue
            cursor = QTextCursor(header)
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
            rect = self.cursorRect(cursor)
            if viewport.rect().intersects(rect):
                painter.drawText(
                    rect.left() + 1,
                    rect.top() + self.fontMetrics().ascent(),
                    "…" + closing.text().strip(),
                )
        painter.end()
