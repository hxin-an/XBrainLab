"""User-visible Python preview and file export behavior."""

from pathlib import Path
from unittest.mock import patch

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QTextCursor
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QToolButton

from XBrainLab.ui.components.modal_presentation import ModalAlertDialog


def _answer_prompts(monkeypatch, *answers):
    remaining = list(answers)

    def decide(prompt):
        assert prompt.is_confirmation
        button = prompt.confirm_button if remaining.pop(0) else prompt.cancel_button
        assert button is not None and button.isEnabled()
        button.click()
        return prompt.result()

    monkeypatch.setattr(ModalAlertDialog, "exec", decide)
    return remaining


def _preview(qtbot, source, blocker: str | None = ""):
    from XBrainLab.ui.dialogs.python_script_dialog import PythonScriptDialog

    dialog = PythonScriptDialog(source, blocker)
    qtbot.addWidget(dialog)
    dialog.show()
    return dialog


def test_preview_exports_exact_displayed_unicode_and_cancel_keeps_file(
    qtbot, monkeypatch, tmp_path
):
    source = "from pathlib import Path\n\n# Subject file\nsubject = Path('受試者.py')\n"
    dialog = _preview(qtbot, source)
    assert dialog.preview.toPlainText() == source
    assert not dialog.preview.isReadOnly()
    assert dialog.preview.extraSelections()
    qtbot.keyClick(dialog.preview, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    assert dialog.preview.textCursor().hasSelection()
    dialog.preview.copy()
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    assert clipboard.text().replace("\r\n", "\n") == source

    target = tmp_path / "study.py"
    target.write_bytes(b"previous")
    result = QDialog.DialogCode.Rejected

    def choose(picker):
        assert picker.acceptMode() == QFileDialog.AcceptMode.AcceptSave
        assert picker.defaultSuffix() == "py"
        picker.selectFile(str(target.with_suffix("")))
        return result

    monkeypatch.setattr(QFileDialog, "exec", choose)
    dialog.export_button.click()
    assert target.read_bytes() == b"previous"
    result = QDialog.DialogCode.Accepted
    dialog.export_button.click()
    assert target.read_bytes() == source.encode("utf-8")
    assert target.name in dialog.status_label.text()


def test_file_dialog_accepted_without_selection_keeps_the_draft(qtbot, monkeypatch):
    dialog = _preview(qtbot, "study = 1")
    monkeypatch.setattr(QFileDialog, "exec", lambda _: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QFileDialog, "selectedFiles", lambda _: [])
    dialog.open_button.click()
    dialog.export_button.click()
    assert dialog.preview.toPlainText() == "study = 1"
    assert dialog.source_tabs.count() == 1 and dialog.isVisible()


def test_failed_export_can_retry_without_closing(qtbot, monkeypatch, tmp_path):
    dialog = _preview(qtbot, "data = []\n")
    target = tmp_path / "missing" / "study.py"
    _pick_file(dialog, monkeypatch, target, save=True)
    assert "could not" in dialog.status_label.text().lower()
    assert dialog.isVisible() and dialog.export_button.isEnabled()
    target.parent.mkdir()
    dialog.export_button.click()
    assert target.read_bytes() == b"data = []\n"


@pytest.mark.parametrize(
    ("source", "blocker"),
    [("", "No applied review."), ("# Partial preview", "Training cannot be replayed.")],
)
def test_unavailable_or_partial_script_disables_export(qtbot, source, blocker):
    dialog = _preview(qtbot, source, blocker)
    assert not dialog.export_button.isEnabled()
    assert dialog.status_label.isVisible() and dialog.status_label.text() == blocker
    assert dialog.preview.toPlainText() == source


def _pick_file(dialog, monkeypatch, target, *, save=False):
    def choose(picker):
        if not save:
            assert picker.fileMode() == QFileDialog.FileMode.ExistingFile
        if target is None:
            return QDialog.DialogCode.Rejected
        picker.selectFile(str(target))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QFileDialog, "exec", choose)
    (dialog.export_button if save else dialog.open_button).click()


@pytest.mark.parametrize(
    "source,blocker", [("", "Import EEG data."), ("study = 1\n", "")]
)
def test_open_local_source_and_switch_back_without_running_it(
    qtbot, monkeypatch, tmp_path, source, blocker
):
    dialog = _preview(qtbot, source, blocker)
    marker = tmp_path / "executed"
    path = tmp_path / "受試者.py"
    program = (
        "#!/usr/bin/python\n# coding: latin-1\nsubject = 'café'\n"
        f"open({str(marker)!a}, 'w').close()\n"
    )
    path.write_bytes(program.encode("latin-1"))
    _pick_file(dialog, monkeypatch, path)
    assert dialog.preview.isVisible() and not dialog.preview.isReadOnly()
    assert dialog.preview.toPlainText() == program
    assert dialog.preview.extraSelections()
    assert path.name in dialog.windowTitle()
    assert (
        dialog.export_button.isEnabled() and dialog.export_button.text() == "Save As…"
    )
    assert not marker.exists()

    dialog.source_tabs.setCurrentIndex(0)
    assert dialog.preview.toPlainText() == source
    assert dialog.status_label.text() == blocker
    assert dialog.export_button.isEnabled() == bool(source)
    dialog.source_tabs.setCurrentIndex(1)
    assert dialog.preview.toPlainText() == program

    newer = tmp_path / "new.py"
    newer.write_text("answer = '雪'\n", encoding="utf-8-sig")
    from XBrainLab.ui.dialogs import python_script_dialog as scripts

    # Replace an edited file before its deferred highlight can run.
    dialog.preview.insertPlainText("# edited\n")
    assert "*" in dialog.windowTitle()
    with (
        patch.object(scripts, "ask_confirmation", return_value=True) as discard,
        patch.object(
            scripts, "highlight_python_source", wraps=scripts.highlight_python_source
        ) as highlight,
    ):
        _pick_file(dialog, monkeypatch, newer)
        discard.assert_called_once()
        assert dialog.preview.extraSelections()
        qtbot.wait(210)
        highlight.assert_called_once_with(dialog.preview)
    document = dialog.preview.document()
    assert document is not None and not document.isModified()
    assert "*" not in dialog.windowTitle()
    dialog.preview.insertPlainText("# next\n")
    assert "*" in dialog.windowTitle()
    dialog.preview.undo()
    assert "*" not in dialog.windowTitle()
    assert dialog.source_tabs.count() == 2
    assert newer.name in dialog.windowTitle()
    assert dialog.preview.toPlainText() == "answer = '雪'\n"


@pytest.mark.parametrize(
    "failure",
    ["cancel", "missing", "bad_utf8", "bom_conflict", "codec", "size", "lines"],
)
def test_failed_open_preserves_selection_and_previous_file(
    qtbot, monkeypatch, tmp_path, failure
):
    import codecs

    dialog = _preview(qtbot, "study = 1\n")
    previous = tmp_path / "previous.py"
    previous.write_text("keep = 1\n", encoding="utf-8")
    _pick_file(dialog, monkeypatch, previous)

    target = tmp_path / "invalid.py"
    if failure == "cancel":
        target = None
    elif failure == "bad_utf8":
        target.write_bytes(b"# coding: utf-8\nvalue = '\xff'\n")
    elif failure == "bom_conflict":
        target.write_bytes(codecs.BOM_UTF8 + b"# coding: latin-1\n")
    elif failure == "codec":
        target.write_bytes(b"# coding: custompreviewcodec\n")
    elif failure == "lines":
        target.write_bytes(b"#\n" * 20_001)
    elif failure == "size":
        target.write_bytes(b"#" * (1024 * 1024 + 1))

    # A cookie in an untrusted file must never call a host-installed search hook.
    codec_queries = []
    codec_hook = codec_queries.append
    codecs.register(codec_hook)
    try:
        _pick_file(dialog, monkeypatch, target)
    finally:
        codecs.unregister(codec_hook)
    assert "custompreviewcodec" not in codec_queries
    assert dialog.preview.toPlainText() == "keep = 1\n"
    assert previous.name in dialog.windowTitle()
    assert dialog.export_button.isEnabled()
    assert dialog.open_error.isVisible() == (failure != "cancel")
    dialog.source_tabs.setCurrentIndex(0)
    assert dialog.export_button.isEnabled()


def test_sources_align_with_preview_and_open_shares_footer(
    qtbot, monkeypatch, tmp_path
):
    dialog = _preview(qtbot, "value = 1\n")
    dialog.resize(435, 400)
    qtbot.waitExposed(dialog)
    assert not dialog.source_tabs.isVisible()
    assert dialog.study_heading.isVisible()
    assert dialog.study_heading.geometry().left() == dialog.preview.geometry().left()
    assert dialog.open_button.geometry().top() > dialog.preview.geometry().bottom()
    assert dialog.open_button.geometry().left() == dialog.preview.geometry().left()
    assert dialog.open_button.mapTo(dialog, dialog.open_button.rect().center()).y() == (
        dialog.export_button.mapTo(dialog, dialog.export_button.rect().center()).y()
    )

    path = tmp_path / "opened.py"
    path.write_text("value = 2\n", encoding="utf-8")
    _pick_file(dialog, monkeypatch, path)
    qtbot.waitUntil(dialog.source_tabs.isVisible)
    assert not dialog.study_heading.isVisible()
    assert dialog.source_tabs.geometry().left() == dialog.preview.geometry().left()
    assert dialog.source_tabs.geometry().bottom() + 1 == dialog.preview.geometry().top()
    assert dialog.source_tabs.tabRect(0).right() < dialog.source_tabs.tabRect(1).left()


def test_independent_edit_buffers_save_and_emit_only_on_run(
    qtbot, monkeypatch, tmp_path
):
    dialog = _preview(qtbot, "study = 1\n")
    calls = []
    dialog.run_requested.connect(
        lambda source, filename: calls.append((source, filename))
    )
    dialog.preview.moveCursor(QTextCursor.MoveOperation.End)
    qtbot.keyClicks(dialog.preview, "# first")
    cursor = dialog.preview.textCursor().position()
    assert "*" in dialog.study_heading.text()

    path = tmp_path / "外部.py"
    path.write_bytes(b"# coding: latin-1\ns = 'caf\xe9'\n")
    _pick_file(dialog, monkeypatch, path)
    dialog.preview.moveCursor(QTextCursor.MoveOperation.End)
    qtbot.keyClicks(dialog.preview, "n = 42")
    assert "*" in dialog.source_tabs.tabText(1)
    assert not calls
    dialog.source_tabs.setCurrentIndex(0)
    assert dialog.preview.textCursor().position() == cursor
    dialog.preview.undo()
    assert dialog.preview.toPlainText() == "study = 1\n"
    answers = _answer_prompts(monkeypatch, False, True)
    dialog.run_button.click()
    assert not calls
    dialog.run_button.click()
    assert calls == [("study = 1\n", "<XBrainLab script>")]
    assert not answers
    dialog.source_tabs.setCurrentIndex(1)
    assert dialog.preview.toPlainText().endswith("n = 42")
    dialog.run_button.click()
    assert calls[-1][0] == dialog.preview.toPlainText()
    assert Path(calls[-1][1]) == path
    output = tmp_path / "copie.py"
    _pick_file(dialog, monkeypatch, output, save=True)
    assert output.read_bytes() == path.read_bytes() + b"n = 42"
    assert "*" not in dialog.source_tabs.tabText(1)
    dialog.run_button.click()
    assert Path(calls[-1][1]) == output


def test_busy_dialog_stays_open_and_selects_the_failed_line(qtbot):
    dialog = _preview(qtbot, "first = 1\nsecond = 2\n")
    dialog.set_run_busy(True)
    assert not dialog.run_button.isEnabled()
    assert not dialog.open_button.isEnabled()
    assert not dialog.export_button.isEnabled()
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    dialog.close()
    assert dialog.isVisible()
    assert dialog.preview.isReadOnly()
    assert dialog.run_button.text() == "Run" and not dialog.status_label.isVisible()
    dialog.show_run_error("Cannot build session", 2)
    assert dialog.isVisible() and dialog.run_button.isEnabled()
    assert not dialog.preview.isReadOnly()
    assert dialog.preview.textCursor().selectedText() == "second = 2"
    qtbot.wait(1100)
    assert dialog.run_button.text() == "Run" and dialog.run_button.isEnabled()
    assert "Cannot build session" in dialog.open_error.text()
    assert "2" in dialog.open_error.text()
    dialog.show_run_error("x" * 100_000 + "\n" * 200)
    assert len(dialog.open_error.text()) <= 601
    assert dialog.width() < 1000


def test_empty_starter_and_partial_current_script_admission(qtbot):
    empty = _preview(qtbot, "", None)
    assert "def build_session():" in empty.preview.toPlainText()
    assert "import_data(" not in empty.preview.toPlainText()
    assert "path/to/" not in empty.preview.toPlainText()
    assert empty.run_button.isEnabled()
    partial = _preview(qtbot, "partial = True", "Training cannot be replayed.")
    qtbot.keyClicks(partial.preview, "# modified ")
    assert not partial.export_button.isEnabled() and not partial.run_button.isEnabled()
    partial.accept()


def test_discard_request_preserves_both_drafts_when_cancelled(
    qtbot, monkeypatch, tmp_path
):
    dialog = _preview(qtbot, "study = 1")
    first = tmp_path / "first.py"
    first.write_text("local = 1", encoding="utf-8")
    second = tmp_path / "second.py"
    second.write_text("local = 2", encoding="utf-8")
    _pick_file(dialog, monkeypatch, first)
    dialog.preview.moveCursor(QTextCursor.MoveOperation.End)
    qtbot.keyClicks(dialog.preview, "0")
    dialog.source_tabs.setCurrentIndex(0)
    dialog.preview.moveCursor(QTextCursor.MoveOperation.End)
    qtbot.keyClicks(dialog.preview, "0")

    answers = _answer_prompts(monkeypatch, False, False, True)
    _pick_file(dialog, monkeypatch, second)
    assert dialog.source_tabs.currentIndex() == 0
    assert dialog.preview.toPlainText() == "study = 10"
    assert not dialog.close()
    dialog.source_tabs.setCurrentIndex(1)
    assert dialog.preview.toPlainText() == "local = 10"
    assert dialog.close()
    assert not answers


def test_typing_recolors_without_moving_cursor_or_running(qtbot):
    dialog = _preview(qtbot, "session = None")
    calls = []
    dialog.run_requested.connect(lambda *args: calls.append(args))
    dialog.preview.moveCursor(QTextCursor.MoveOperation.End)
    qtbot.keyClick(dialog.preview, Qt.Key.Key_Return)
    qtbot.keyClicks(dialog.preview, "# changed")
    cursor = dialog.preview.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock)
    dialog.preview.setTextCursor(cursor)

    def has_comment():
        return any(
            s.cursor.selectedText() == "# changed"
            for s in dialog.preview.extraSelections()
        )

    qtbot.waitUntil(has_comment)
    assert dialog.preview.textCursor().position() == cursor.position()
    document = dialog.preview.document()
    assert document is not None and document.isUndoAvailable()
    assert not calls
    dialog.preview.undo()
    assert "# changed" not in dialog.preview.toPlainText()
    dialog.accept()


def test_study_file_folds_preserve_edits_execution_export_and_error_line(
    qtbot, monkeypatch, tmp_path
):
    source = (
        "session.import_data(\n"
        "    EEG_SOURCE,\n"
        "    label_sources=[\n"
        "        'one.tsv',\n"
        "        'two.tsv',\n"
        "        'three.tsv',\n"
        "    ],\n"
        "    choices={\n"
        "        'selected_eeg_files': [\n"
        "            'one.fif',\n"
        "            'two.fif',\n"
        "            'three.fif',\n"
        "        ],\n"
        "    },\n"
        ")\n"
        "session.resample(rate=128)\n"
    )
    dialog = _preview(qtbot, source)
    editor = dialog.preview
    document = editor.document()
    assert document is not None
    labels = next(
        b for b in editor.findChildren(QToolButton) if "label" in b.accessibleName()
    )
    qtbot.waitExposed(dialog)
    assert labels.isVisible() and not labels.text()
    assert "3 files" in labels.toolTip()
    header = QTextCursor(document.findBlockByNumber(2))
    header.movePosition(QTextCursor.MoveOperation.Right, n=4)
    assert 0 <= labels.geometry().left() < labels.geometry().right()
    assert labels.geometry().right() < editor.cursorRect(header).left()
    assert labels.arrowType() == Qt.ArrowType.RightArrow
    assert not document.findBlockByNumber(3).isVisible()
    assert not document.findBlockByNumber(9).isVisible()
    assert document.findBlockByNumber(15).isVisible()
    assert not document.isModified()
    with qtbot.waitSignal(dialog.run_requested) as run:
        dialog.run_button.click()
    assert run.args[0] == source
    labels.click()
    assert labels.arrowType() == Qt.ArrowType.DownArrow
    row = document.findBlockByNumber(4)
    assert row.isVisible()
    cursor = QTextCursor(row)
    cursor.select(QTextCursor.SelectionType.LineUnderCursor)
    cursor.insertText("        '新.tsv',")
    expected = source.replace("two.tsv", "新.tsv")
    labels.click()
    assert not row.isVisible()
    destination = tmp_path / "folds.py"
    _pick_file(dialog, monkeypatch, destination, save=True)
    assert destination.read_text(encoding="utf-8") == expected
    dialog.show_run_error("Missing label", line=5)
    assert row.isVisible() and "新.tsv" in editor.textCursor().selectedText()
    assert not document.findBlockByNumber(9).isVisible()
    assert editor.document() is document and document.isUndoAvailable()


def test_short_file_lists_stay_visible_and_unfinished_edit_keeps_long_list_folded(
    qtbot,
):
    source = (
        "rate = 128\n"
        "session.import_data(EEG, choices={\n"
        "    'selected_eeg_files': [\n"
        "        'one.fif',\n        'two.fif',\n"
        "    ],\n"
        "    'required_label_carriers': [\n"
        "        'a',\n        'b',\n        'c',\n"
        "    ],\n"
        "    'label_carrier_choices': {\n"
        "        ['editing']: {},\n"
        "    },\n"
        "})\n"
        "label_sources=[\n"
    )
    dialog = _preview(qtbot, source)
    editor = dialog.preview
    assert editor.toPlainText() == source
    (button,) = editor.findChildren(QToolButton)
    assert "3 files" in button.toolTip()
    editor.moveCursor(QTextCursor.MoveOperation.Start)
    editor.moveCursor(QTextCursor.MoveOperation.EndOfLine)
    qtbot.keyClicks(editor, " +")
    qtbot.wait(200)
    document = editor.document()
    assert document is not None
    assert document.findBlockByNumber(3).isVisible()
    assert not document.findBlockByNumber(7).isVisible()
    cursor = QTextCursor(document.findBlockByNumber(7))
    editor.setTextCursor(cursor)
    assert button.isChecked() and cursor.block().isVisible()


@pytest.mark.parametrize("from_header", [True, False])
def test_deleting_across_a_fold_first_reveals_the_files(qtbot, from_header):
    source = "session.import_data(\n    label_sources=[\n        'a',\n        'b',\n        'c',\n    ],\n)\n"
    dialog = _preview(qtbot, source)
    editor = dialog.preview
    document = editor.document()
    assert document is not None
    block = document.findBlockByNumber(1 if from_header else 6)
    cursor = QTextCursor(block)
    if from_header:
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
    editor.setTextCursor(cursor)
    qtbot.keyClick(editor, Qt.Key.Key_Delete if from_header else Qt.Key.Key_Backspace)
    assert editor.toPlainText() == source
    assert document.findBlockByNumber(2).isVisible()
