"""Apply lightweight Python token colors without mutating the editor document."""

import keyword
import token
import tokenize
from io import StringIO

from PyQt6.QtGui import QColor, QTextCursor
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


def highlight_python_source(preview: QTextEdit | QPlainTextEdit) -> None:
    """Color the current document while preserving cursor, selection and undo."""
    preview.setExtraSelections([])
    document = preview.document()
    if document is None or document.characterCount() > _MAX_HIGHLIGHT_CHARACTERS + 1:
        return

    # QTextDocument normalizes line endings. Translate Python's (row, column)
    # code-point spans into absolute UTF-16 offsets in that displayed document.
    text = document.toRawText().replace("\u2029", "\n")
    offsets = [[0]]
    position = 0
    for char in text:
        position += 2 if ord(char) > 0xFFFF else 1
        if char == "\n":
            offsets.append([position])
        else:
            offsets[-1].append(position)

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

            row, column = item.start
            end_row, end_column = item.end
            cursor.setPosition(offsets[row - 1][column])
            cursor.setPosition(
                offsets[end_row - 1][end_column], QTextCursor.MoveMode.KeepAnchor
            )
            selection = QTextEdit.ExtraSelection()
            selection.cursor = cursor
            selection.format.setForeground(QColor(color))
            selections.append(selection)
    except (tokenize.TokenError, SyntaxError):
        # An unfinished snippet can still display the tokens preceding its error.
        pass
    preview.setExtraSelections(selections)
