"""Read-only Python colors preserve the displayed token boundaries and text."""

import pytest
from PyQt6.QtWidgets import QPlainTextEdit, QTextEdit

from XBrainLab.ui.dialogs.python_script_highlighting import highlight_python_source


@pytest.mark.parametrize("editor", [QTextEdit, QPlainTextEdit])
def test_colored_spans_match_python_text_and_do_not_reformat_it(qtbot, editor):
    preview = editor()
    qtbot.addWidget(preview)
    source = '"""🧠\nif 🐍11🧠"""; return 42  # note\n'
    preview.setPlainText(source)
    highlight_python_source(preview)
    colors = {
        selection.cursor.selectedText().replace(
            "\u2029", "\n"
        ): selection.format.foreground().color().name()
        for selection in preview.extraSelections()
    }

    assert set(colors) == {'"""🧠\nif 🐍11🧠"""', "return", "42", "# note"}
    assert len(set(colors.values())) == 4
    preview.selectAll()
    assert preview.textCursor().selection().toPlainText() == source
    assert not preview.document().isModified()


@pytest.mark.parametrize("snippet", ["def unfinished(", "  if 1:\n pass\n  return"])
def test_unfinished_source_and_large_plain_fallback(qtbot, snippet):
    preview = QTextEdit()
    qtbot.addWidget(preview)
    preview.setPlainText(snippet)
    highlight_python_source(preview)
    assert preview.toPlainText() == snippet

    large = "value = 123  # a comment\n" * 3000
    preview.setPlainText(large)
    highlight_python_source(preview)
    assert preview.toPlainText() == large
    assert not preview.extraSelections()
