"""Apply lightweight Python token colors without mutating the editor document."""

import keyword
import token
import tokenize
from bisect import bisect_left
from io import StringIO

from PyQt6.QtGui import QColor, QTextCursor, QTextDocument
from PyQt6.QtWidgets import QPlainTextEdit, QTextEdit

from XBrainLab.ui.styles.theme import Theme

# Tokenize short previews only and bound Qt's number of paint selections.
_MAX_HIGHLIGHT_CHARACTERS = 24_000
_MAX_COLORED_TOKENS = 640

_COLORS = {
    "KEYWORD": "#a8c9f4",
    "STRING": Theme.LOG_INFO,
    "FSTRING_START": Theme.LOG_INFO,
    "FSTRING_MIDDLE": Theme.LOG_INFO,
    "FSTRING_END": Theme.LOG_INFO,
    "NUMBER": Theme.LOG_WARNING,
    "COMMENT": Theme.TEXT_SECONDARY,
}


def script_text(document: QTextDocument) -> str:
    # Qt stores paragraph breaks as U+2029. toPlainText() also rewrites
    # non-breaking spaces that may be part of Python strings.
    return document.toRawText().replace("\u2029", "\n")


def highlight_python_source(preview: QTextEdit | QPlainTextEdit) -> None:
    """Color the current document while preserving cursor, selection and undo."""
    preview.setExtraSelections([])
    document = preview.document()
    if document is None or document.characterCount() > _MAX_HIGHLIGHT_CHARACTERS + 1:
        return

    text = script_text(document)
    # Qt counts UTF-16 units. Only line breaks and non-BMP characters
    # change the mapping from Python token coordinates.
    starts = [0]
    wide = []
    for index, char in enumerate(text):
        if char == "\n":
            starts.append(index + 1)
        elif ord(char) > 0xFFFF:
            wide.append(index)

    def position(point: tuple[int, int]) -> int:
        row, column = point
        index = starts[row - 1] + column
        return index + bisect_left(wide, index)

    selections: list[QTextEdit.ExtraSelection] = []
    cursor = QTextCursor(document)
    try:
        for item in tokenize.generate_tokens(StringIO(text).readline):
            kind = token.tok_name[item.type]
            if item.type == token.NAME and keyword.iskeyword(item.string):
                kind = "KEYWORD"
            color = _COLORS.get(kind)
            if color is None:
                continue
            if len(selections) == _MAX_COLORED_TOKENS:
                return

            cursor.setPosition(position(item.start))
            cursor.setPosition(position(item.end), QTextCursor.MoveMode.KeepAnchor)
            selection = QTextEdit.ExtraSelection()
            selection.cursor = cursor
            selection.format.setForeground(QColor(color))
            selections.append(selection)
    except (tokenize.TokenError, SyntaxError):
        # An unfinished snippet can still display the tokens preceding its error.
        pass
    preview.setExtraSelections(selections)
