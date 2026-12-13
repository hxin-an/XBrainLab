"""Edit a study script or a local Python file in the desktop."""

import re
from codecs import BOM_UTF8
from encodings.aliases import aliases as encoding_aliases
from pathlib import Path
from typing import cast

from PyQt6.QtCore import QIODevice, QSaveFile, QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QTextCursor, QTextDocument
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTabBar,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.scripting.render import EMPTY_SESSION_SCRIPT
from XBrainLab.ui.components.modal_presentation import AlertSeverity, ask_confirmation
from XBrainLab.ui.dialogs.common import (
    dark_dialog_stylesheet,
    normalize_dialog_button_box,
)
from XBrainLab.ui.dialogs.python_script_folding import StudyScriptEditor
from XBrainLab.ui.dialogs.python_script_highlighting import (
    highlight_python_source,
    script_text,
)
from XBrainLab.ui.styles.theme import Theme

_MAX_SCRIPT_BYTES = 1024 * 1024
_ENCODING_COOKIE = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")
# A filename or encoding cookie must never select a Python module or invoke a
# registered codec hook. Resolve supported text encodings to known stdlib names.
_SCRIPT_ENCODINGS = {
    "ascii",
    "utf_8",
    "utf_8_sig",
    "latin_1",
    "big5",
    "big5hkscs",
    "cp950",
    "cp932",
    "shift_jis",
    "euc_jp",
    "cp949",
    "euc_kr",
    "gb18030",
    "gbk",
    "gb2312",
    *(f"cp{n}" for n in range(1250, 1259)),
    *(f"iso8859_{n}" for n in range(2, 17) if n != 12),
}


def _choose_file(picker: QFileDialog) -> str | None:
    try:
        if picker.exec() == QDialog.DialogCode.Accepted:
            return next(iter(picker.selectedFiles()), None)
        return None
    finally:
        picker.deleteLater()


def _read_python_source(path: Path) -> str:
    if path.suffix.lower() != ".py" or not path.is_file():
        raise ValueError("Choose an existing .py file.")
    with path.open("rb") as stream:
        data = stream.read(_MAX_SCRIPT_BYTES + 1)
    if len(data) > _MAX_SCRIPT_BYTES:
        raise ValueError("This file exceeds the 1 MiB preview limit.")

    body = data.removeprefix(BOM_UTF8)
    encoding = _python_encoding(data)
    try:
        text = body.decode(encoding)
    except UnicodeDecodeError as error:
        raise ValueError(
            "The file could not be decoded. Check its source encoding."
        ) from error
    # Qt creates a separate text block per paragraph. Dense, short-line files
    # can otherwise stall the event loop even below the byte limit.
    if len(text.splitlines()) > 20_000:
        raise ValueError("This file exceeds the 20,000-line preview limit.")
    return text


def _python_encoding(data: bytes) -> str:
    body = data.removeprefix(BOM_UTF8)
    header = body.split(b"\n", 2)
    cookie = _ENCODING_COOKIE.match(header[0])
    first_line = header[0].strip()
    if (
        not cookie
        and len(header) > 1
        and (not first_line or first_line.startswith(b"#"))
    ):
        cookie = _ENCODING_COOKIE.match(header[1])
    encoding = "utf_8"
    if cookie:
        name = cookie[1].decode("ascii").lower().replace("-", "_")
        encoding = encoding_aliases.get(name, name)
        if encoding not in _SCRIPT_ENCODINGS:
            raise ValueError(
                "This source encoding is unsupported. Save a UTF-8 copy to preview it."
            )
        if data.startswith(BOM_UTF8) and encoding not in {"utf_8", "utf_8_sig"}:
            raise ValueError(
                "The declared encoding conflicts with the UTF-8 byte order mark."
            )
    return encoding


def _editor_document(editor: QTextEdit | StudyScriptEditor) -> QTextDocument:
    document = editor.document()
    if document is None:
        raise RuntimeError("The script editor has no text document.")
    return document


class PythonScriptDialog(QDialog):
    """Keep the study draft and local file in independently editable documents."""

    run_requested = pyqtSignal(str, str)

    def __init__(self, source: str, blocker: str | None, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Python script")
        self.setStyleSheet(dark_dialog_stylesheet())
        self._blocker = blocker or ""
        self._busy = False
        self._opened_path: Path | None = None
        self._study_saved_path: Path | None = None
        if not source and not blocker:
            source = EMPTY_SESSION_SCRIPT
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        content = QVBoxLayout()
        content.setSpacing(0)
        self.study_heading = QLabel("Current study")
        self.study_heading.setStyleSheet("font-weight: 600; padding-bottom: 8px;")
        content.addWidget(self.study_heading)

        self.source_tabs = QTabBar()
        self.source_tabs.setAccessibleName("Script source")
        self.source_tabs.setExpanding(False)
        self.source_tabs.setDrawBase(False)
        self.source_tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.source_tabs.setStyleSheet(f"""
            QTabBar {{ border: none; background: transparent; }}
            QTabBar::tab {{
                padding: 6px 12px;
                margin-right: 2px;
                color: {Theme.TEXT_SECONDARY};
                background: {Theme.BACKGROUND_MID};
                border: none;
                border-top: 2px solid transparent;
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
            }}
            QTabBar::tab:selected {{
                color: {Theme.TEXT_PRIMARY};
                background: {Theme.METRICS_TABLE_BG};
                border-top-color: {Theme.ACCENT_PRIMARY};
            }}
            QTabBar::tab:!selected:hover {{ color: {Theme.TEXT_PRIMARY}; }}
        """)
        self.source_tabs.addTab("Current study")
        self.source_tabs.hide()
        content.addWidget(self.source_tabs)

        self._study_editor = StudyScriptEditor(source)
        self._file_editor = QTextEdit()
        self._file_editor.setAcceptRichText(False)
        self._file_editor.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self._configure_editor(self._study_editor)
        self._file_highlight = self._configure_editor(self._file_editor)
        self._study_editor.setVisible(bool(source))
        self._file_editor.hide()
        content.addWidget(self._study_editor, 1)
        content.addWidget(self._file_editor, 1)

        self.status_label = QLabel(self._blocker)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {Theme.TEXT_SECONDARY};")
        self.status_label.setVisible(bool(blocker))
        self.status_label.setContentsMargins(0, 6, 0, 0)
        content.addWidget(self.status_label)

        self.open_error = QLabel()
        self.open_error.setWordWrap(True)
        self.open_error.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.open_error.setTextFormat(Qt.TextFormat.PlainText)
        self.open_error.setStyleSheet(f"color: {Theme.ACCENT_ERROR};")
        self.open_error.hide()
        self.open_error.setContentsMargins(0, 6, 0, 0)
        content.addWidget(self.open_error)
        content.addStretch()
        layout.addLayout(content, 1)

        actions = QHBoxLayout()
        self.open_button = QPushButton("Open Script…")
        self.open_button.setAutoDefault(False)
        self.open_button.clicked.connect(self._open_script)
        actions.addWidget(self.open_button)
        self.export_button = QPushButton("Save As…")
        self.export_button.setAutoDefault(False)
        self.export_button.clicked.connect(self._save_as)
        actions.addWidget(self.export_button)
        actions.addStretch(1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        normalize_dialog_button_box(buttons, ok_text="Run", cancel_text="Close")
        self.run_button = cast(
            QPushButton,
            buttons.button(QDialogButtonBox.StandardButton.Ok),
        )
        self._running_hint = QTimer(self)
        self._running_hint.setSingleShot(True)
        self._running_hint.setInterval(1000)
        self._running_hint.timeout.connect(self._show_running_hint)
        self.run_button.setToolTip("Run trusted Python and apply its returned session")
        self._close_button = cast(
            QPushButton, buttons.button(QDialogButtonBox.StandardButton.Cancel)
        )
        buttons.accepted.connect(self._request_run)
        buttons.rejected.connect(self.reject)
        actions.addWidget(buttons)
        layout.addLayout(actions)
        self.source_tabs.currentChanged.connect(self._show_source)

        self._show_source(0)
        if source:
            self.resize(720, 460)
        else:
            self.resize(440, self.sizeHint().height())

    @property
    def preview(self) -> QTextEdit | StudyScriptEditor:
        """Return the visible editor for the selected source."""
        return (
            self._file_editor
            if self.source_tabs.currentIndex() == 1
            else self._study_editor
        )

    def _configure_editor(self, editor: QTextEdit | StudyScriptEditor) -> QTimer:
        editor.setAccessibleName("Python script editor")
        editor.setStyleSheet(
            "QTextEdit, QPlainTextEdit { "
            "font-family: Consolas, 'Courier New', monospace; }"
        )
        highlight_python_source(editor)
        timer = QTimer(editor)
        timer.setSingleShot(True)
        timer.setInterval(100)
        timer.timeout.connect(self._highlight_editor)
        editor.textChanged.connect(timer.start)
        editor.textChanged.connect(self._sync_actions)
        return timer

    def _highlight_editor(self) -> None:
        # A bound Qt receiver disconnects with the dialog. Capturing the editor
        # in a timer callback can keep a pending draft alive past teardown.
        timer = self.sender()
        if isinstance(timer, QTimer):
            editor = timer.parent()
            if isinstance(editor, (QTextEdit, StudyScriptEditor)):
                highlight_python_source(editor)

    def _discard_changes(self, names: list[str]) -> bool:
        return not names or ask_confirmation(
            self,
            severity=AlertSeverity.WARNING,
            title="Discard unsaved changes?",
            message="Unsaved changes in " + " and ".join(names) + " will be lost.",
            confirm_text="Discard",
            cancel_text="Keep editing",
            destructive=True,
        )

    def reject(self) -> None:
        if self._busy:
            return
        dirty = []
        if _editor_document(self._study_editor).isModified():
            dirty.append("Current study")
        if self._opened_path and _editor_document(self._file_editor).isModified():
            dirty.append(self._opened_path.name)
        if self._discard_changes(dirty):
            super().reject()

    def closeEvent(self, event: QCloseEvent | None) -> None:  # noqa: N802
        if event is None:
            return
        if self._busy:
            event.ignore()
        else:
            super().closeEvent(event)

    def _open_script(self) -> None:
        picker = QFileDialog(self, "Open Python script")
        picker.setFileMode(QFileDialog.FileMode.ExistingFile)
        picker.setNameFilter("Python scripts (*.py)")
        selected = _choose_file(picker)
        if not selected:
            return
        path = Path(selected)

        try:
            source = _read_python_source(path)
        except (OSError, ValueError) as error:
            message = (
                str(error)
                if isinstance(error, ValueError)
                else (
                    "The file could not be read. Check that it exists and is readable."
                )
            )
            self.open_error.setText(message)
            self.open_error.show()
            return

        if (
            self._opened_path
            and _editor_document(self._file_editor).isModified()
            and not self._discard_changes([self._opened_path.name])
        ):
            return
        expand = self.preview.isHidden()
        self._opened_path = path.absolute()
        self._file_highlight.stop()
        with QSignalBlocker(self._file_editor):
            self._file_editor.setPlainText(source)
        highlight_python_source(self._file_editor)
        if self.source_tabs.count() == 1:
            self.source_tabs.addTab("")
            self.study_heading.hide()
            self.source_tabs.show()
        if self.source_tabs.currentIndex() == 1:
            self._show_source(1)
        else:
            self.source_tabs.setCurrentIndex(1)
        if expand:
            self.resize(self.width(), max(400, self.height()))

    def _show_source(self, index: int) -> None:
        opened = index == 1
        self._study_editor.setVisible(
            not opened
            and (
                not self._blocker or not _editor_document(self._study_editor).isEmpty()
            )
        )
        self._file_editor.setVisible(opened)
        self.open_error.hide()
        self._show_status("" if opened else self._blocker)
        self._sync_actions()

    def _show_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.status_label.setVisible(bool(message))

    def _sync_actions(self) -> None:
        study_dirty = _editor_document(self._study_editor).isModified()
        study_name = "Current study" + (" *" if study_dirty else "")
        self.study_heading.setText(study_name)
        self.source_tabs.setTabText(0, study_name)
        opened = self.source_tabs.currentIndex() == 1
        title = "Python script" + (" *" if study_dirty else "")
        if self._opened_path:
            name = self._opened_path.name + (
                " *" if _editor_document(self._file_editor).isModified() else ""
            )
            self.source_tabs.setTabText(1, name.replace("&", "&&"))
            self.source_tabs.setTabToolTip(1, str(self._opened_path))
            if opened:
                title = f"{name} — Python script"
        self.setWindowTitle(title)
        available = not self._busy and (opened or not self._blocker)
        self.export_button.setText(
            "Save As…" if opened or study_dirty or self._study_saved_path else "Export…"
        )
        self.export_button.setEnabled(available)
        self.run_button.setEnabled(
            available and not _editor_document(self.preview).isEmpty()
        )

    def _request_run(self) -> None:
        if not self.run_button.isEnabled():
            return
        opened = self.source_tabs.currentIndex() == 1
        other = self._study_editor if opened else self._file_editor
        if _editor_document(other).isModified():
            name = "Current study" if opened else str(self._opened_path)
            if not ask_confirmation(
                self,
                severity=AlertSeverity.WARNING,
                title="Run with an unsaved draft?",
                message=(
                    "A successful run will close the editor and discard the unsaved "
                    f"changes in {name}."
                ),
                confirm_text="Run and discard",
                cancel_text="Keep editing",
                destructive=True,
            ):
                return
        filename = str(self._opened_path) if opened else "<XBrainLab script>"
        self.run_requested.emit(script_text(_editor_document(self.preview)), filename)

    def _show_running_hint(self) -> None:
        self.run_button.setText("Running…")

    def set_run_busy(self, busy: bool) -> None:
        """Hold the two documents and the dialog open until the run completes."""
        self._busy = busy
        for editor in (self._study_editor, self._file_editor):
            editor.setReadOnly(busy)
        self.open_button.setEnabled(not busy)
        self.source_tabs.setEnabled(not busy)
        self._close_button.setEnabled(not busy)
        if busy:
            self.open_error.hide()
            self._running_hint.start()
        else:
            self._running_hint.stop()
            self.run_button.setText("Run")
            self._show_status(
                self._blocker if self.source_tabs.currentIndex() == 0 else ""
            )
        self._sync_actions()

    def show_run_error(self, message: str, line: int | None = None) -> None:
        """Keep the failed draft open and reveal its reported source line."""
        self.set_run_busy(False)
        # User code may raise an exception with arbitrary-sized text.
        excerpt = "\n".join(message[:600].splitlines()[:4])
        message = excerpt + ("…" if len(excerpt) < len(message) else "")
        if line is not None and line > 0:
            message = f"Line {line} · {message}"
            if self.preview is self._study_editor:
                self._study_editor.reveal_line(line - 1)
            block = _editor_document(self.preview).findBlockByNumber(line - 1)
            if block.isValid():
                cursor = QTextCursor(block)
                cursor.movePosition(
                    QTextCursor.MoveOperation.EndOfBlock,
                    QTextCursor.MoveMode.KeepAnchor,
                )
                self.preview.setTextCursor(cursor)
                self.preview.ensureCursorVisible()
                self.preview.setFocus()
        self.open_error.setText(message)
        self.open_error.show()

    def _save_as(self) -> None:
        opened = self.source_tabs.currentIndex() == 1
        suggested = self._opened_path if opened else self._study_saved_path
        picker = QFileDialog(self, "Save Python script")
        picker.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        picker.setNameFilter("Python scripts (*.py)")
        picker.setDefaultSuffix("py")
        picker.selectFile(str(suggested) if suggested else "study.py")
        destination = _choose_file(picker)
        if not destination:
            return

        source = script_text(_editor_document(self.preview))
        try:
            data = source.encode(_python_encoding(source.encode("utf-8")))
        except ValueError:
            self.open_error.setText(
                "Could not encode the script. Check its source encoding and try again."
            )
            self.open_error.show()
            return
        file = QSaveFile(destination)
        if (
            file.open(QIODevice.OpenModeFlag.WriteOnly)
            and file.write(data) == len(data)
            and file.commit()
        ):
            saved = Path(destination).absolute()
            if opened:
                self._opened_path = saved
            else:
                self._study_saved_path = saved
            _editor_document(self.preview).setModified(False)
            self._sync_actions()
            self.open_error.hide()
            message = f"Saved {saved.name}."
        else:
            message = (
                "Could not save the script. Choose a writable folder and try again."
            )
        self.status_label.setText(message)
        self.status_label.show()
