from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QPoint, QRect, Qt, QThreadPool, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from pytestqt.exceptions import TimeoutError as QtBotTimeoutError

from tests.integration.data_interpretation_support import execute_ok
from tests.integration.ui.modal_helpers import visible_modal_dialog
from XBrainLab.backend.application import (
    PreviewInterpretationCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui.application_capabilities import application_ui_runtime
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.dialogs.dataset.bids_subject_selection_dialog import (
    BidsSubjectSelectionDialog,
)
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)
from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (
    EegSourceChooserDialog,
)
from XBrainLab.ui.panels.dataset.panel import DatasetPanel

STEP_TITLES = (
    "Choose EEG Data",
    "Load Labels",
    "Review Metadata",
    "Match Labels",
    "Review and Import",
)


def install_file_chooser(
    monkeypatch: pytest.MonkeyPatch, eeg: Path, *, label: Path | None = None
) -> list[str]:
    calls: list[str] = []

    def choose_files(
        _parent: QWidget,
        title: str,
        _directory: str,
        _filter_text: str,
        **_kwargs: Any,
    ) -> tuple[list[str], str]:
        calls.append(title)
        if title == "Choose EEG files":
            return [str(eeg)], ""
        if title == "Load label file" and label is not None:
            return [str(label)], ""
        raise AssertionError(f"Unexpected file chooser: {title}")

    monkeypatch.setattr(QFileDialog, "getOpenFileNames", staticmethod(choose_files))
    return calls


def visible_step_text(dialog: DataInterpretationPreviewDialog) -> str:
    current = dialog.step_stack.currentWidget()
    assert current is not None
    return "\n".join(
        label.text()
        for label in current.findChildren(QLabel)
        if label.isVisibleTo(current) and label.text().strip()
    )


class RefreshProbe:
    def update_panel(self) -> None:
        pass

    def mark_refresh_dirty(self) -> None:
        pass


class DatasetHost(QWidget):
    def __init__(self, study: Study) -> None:
        super().__init__()
        self.study = study
        self.stack = QStackedWidget(self)
        self.dataset_panel: DatasetPanel | None = None
        self.preprocess_panel = RefreshProbe()
        self.training_panel = RefreshProbe()
        self.evaluation_panel = RefreshProbe()
        self.visualization_panel = RefreshProbe()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.stack)


def build_dataset_panel(qtbot: Any) -> tuple[DatasetHost, DatasetPanel, Any]:
    host = DatasetHost(Study())
    qtbot.addWidget(host)
    panel = DatasetPanel(parent=host)
    host.dataset_panel = panel
    host.stack.addWidget(panel)
    host.resize(1180, 760)
    host.show()
    panel.update_panel()
    qtbot.wait(0)
    runtime = application_ui_runtime(panel)
    assert runtime is not None
    return host, panel, runtime


def select_combo_data(combo: QComboBox, value: str) -> None:
    index = combo.findData(value)
    if index < 0:
        raise AssertionError(f"{combo.objectName()} does not offer {value!r}.")
    combo.setFocus()
    QTest.mouseClick(combo, Qt.MouseButton.LeftButton)
    QTest.keyClick(combo, Qt.Key.Key_Home)
    for _ in range(index):
        QTest.keyClick(combo, Qt.Key.Key_Down)
    QTest.keyClick(combo, Qt.Key.Key_Return)
    combo.hidePopup()
    QApplication.processEvents()
    if combo.currentData() != value:
        raise AssertionError(
            f"{combo.objectName()} selected {combo.currentData()!r}, expected {value!r}."
        )


def replace_line_edit_text(editor: QLineEdit, value: str) -> None:
    QTest.mouseClick(editor, Qt.MouseButton.LeftButton)
    QTest.keyClick(editor, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClicks(editor, value)


def decision_value_text(label: QLabel) -> str:
    return str(label.accessibleName() or label.text())


def capture_teacher_ui(
    dialog: DataInterpretationPreviewDialog,
    filename: str,
    *,
    widget: QWidget | None = None,
) -> None:
    """Capture an entire visible teaching surface when artifacts are requested."""
    raw_output_dir = os.environ.get("XBRAINLAB_TEACHER_UI_ARTIFACT_DIR", "").strip()
    if not raw_output_dir:
        return
    output_dir = Path(raw_output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    QApplication.processEvents()
    if widget is None:
        pixmap = dialog.grab()
    else:
        target_rect = QRect(widget.mapTo(dialog, QPoint(0, 0)), widget.size())
        if not dialog.rect().contains(target_rect):
            raise AssertionError(
                f"UI artifact target is not fully visible in the dialog: {filename}"
            )
        pixmap = dialog.grab(target_rect)
    output_path = output_dir / filename
    if pixmap.isNull() or not pixmap.save(str(output_path), "PNG"):
        raise AssertionError(f"Failed to capture current UI artifact: {output_path}")


def complete_required_metadata(dialog: DataInterpretationPreviewDialog) -> None:
    for index in range(dialog.file_tree.topLevelItemCount()):
        item = dialog.file_tree.topLevelItem(index)
        if item is None:
            continue
        if not item.text(1).strip():
            item.setText(1, f"subject-{index + 1:02d}")
        if not item.text(3).strip():
            item.setText(3, "rest")
    missing = dialog.file_tree.has_missing_subject()
    if missing:
        raise AssertionError(f"Required metadata remains incomplete: {missing!r}")


def complete_bbci_internal_event_choices(
    dialog: DataInterpretationPreviewDialog,
) -> None:
    def move_event(code: str, action: str) -> None:
        button = next(
            (
                candidate
                for candidate in dialog.findChildren(QPushButton)
                if candidate.objectName() == "DataImportInlineAction"
                and candidate.property("event_code") == code
                and candidate.text() == action
            ),
            None,
        )
        if button is None:
            raise AssertionError(f"Missing {action!r} control for GDF {code}.")
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

    for code in ("768", "781", "785"):
        move_event(code, "Exclude from training")
    for code in ("769", "770"):
        move_event(code, "Use for training")
    table = dialog.findChild(QFrame, "DataImportInternalLabelsTable")
    if table is None:
        raise AssertionError("BBCI training-label table is not visible.")
    selectors = [item for item in table.findChildren(QComboBox) if item.isEditable()]
    if len(selectors) != 2:
        raise AssertionError(
            f"Expected two visible BBCI class-name controls, found {len(selectors)}."
        )
    for selector, class_name in zip(
        selectors, ("left hand", "right hand"), strict=True
    ):
        dialog.scroll_area.ensureWidgetVisible(selector)
        index = selector.findData(class_name)
        if index < 0:
            raise AssertionError(f"BBCI class selector does not offer {class_name!r}.")
        selector.showPopup()
        view = selector.view()
        if not QTest.qWaitForWindowExposed(view.window(), 1_000):
            raise AssertionError("BBCI class dropdown did not become visible.")
        model_index = selector.model().index(index, 0)
        view.scrollTo(model_index)
        QApplication.processEvents()
        QTest.mouseClick(
            view.viewport(),
            Qt.MouseButton.LeftButton,
            pos=view.visualRect(model_index).center(),
        )
        if selector.currentData() != class_name:
            raise AssertionError(f"BBCI class selector did not retain {class_name!r}.")
    QApplication.processEvents()
    if not dialog.next_button.isEnabled():
        raise AssertionError("Complete BBCI Match Labels did not enable Next.")


def choose_eeg_source(modal: EegSourceChooserDialog, source: str) -> None:
    assert source in {"folder", "files"}
    picker = (
        modal.choose_folder_button if source == "folder" else modal.choose_files_button
    )
    QTest.mouseClick(picker, Qt.MouseButton.LeftButton)
    button = modal.button_box.button(QDialogButtonBox.StandardButton.Ok)
    assert button is not None and button.isEnabled(), (
        "Import Data lost the selected EEG source"
    )
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def continue_bids_subjects(modal: BidsSubjectSelectionDialog, trace: list[str]) -> None:
    selected = modal.get_result()
    assert selected, "BIDS subject selection has no default subject"
    button = modal.continue_button
    assert button is not None and button.isEnabled(), (
        "BIDS subject selection cannot continue"
    )
    trace.append("select BIDS subjects: " + ", ".join(selected))
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def confirm_dataset_resources(modal: QMessageBox, trace: list[str]) -> None:
    yes = modal.button(QMessageBox.StandardButton.Yes)
    if modal.windowTitle() != "Dataset Resource Check" or yes is None:
        raise AssertionError(
            f"Unexpected message box: {modal.windowTitle()}: {modal.text()}"
        )
    trace.append("confirm resource check")
    QTest.mouseClick(yes, Qt.MouseButton.LeftButton)


@dataclass
class SuggestedLabelWizardDriver:
    """Accept visible file defaults. Unexpected prompts must fail the test."""

    modal_getter: Any
    timer: QTimer = field(default_factory=QTimer)
    phase: int = 0
    errors: list[str] = field(default_factory=list)
    unexpected_messages: list[str] = field(default_factory=list)

    def start(self) -> None:
        self.timer.timeout.connect(self._poll)
        self.timer.start(5)

    def stop(self) -> None:
        self.timer.stop()

    def _fail(self, message: str, modal: QWidget | None) -> None:
        self.errors.append(message)
        self.stop()
        if isinstance(modal, QDialog):
            modal.reject()

    def _poll(self) -> None:
        modal = self.modal_getter()
        try:
            if isinstance(modal, EegSourceChooserDialog):
                choose_eeg_source(modal, "files")
                return
            if isinstance(modal, QMessageBox):
                self.unexpected_messages.append(
                    f"{modal.windowTitle()}: {modal.text()}"
                )
                self._fail(self.unexpected_messages[-1], modal)
                return
            if not isinstance(modal, DataInterpretationPreviewDialog):
                return
            if self.phase < 4:
                if modal.step_stack.currentIndex() != self.phase:
                    return
                if self.phase == 2:
                    for row in range(modal.file_tree.topLevelItemCount()):
                        item = modal.file_tree.topLevelItem(row)
                        if item is not None:
                            item.setText(1, item.text(0).rsplit(".", 1)[0])
                if not modal.next_button.isEnabled():
                    self._fail(
                        f"Next is disabled at {modal._step_titles[self.phase]}", modal
                    )
                    return
                self.phase += 1
                QTest.mouseClick(modal.next_button, Qt.MouseButton.LeftButton)
                return
            if modal.step_stack.currentIndex() != 4:
                return
            if not modal.apply_button.isEnabled():
                self._fail(
                    "Confirm and Import is disabled for suggested defaults: "
                    f"submission={modal._review_render().submission!r}; "
                    f"choices={modal.get_result().get('choices')!r}; "
                    f"placement={modal._review_label_placement_text()!r}",
                    modal,
                )
                return
            self.phase = 5
            QTest.mouseClick(modal.apply_button, Qt.MouseButton.LeftButton)
        except Exception as exc:
            self._fail(f"{type(exc).__name__}: {exc}", modal)


def complete_event_values(
    dialog: DataInterpretationPreviewDialog,
    decisions: dict[str, tuple[str, str, str]],
    *,
    ordered: bool = False,
    scroll_to_use: bool = False,
) -> None:
    """Exercise one visible role, use and class editor for each expected raw value."""
    editor = dialog.event_value_editor
    assert editor is not None and editor.isVisibleTo(dialog)
    values = [
        decision_value_text(label)
        for label in editor.findChildren(QLabel, "DataImportValueDecisionValue")
    ]
    if ordered:
        assert values == list(decisions)
    else:
        assert sorted(values) == sorted(decisions)

    roles = editor.findChildren(QComboBox, "EventValueRoleSelector")
    uses = editor.findChildren(QComboBox, "EventValueUseSelector")
    names = editor.findChildren(QLineEdit, "EventValueClassNameEditor")
    assert len(roles) == len(uses) == len(names) == len(values)
    for code, role_box, use_box, name_edit in zip(
        values, roles, uses, names, strict=True
    ):
        role, use, name = decisions[code]
        dialog.scroll_area.ensureWidgetVisible(use_box if scroll_to_use else role_box)
        select_combo_data(role_box, role)
        select_combo_data(use_box, use)
        if name:
            replace_line_edit_text(name_edit, name)
    assert editor.is_complete(), editor.unresolved_values()


def complete_openneuro_event_values(dialog: DataInterpretationPreviewDialog) -> None:
    if dialog.label_source_mode_combo.currentData() != "loaded_label_files":
        select_combo_data(dialog.label_source_mode_combo, "loaded_label_files")
    editor = dialog.event_value_editor
    if editor is None or not editor.isVisibleTo(dialog):
        raise AssertionError("OpenNeuro Match Labels did not expose value decisions.")
    expected = {
        "ignore",
        "noise",
        "noise_with_reponse",
        "oddball",
        "oddball_with_reponse",
        "response",
        "standard",
        "standard_with_reponse",
    }
    if set(editor.unresolved_values()) != expected:
        raise AssertionError(
            "OpenNeuro value preview did not refresh to the selected `value` "
            f"column: {editor.unresolved_values()!r}"
        )
    decisions = {
        raw_value: (
            ("response", "ignore", "")
            if raw_value == "response"
            else ("system", "ignore", "")
            if raw_value == "ignore"
            else ("stimulus", "class", raw_value.replace("_with_reponse", ""))
        )
        for raw_value in expected
    }
    complete_event_values(dialog, decisions)
    capture_teacher_ui(dialog, "openneuro-match-labels-dialog.png")
    value_table = editor.findChild(QFrame, "DataImportValueDecisionTable")
    if value_table is None:
        raise AssertionError("OpenNeuro event-value table is unavailable.")
    capture_teacher_ui(
        dialog,
        "openneuro-event-value-controls.png",
        widget=value_table,
    )


def fail_with_runtime_state(
    driver: Any,
    panel: DatasetPanel,
    reason: str,
) -> None:
    modal = visible_modal_dialog()
    modal_name = type(modal).__name__ if modal is not None else "None"
    step_index = (
        modal.step_stack.currentIndex()
        if isinstance(modal, DataInterpretationPreviewDialog)
        else None
    )
    thread_pool = QThreadPool.globalInstance()
    active_threads = thread_pool.activeThreadCount() if thread_pool is not None else -1
    pytest.fail(
        f"{reason}: phase={driver.phase}, trace={getattr(driver, 'trace', [])!r}, "
        f"errors={driver.errors!r}, active_modal={modal_name}, "
        f"step_index={step_index}, dialogs={len(getattr(driver, 'dialogs', []))}, "
        f"max_threads={thread_pool.maxThreadCount() if thread_pool else -1}, "
        f"active_commands={application_command_registry().active_count(panel)}, "
        f"active_threads={active_threads}."
    )


def wait_for_import_publication(
    qtbot, driver, runtime, panel, *, timeout=45000, expected_rows=1
):
    try:
        qtbot.waitUntil(
            lambda: bool(driver.errors)
            or runtime.get_view_publication().state.interpretation.has_applied_interpretation,
            timeout=timeout,
        )
    except QtBotTimeoutError:
        fail_with_runtime_state(driver, panel, "apply timed out")
    finally:
        driver.timer.stop()
    assert driver.errors == []
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0, timeout=10000
    )
    # Rendering is queued separately from command completion.
    qtbot.waitUntil(lambda: panel.table.rowCount() == expected_rows, timeout=5000)


def open_review_dialog(
    qtbot,
    service,
    scan,
    *,
    choices=None,
    size=(1220, 920),
    initial_step=None,
    validate_candidate=False,
    expected_decision=None,
):
    preview = execute_ok(service, PreviewInterpretationCommand(choices=choices or {}))
    validation = execute_ok(
        service,
        ValidateInterpretationCommand(
            candidate_id=preview.diagnostics["candidate"]["candidate_id"]
            if validate_candidate
            else None
        ),
    )
    decision = validation.diagnostics["validation_decision"]
    if expected_decision is not None:
        assert decision["decision"] == expected_decision
    dialog = DataInterpretationPreviewDialog(
        parent=None,
        scan_result=scan,
        preview=preview.diagnostics["preview"],
        validation_decision=decision,
        choices=choices,
        initial_step=initial_step,
    )
    qtbot.addWidget(dialog)
    if size:
        dialog.resize(*size)
    dialog.show()
    return dialog
