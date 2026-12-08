"""Bounded real-fixture acceptance for the user-facing Data Import wizard."""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any

import mne
import numpy as np
import pytest
from PyQt6.QtCore import Qt, QThreadPool, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QWidget,
)
from pytestqt.exceptions import TimeoutError as QtBotTimeoutError

from scripts.validation.fetch_public_eeg_fixtures import (
    FIXTURE_GROUPS,
    fixture_file_is_valid,
    resolve_public_fixture_dir,
)
from tests.integration.ui.data_import_wizard_harness import (
    DatasetHost as _DatasetHost,
)
from tests.integration.ui.data_import_wizard_harness import (
    P300BidsWizardDriver,
    capture_teacher_ui,
)
from tests.integration.ui.data_import_wizard_harness import (
    build_dataset_panel as _shared_build_dataset_panel,
)
from tests.integration.ui.data_import_wizard_harness import (
    complete_bbci_internal_event_choices as _complete_bbci_internal_event_choices,
)
from tests.integration.ui.data_import_wizard_harness import (
    complete_required_metadata as _complete_required_metadata,
)
from tests.integration.ui.data_import_wizard_harness import (
    decision_value_text as _decision_value_text,
)
from tests.integration.ui.data_import_wizard_harness import (
    replace_line_edit_text as _replace_line_edit_text,
)
from tests.integration.ui.data_import_wizard_harness import (
    select_combo_data as _select_combo_data,
)
from tests.integration.ui.modal_helpers import visible_modal_dialog
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CreateEpochCommand,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
    data_interpretation_service,
    get_application_service,
)
from XBrainLab.backend.application.owned_work import OwnedWorkPhase
from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.load_data import scan as data_interpretation_scan
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.dialogs.dataset.bids_subject_selection_dialog import (
    BidsSubjectSelectionDialog,
)
from XBrainLab.ui.dialogs.dataset.data_interpretation_loading_dialog import (
    DataInterpretationLoadingDialog,
)
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)
from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (
    EegSourceChooserDialog,
)
from XBrainLab.ui.panels.dataset.panel import DatasetPanel

TEST_DATA_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "data"
PUBLIC_ROOT = resolve_public_fixture_dir()
PHYSIONET_REST_EDF = PUBLIC_ROOT / "physionet-eegmmidb-S008R01.edf"
PHYSIONET_MOTOR_EDF = PUBLIC_ROOT / "physionet-eegmmidb-S008R04.edf"
BBCI_GDF = PUBLIC_ROOT / "bbci-competition-iii-O3VR.gdf"
SCCN_EEGLAB_SET = PUBLIC_ROOT / "sccn-eeglab_data.set"
MNE_CNT = PUBLIC_ROOT / "scan41_short.cnt"
MNE_BRAINVISION = PUBLIC_ROOT / "test_NO.vhdr"
CHBMIT_ROOT = PUBLIC_ROOT / "chbmit-chb01"
CHBMIT_EDF = CHBMIT_ROOT / "chb01_03.edf"
SLEEP_EDFX_ROOT = PUBLIC_ROOT / "sleep-edfx-st7011"
SLEEP_EDFX_PSG = SLEEP_EDFX_ROOT / "ST7011J0-PSG.edf"
OPENNEURO_P300_ROOT = PUBLIC_ROOT / "openneuro-ds003061-p300"
PUBLIC_BIDS_ROOT = PUBLIC_ROOT / "mne-bids-tiny-eeg"
PUBLIC_BIDS_EEG = (
    PUBLIC_BIDS_ROOT
    / "sub-01"
    / "ses-eeg"
    / "eeg"
    / "sub-01_ses-eeg_task-rest_eeg.vhdr"
)
PUBLIC_BIDS_EVENTS = PUBLIC_BIDS_EEG.with_name("sub-01_ses-eeg_task-rest_events.tsv")
STEP_TITLES = (
    "Choose EEG Data",
    "Load Labels",
    "Review Metadata",
    "Match Labels",
    "Review and Import",
)
QTEST: Any = QTest
REQUIRE_REAL_FIXTURES = (
    os.environ.get("XBRAINLAB_REQUIRE_REAL_FIXTURES", "").strip() == "1"
)

pytestmark = [
    pytest.mark.optional_public_fixture,
    pytest.mark.usefixtures("allow_real_modals"),
]


@dataclass(frozen=True)
class _PublicFileAcceptanceCase:
    fixture_group: str
    source: Path
    expected_event_total: int
    expected_unique_events: tuple[str, ...]
    expected_table_summary: str


@dataclass(frozen=True)
class _PublicFolderAcceptanceCase:
    fixture_group: str
    source: Path
    expected_eeg: Path


PUBLIC_FILE_ACCEPTANCE_CASES = (
    _PublicFileAcceptanceCase(
        "physionet-edf-rest",
        PHYSIONET_REST_EDF,
        1,
        ("T0",),
        "Events (1)",
    ),
    _PublicFileAcceptanceCase(
        "physionet-edf-motor",
        PHYSIONET_MOTOR_EDF,
        30,
        ("T0", "T1", "T2"),
        "Events (30)",
    ),
    _PublicFileAcceptanceCase(
        "bbci-gdf",
        BBCI_GDF,
        2_560,
        ("768", "769", "770", "781", "783", "785"),
        "Events (2560)",
    ),
    _PublicFileAcceptanceCase(
        "sccn-eeglab",
        SCCN_EEGLAB_SET,
        154,
        ("rt", "square"),
        "Events (154)",
    ),
    _PublicFileAcceptanceCase(
        "mne-testing-cnt",
        MNE_CNT,
        6,
        ("0", "109", "7"),
        "Events (6)",
    ),
    _PublicFileAcceptanceCase(
        "mne-testing-brainvision",
        MNE_BRAINVISION,
        0,
        (),
        "No events",
    ),
)

PUBLIC_FOLDER_ACCEPTANCE_CASES = (
    _PublicFolderAcceptanceCase(
        "chbmit-chb01",
        CHBMIT_ROOT,
        CHBMIT_EDF,
    ),
    _PublicFolderAcceptanceCase(
        "sleep-edfx-st7011",
        SLEEP_EDFX_ROOT,
        SLEEP_EDFX_PSG,
    ),
)


@dataclass
class _WizardDriver:
    timer: QTimer
    source_picker: str = "files"
    skip_labels: bool = False
    restore_labels: bool = False
    resolve_bids_values: bool = False
    resolve_openneuro_trial_types: bool = False
    resolve_bbci_internal_events: bool = False
    resolve_bids_internal_events: bool = False
    resolve_physionet_internal_events: bool = False
    revise_physionet_review: bool = False
    revised_physionet_review: bool = False
    expect_blocked: bool = False
    awaiting_label_field_refresh: bool = False
    dialog_count: int = 0
    phase: int = 0
    dialog: DataInterpretationPreviewDialog | None = None
    trace: list[str] = field(default_factory=list)
    blocked_reasons: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    heartbeat_count: int = 0
    last_heartbeat_at: float = field(default_factory=time.monotonic)
    max_heartbeat_gap_seconds: float = 0.0
    last_surface_key: tuple[int, int] | None = None
    last_heartbeat_context: str = "driver startup"
    max_heartbeat_gap_context: str = ""
    last_progress_at: float = field(default_factory=time.monotonic)
    last_progress_key: tuple[object, ...] | None = None
    bbci_review_decisions: list[str] = field(default_factory=list)
    bbci_fresh_action_items: list[tuple[str, str, str]] = field(default_factory=list)
    bbci_pre_confirm_state: tuple[int, bool] | None = None
    fresh_review_count: int = 0
    fresh_review_decisions: list[str] = field(default_factory=list)
    fresh_review_action_items: list[tuple[str, str, str]] = field(default_factory=list)
    fresh_pre_confirm_state: tuple[int, bool] | None = None
    runtime: Any | None = None


def _require_manifest_group(group_name: str) -> None:
    group = next(
        (item for item in FIXTURE_GROUPS if item["name"] == group_name),
        None,
    )
    assert group is not None, f"Public fixture manifest group is missing: {group_name}"
    missing = [
        item["filename"]
        for item in group["files"]
        if not (PUBLIC_ROOT / item["filename"]).exists()
    ]
    if missing:
        present = [
            item["filename"]
            for item in group["files"]
            if (PUBLIC_ROOT / item["filename"]).exists()
        ]
        if present:
            pytest.fail(
                f"Public fixture group {group_name} is partially installed. "
                f"Present: {present}; missing: {missing}."
            )
        message = (
            f"Public fixture group {group_name} is not downloaded: {', '.join(missing)}"
        )
        if REQUIRE_REAL_FIXTURES:
            pytest.fail(message)
        pytest.skip(message)
    invalid = [
        item["filename"]
        for item in group["files"]
        if not fixture_file_is_valid(
            PUBLIC_ROOT / item["filename"],
            item["sha256"],
            item["size_bytes"],
        )
    ]
    assert invalid == [], (
        f"Public fixture group {group_name} failed size/hash validation: {invalid}"
    )


def _build_dataset_panel(qtbot: Any) -> tuple[_DatasetHost, DatasetPanel, Any]:
    return _shared_build_dataset_panel(qtbot)


def _complete_bids_event_values(dialog: DataInterpretationPreviewDialog) -> None:
    if dialog.label_source_mode_combo.currentData() != "loaded_label_files":
        _select_combo_data(dialog.label_source_mode_combo, "loaded_label_files")

    editor = dialog.event_value_editor
    if editor is None or not editor.isVisibleTo(dialog):
        raise AssertionError("BIDS Match Labels did not expose event-value decisions.")
    values = [
        _decision_value_text(label)
        for label in editor.findChildren(QLabel)
        if label.objectName() == "DataImportValueDecisionValue"
    ]
    role_selectors = editor.findChildren(QComboBox, "EventValueRoleSelector")
    use_selectors = editor.findChildren(QComboBox, "EventValueUseSelector")
    class_editors = editor.findChildren(QLineEdit, "EventValueClassNameEditor")
    if not (
        values == ["show_stimulus", "start_experiment"]
        and len(role_selectors) == len(use_selectors) == len(class_editors) == 2
    ):
        raise AssertionError(
            "Unexpected BIDS event-value controls: "
            f"values={values!r}, roles={len(role_selectors)}, "
            f"uses={len(use_selectors)}, classes={len(class_editors)}."
        )

    decisions = {
        "show_stimulus": ("stimulus", "class", "show stimulus"),
        "start_experiment": ("system", "ignore", ""),
    }
    for raw_value, role_selector, use_selector, class_editor in zip(
        values,
        role_selectors,
        use_selectors,
        class_editors,
        strict=True,
    ):
        role, use, class_name = decisions[raw_value]
        dialog.scroll_area.ensureWidgetVisible(role_selector)
        _select_combo_data(role_selector, role)
        _select_combo_data(use_selector, use)
        if class_name:
            _replace_line_edit_text(class_editor, class_name)

    if not editor.is_complete():
        raise AssertionError(
            f"BIDS event-value decisions remain incomplete: {editor.unresolved_values()!r}"
        )


def _complete_openneuro_trial_types(
    dialog: DataInterpretationPreviewDialog,
) -> None:
    """Review the coarse BIDS trial_type field through visible controls."""
    if dialog.rule_label_field_combo.currentData() != "trial_type":
        raise AssertionError("OpenNeuro trial_type is not the selected label field.")
    editor = dialog.event_value_editor
    if editor is None or not editor.isVisibleTo(dialog):
        raise AssertionError("OpenNeuro trial_type decisions are not visible.")
    values = [
        _decision_value_text(label)
        for label in editor.findChildren(QLabel)
        if label.objectName() == "DataImportValueDecisionValue"
    ]
    role_selectors = editor.findChildren(QComboBox, "EventValueRoleSelector")
    use_selectors = editor.findChildren(QComboBox, "EventValueUseSelector")
    class_editors = editor.findChildren(QLineEdit, "EventValueClassNameEditor")
    if not (
        set(values) == {"response", "stimulus"}
        and len(values)
        == len(role_selectors)
        == len(use_selectors)
        == len(class_editors)
        == 2
    ):
        raise AssertionError(
            "Unexpected OpenNeuro trial_type controls: "
            f"values={values!r}, roles={len(role_selectors)}, "
            f"uses={len(use_selectors)}, classes={len(class_editors)}."
        )
    decisions = {
        "response": ("response", "ignore", ""),
        "stimulus": ("stimulus", "class", "stimulus"),
    }
    for raw_value, role_selector, use_selector, class_editor in zip(
        values,
        role_selectors,
        use_selectors,
        class_editors,
        strict=True,
    ):
        role, use, class_name = decisions[raw_value]
        dialog.scroll_area.ensureWidgetVisible(use_selector)
        _select_combo_data(role_selector, role)
        _select_combo_data(use_selector, use)
        if class_name:
            _replace_line_edit_text(class_editor, class_name)
    if not editor.is_complete():
        raise AssertionError(
            "OpenNeuro trial_type decisions remain incomplete: "
            f"{editor.unresolved_values()!r}"
        )


def _visible_step_text(dialog: DataInterpretationPreviewDialog) -> str:
    current = dialog.step_stack.currentWidget()
    if current is None:
        return ""
    return "\n".join(
        label.text()
        for label in current.findChildren(QLabel)
        if label.isVisibleTo(current) and label.text().strip()
    )


def _assert_step_surface(
    dialog: DataInterpretationPreviewDialog,
    expected_index: int,
) -> None:
    expected_title = STEP_TITLES[expected_index]
    if dialog.step_stack.currentIndex() != expected_index:
        raise AssertionError(
            f"Expected step {expected_index}, found {dialog.step_stack.currentIndex()}."
        )
    if dialog._step_titles[expected_index] != expected_title:
        raise AssertionError(
            f"Expected step title {expected_title!r}, "
            f"found {dialog._step_titles[expected_index]!r}."
        )
    if not _visible_step_text(dialog).strip():
        raise AssertionError(f"{expected_title} rendered no visible step text.")
    if not dialog.cancel_button.isVisibleTo(dialog):
        raise AssertionError(f"{expected_title} did not expose Cancel.")
    if expected_index == len(STEP_TITLES) - 1:
        if not dialog.apply_button.isVisibleTo(dialog):
            raise AssertionError("Review and Import did not expose Confirm and Import.")
    elif not dialog.next_button.isVisibleTo(dialog):
        raise AssertionError(f"{expected_title} did not expose Next.")


def _start_wizard_driver(
    *,
    source_picker: str = "files",
    skip_labels: bool = False,
    restore_labels: bool = False,
    resolve_bids_values: bool = False,
    resolve_openneuro_trial_types: bool = False,
    resolve_bbci_internal_events: bool = False,
    resolve_bids_internal_events: bool = False,
    resolve_physionet_internal_events: bool = False,
    revise_physionet_review: bool = False,
    expect_blocked: bool = False,
    runtime: Any | None = None,
) -> _WizardDriver:
    driver = _WizardDriver(
        timer=QTimer(),
        source_picker=source_picker,
        skip_labels=skip_labels,
        restore_labels=restore_labels,
        resolve_bids_values=resolve_bids_values,
        resolve_openneuro_trial_types=resolve_openneuro_trial_types,
        resolve_bbci_internal_events=resolve_bbci_internal_events,
        resolve_bids_internal_events=resolve_bids_internal_events,
        resolve_physionet_internal_events=resolve_physionet_internal_events,
        revise_physionet_review=revise_physionet_review,
        expect_blocked=expect_blocked,
        runtime=runtime,
    )
    # Human-scale actions must leave one event-loop turn for combo popups,
    # geometry refreshes, and asynchronous command delivery to settle.
    driver.timer.setInterval(25)

    def _fail(message: str, modal: QWidget | None) -> None:
        driver.errors.append(message)
        driver.timer.stop()
        if isinstance(modal, QDialog):
            modal.reject()

    def _poll() -> None:
        heartbeat_at = time.monotonic()
        heartbeat_gap = heartbeat_at - driver.last_heartbeat_at
        if heartbeat_gap > driver.max_heartbeat_gap_seconds:
            driver.max_heartbeat_gap_seconds = heartbeat_gap
            driver.max_heartbeat_gap_context = driver.last_heartbeat_context
        driver.last_heartbeat_at = heartbeat_at
        driver.heartbeat_count += 1
        modal = visible_modal_dialog()
        progress_key = (
            driver.phase,
            driver.dialog_count,
            driver.awaiting_label_field_refresh,
            type(modal).__name__ if modal is not None else "None",
        )
        if progress_key != driver.last_progress_key:
            driver.last_progress_key = progress_key
            driver.last_progress_at = heartbeat_at
        # Wizard interactions should advance promptly. Once Confirm and Import has
        # handed a real public dataset to the background Application command, the
        # outer workflow timeout owns the bounded wait because EEGLAB file reads do
        # not expose row-level progress events.
        stall_limit = 240.0 if driver.phase >= len(STEP_TITLES) else 60.0
        if (
            progress_key == driver.last_progress_key
            and heartbeat_at - driver.last_progress_at > stall_limit
        ):
            _fail(
                "Wizard driver made no visible progress for "
                f"{stall_limit:.0f} seconds: "
                f"phase={driver.phase}; dialog_count={driver.dialog_count}; "
                f"awaiting_refresh={driver.awaiting_label_field_refresh}; "
                f"modal={type(modal).__name__ if modal is not None else 'None'}; "
                f"trace={driver.trace!r}",
                modal,
            )
            return
        driver.last_heartbeat_context = (
            f"phase={driver.phase}; dialog_count={driver.dialog_count}; "
            f"modal={type(modal).__name__ if modal is not None else 'None'}; "
            f"last_trace={driver.trace[-1] if driver.trace else 'none'}; "
        )
        try:
            if isinstance(modal, EegSourceChooserDialog):
                picker = (
                    modal.choose_folder_button
                    if driver.source_picker == "folder"
                    else modal.choose_files_button
                )
                QTEST.mouseClick(picker, Qt.MouseButton.LeftButton)
                continue_button = modal.button_box.button(
                    QDialogButtonBox.StandardButton.Ok
                )
                if continue_button is None or not continue_button.isEnabled():
                    _fail("Import Data did not retain the selected source.", modal)
                    return
                QTEST.mouseClick(continue_button, Qt.MouseButton.LeftButton)
                return

            if isinstance(modal, BidsSubjectSelectionDialog):
                selected_subjects = modal.get_result()
                if not selected_subjects:
                    _fail("BIDS subject selection has no default subject.", modal)
                    return
                if (
                    modal.continue_button is None
                    or not modal.continue_button.isEnabled()
                ):
                    _fail("BIDS subject selection cannot continue.", modal)
                    return
                driver.trace.append(
                    "select BIDS subjects: " + ", ".join(selected_subjects)
                )
                QTEST.mouseClick(
                    modal.continue_button,
                    Qt.MouseButton.LeftButton,
                )
                return

            if isinstance(modal, QMessageBox):
                if modal.windowTitle() != "Dataset Resource Check":
                    _fail(
                        f"Unexpected message box: {modal.windowTitle()}: {modal.text()}",
                        modal,
                    )
                    return
                yes_button = modal.button(QMessageBox.StandardButton.Yes)
                if yes_button is None:
                    _fail("Dataset Resource Check did not expose Yes.", modal)
                    return
                driver.trace.append("confirm resource check")
                QTEST.mouseClick(yes_button, Qt.MouseButton.LeftButton)
                return

            if not isinstance(modal, DataInterpretationPreviewDialog):
                return
            if driver.dialog is None:
                driver.dialog = modal
                driver.dialog_count = 1
                if driver.resolve_bbci_internal_events:
                    driver.bbci_review_decisions.append(str(modal.decision))
            elif modal is not driver.dialog:
                if (
                    driver.resolve_openneuro_trial_types
                    or driver.resolve_bids_internal_events
                ) and (driver.phase == 3 and driver.awaiting_label_field_refresh):
                    driver.dialog = modal
                    driver.dialog_count += 1
                    driver.awaiting_label_field_refresh = False
                    driver.trace.append("label field preview refreshed")
                elif (
                    driver.phase in {len(STEP_TITLES) - 1, len(STEP_TITLES)}
                    and (
                        driver.fresh_review_count == 0
                        or (
                            driver.revised_physionet_review
                            and driver.fresh_review_count == 1
                        )
                    )
                    and not driver.expect_blocked
                    and modal.step_stack.currentIndex() == len(STEP_TITLES) - 1
                    and (
                        driver.dialog_count == 1
                        or (
                            driver.revised_physionet_review and driver.dialog_count == 2
                        )
                        or (
                            (
                                driver.resolve_openneuro_trial_types
                                or driver.resolve_bids_internal_events
                            )
                            and driver.dialog_count == 2
                            and not driver.awaiting_label_field_refresh
                        )
                    )
                ):
                    if driver.phase == len(STEP_TITLES):
                        assert driver.trace[-1] == "confirm and import"
                        driver.trace[-1] = "confirm changed review"
                        driver.phase = len(STEP_TITLES) - 1
                    driver.dialog = modal
                    driver.dialog_count += 1
                    driver.fresh_review_count += 1
                    driver.fresh_review_decisions.append(str(modal.decision))
                    fresh_contract = modal._validation_review
                    driver.fresh_review_action_items = [
                        (item.issue, item.severity, item.target_step)
                        for item in fresh_contract.action_items
                    ]
                    if driver.resolve_bbci_internal_events:
                        driver.bbci_review_decisions.append(str(modal.decision))
                        driver.bbci_fresh_action_items = list(
                            driver.fresh_review_action_items
                        )
                        driver.trace.append("fresh BBCI review")
                    elif (
                        driver.resolve_bids_values
                        or driver.resolve_openneuro_trial_types
                    ):
                        driver.trace.append("fresh BIDS review")
                    else:
                        driver.trace.append("fresh review")
                else:
                    _fail(
                        "The acceptance flow unexpectedly opened a second wizard: "
                        f"phase={driver.phase}; fresh_review_count="
                        f"{driver.fresh_review_count}; expect_blocked="
                        f"{driver.expect_blocked}; step="
                        f"{modal.step_stack.currentIndex()}; dialog_count="
                        f"{driver.dialog_count}.",
                        modal,
                    )
                    return

            if driver.phase >= len(STEP_TITLES):
                return
            _assert_step_surface(modal, driver.phase)
            surface_key = (driver.dialog_count, driver.phase)
            if driver.last_surface_key != surface_key:
                driver.trace.append(STEP_TITLES[driver.phase])
                driver.last_surface_key = surface_key

            if driver.phase == 0:
                driver.phase = 1
                QTEST.mouseClick(modal.next_button, Qt.MouseButton.LeftButton)
                return

            if driver.phase == 1:
                driver.phase = 2
                if driver.skip_labels or driver.restore_labels:
                    if not modal.skip_labels_btn.isVisibleTo(modal):
                        _fail(
                            "Load Labels did not expose Continue without labels.", modal
                        )
                        return
                    QTEST.mouseClick(
                        modal.skip_labels_btn,
                        Qt.MouseButton.LeftButton,
                    )
                    if not modal.get_result()["choices"].get("skip_labels"):
                        _fail(
                            "Continue without labels did not update wizard state.",
                            modal,
                        )
                        return
                    driver.trace.append("continue without labels")
                    if driver.restore_labels:
                        _assert_step_surface(modal, 2)
                        QTEST.mouseClick(modal.back_button, Qt.MouseButton.LeftButton)
                        _assert_step_surface(modal, 1)
                        assert modal.skip_labels_btn.text() == "Use labels"
                        QTEST.mouseClick(
                            modal.skip_labels_btn, Qt.MouseButton.LeftButton
                        )
                        _assert_step_surface(modal, 1)
                        assert not modal.get_result()["choices"].get("skip_labels")
                        driver.trace.append("restore labels")
                        QTEST.mouseClick(modal.next_button, Qt.MouseButton.LeftButton)
                else:
                    QTEST.mouseClick(modal.next_button, Qt.MouseButton.LeftButton)
                return

            if driver.phase == 2:
                _complete_required_metadata(modal)
                driver.phase = 3
                QTEST.mouseClick(modal.next_button, Qt.MouseButton.LeftButton)
                return

            if driver.phase == 3:
                if driver.resolve_physionet_internal_events:
                    assert not modal.get_result()["choices"].get("run_event_mappings")
                    for code in ("T1", "T2"):
                        button = next(
                            button
                            for button in modal.findChildren(QPushButton)
                            if button.property("event_code") == code
                            and button.text() == "Use for training"
                        )
                        modal.scroll_area.ensureWidgetVisible(button)
                        QTEST.mouseClick(button, Qt.MouseButton.LeftButton)
                    table = modal.findChild(QFrame, "DataImportInternalLabelsTable")
                    assert table is not None
                    selectors = [
                        item
                        for item in table.findChildren(QComboBox)
                        if item.isEditable()
                    ]
                    assert len(selectors) == 2
                    for selector, name in zip(selectors, ("A", "B"), strict=True):
                        editor = selector.lineEdit()
                        assert editor is not None
                        modal.scroll_area.ensureWidgetVisible(editor)
                        _replace_line_edit_text(editor, name)
                        QTEST.keyClick(editor, Qt.Key.Key_Tab)
                    choices = modal.get_result()["choices"]
                    assert choices["internal_event_selection"] == {
                        "label_event_codes": ["T1", "T2"],
                        "not_label_event_codes": ["T0"],
                        "class_map": {"T1": "A", "T2": "B"},
                    }
                    assert not choices.get("run_event_mappings")
                    driver.trace.append("review T1/T2 as A/B without run mappings")
                    capture_teacher_ui(modal, "physionet-shared-class-labels.png")
                if driver.resolve_bids_internal_events:
                    if not modal._internal_event_preview_payload():
                        assert not driver.awaiting_label_field_refresh
                        _select_combo_data(
                            modal.label_source_mode_combo, "internal_events"
                        )
                        assert modal.next_button.isEnabled(), (
                            "Internal source refresh is unreachable"
                        )
                        assert modal.next_button.text() == "Refresh label preview"
                        assert not modal._event_role_items, (
                            "External fields presented as internal events"
                        )
                        capture_teacher_ui(modal, "bids-internal-source-refresh.png")
                        driver.awaiting_label_field_refresh = True
                        driver.trace.append("refresh internal label source")
                        QTEST.mouseClick(modal.next_button, Qt.MouseButton.LeftButton)
                        return
                    for code in ("Stimulus/S  1", "Stimulus/S  2"):
                        button = next(
                            button
                            for button in modal.findChildren(QPushButton)
                            if button.property("event_code") == code
                            and button.text() == "Use for training"
                        )
                        modal.scroll_area.ensureWidgetVisible(button)
                        QTEST.mouseClick(button, Qt.MouseButton.LeftButton)
                    table = modal.findChild(QFrame, "DataImportInternalLabelsTable")
                    assert table is not None
                    selectors = [
                        item
                        for item in table.findChildren(QComboBox)
                        if item.isEditable()
                    ]
                    assert len(selectors) == 2
                    for selector, name in zip(
                        selectors, ("alpha", "beta"), strict=True
                    ):
                        editor = selector.lineEdit()
                        assert editor is not None
                        modal.scroll_area.ensureWidgetVisible(editor)
                        _replace_line_edit_text(editor, name)
                        QTEST.keyClick(editor, Qt.Key.Key_Tab)
                    driver.trace.append("review BIDS internal events")
                    capture_teacher_ui(modal, "bids-embedded-labels.png")
                if driver.resolve_bbci_internal_events:
                    _complete_bbci_internal_event_choices(modal)
                    driver.trace.append("review BBCI internal events")
                if driver.resolve_openneuro_trial_types:
                    if (
                        driver.dialog_count == 1
                        and not driver.awaiting_label_field_refresh
                        and modal.rule_label_field_combo.currentData() != "trial_type"
                    ):
                        _select_combo_data(
                            modal.rule_label_field_combo,
                            "trial_type",
                        )
                        driver.awaiting_label_field_refresh = True
                        driver.trace.append("select label field trial_type")
                        QTEST.mouseClick(
                            modal.next_button,
                            Qt.MouseButton.LeftButton,
                        )
                        return
                    _complete_openneuro_trial_types(modal)
                    driver.trace.append("review OpenNeuro trial_type values")
                if driver.resolve_bids_values:
                    _complete_bids_event_values(modal)
                    driver.trace.append("review BIDS event values")
                driver.phase = 4
                QTEST.mouseClick(modal.next_button, Qt.MouseButton.LeftButton)
                return

            if driver.expect_blocked:
                if modal.apply_button.isEnabled():
                    _fail(
                        "Blocked BIDS review unexpectedly enabled Apply: "
                        f"facts={modal._submission_facts()!r}, "
                        f"choices={modal._edited_choices()!r}, "
                        f"actions={modal.preview.get('action_items')!r}.",
                        modal,
                    )
                    return
                driver.blocked_reasons = [
                    str(reason)
                    for reason in modal.validation_decision.get("blocked_reasons", [])
                ]
                if not any("events.tsv" in reason for reason in driver.blocked_reasons):
                    _fail(
                        "Blocked BIDS review did not identify missing events.tsv: "
                        f"{driver.blocked_reasons!r}",
                        modal,
                    )
                    return
                driver.trace.append("cancel blocked review")
                driver.phase = 5
                QTEST.mouseClick(modal.cancel_button, Qt.MouseButton.LeftButton)
                return

            if (
                driver.revise_physionet_review
                and driver.fresh_review_count == 1
                and not driver.revised_physionet_review
            ):
                assert driver.runtime.get_view_publication().state.raw.count == 0
                QTEST.mouseClick(modal.back_button, Qt.MouseButton.LeftButton)
                assert modal.step_stack.currentIndex() == 3
                table = modal.findChild(QFrame, "DataImportInternalLabelsTable")
                assert table is not None
                selectors = [c for c in table.findChildren(QComboBox) if c.isEditable()]
                assert [c.currentText() for c in selectors] == ["A", "B"]
                for selector, name in zip(selectors, ("B", "A"), strict=True):
                    editor = selector.lineEdit()
                    assert editor is not None
                    modal.scroll_area.ensureWidgetVisible(editor)
                    _replace_line_edit_text(editor, name)
                    QTEST.keyClick(editor, Qt.Key.Key_Tab)
                driver.revised_physionet_review = True
                driver.trace.append("revise reviewed internal classes to B/A")
                QTEST.mouseClick(modal.next_button, Qt.MouseButton.LeftButton)
                return

            if not modal.apply_button.isEnabled():
                _fail(
                    "Reviewed import did not enable Apply: "
                    f"facts={modal._submission_facts()!r}, "
                    f"decision={modal.validation_decision!r}.",
                    modal,
                )
                return
            if driver.fresh_review_count:
                if driver.skip_labels:
                    QTEST.mouseClick(modal.back_button, Qt.MouseButton.LeftButton)
                    assert modal.step_stack.currentIndex() == 3
                    assert modal.next_button.isEnabled()
                    assert modal.next_button.text() == "Next: Review and Import"
                    assert modal.get_result()["choices"]["skip_labels"]
                    QTEST.mouseClick(modal.next_button, Qt.MouseButton.LeftButton)
                    assert modal.step_stack.currentIndex() == 4
                    driver.trace.append("return from no-label review without refresh")
                if driver.resolve_bids_internal_events:
                    capture_teacher_ui(modal, "bids-embedded-review.png")
                if driver.resolve_physionet_internal_events:
                    assert not modal.get_result()["choices"].get("run_event_mappings")
                    capture_teacher_ui(modal, "physionet-shared-class-review.png")
                if driver.runtime is not None:
                    state_before_confirm = driver.runtime.get_view_publication().state
                    driver.fresh_pre_confirm_state = (
                        state_before_confirm.raw.count,
                        state_before_confirm.interpretation.has_applied_interpretation,
                    )
                if driver.resolve_bbci_internal_events:
                    driver.bbci_pre_confirm_state = driver.fresh_pre_confirm_state
                if (
                    driver.fresh_pre_confirm_state is not None
                    and driver.fresh_pre_confirm_state != (0, False)
                ):
                    _fail(
                        "Fresh Review mutated before Confirm: "
                        f"{driver.fresh_pre_confirm_state!r}",
                        modal,
                    )
                    return
            driver.trace.append("confirm and import")
            driver.phase = len(STEP_TITLES)
            QTEST.mouseClick(modal.apply_button, Qt.MouseButton.LeftButton)
        except Exception as exc:
            _fail(f"{type(exc).__name__}: {exc}", modal)

    driver.timer.timeout.connect(_poll)
    driver.timer.start()
    return driver


def _wait_for_applied_interpretation(
    qtbot: Any,
    driver: _WizardDriver,
    runtime: Any,
    panel: DatasetPanel,
    *,
    timeout: int = 45_000,
    expected_rows: int = 1,
) -> None:
    try:
        qtbot.waitUntil(
            lambda: bool(driver.errors)
            or runtime.get_view_publication().state.interpretation.has_applied_interpretation,
            timeout=timeout,
        )
    except QtBotTimeoutError:
        _fail_with_runtime_state(driver, panel, "apply timed out")
    driver.timer.stop()
    assert driver.errors == []
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=10_000,
    )
    qtbot.waitUntil(
        lambda: panel.table.rowCount() == expected_rows,
        timeout=5_000,
    )


def _wait_for_blocked_cancel(
    qtbot: Any,
    driver: _WizardDriver,
    panel: DatasetPanel,
) -> None:
    try:
        qtbot.waitUntil(
            lambda: bool(driver.errors)
            or (
                driver.phase == 5
                and not isinstance(
                    visible_modal_dialog(),
                    DataInterpretationPreviewDialog,
                )
            ),
            timeout=30_000,
        )
    except QtBotTimeoutError:
        _fail_with_runtime_state(driver, panel, "blocked review cancel timed out")
    driver.timer.stop()
    assert driver.errors == []
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=10_000,
    )


def _fail_with_runtime_state(
    driver: _WizardDriver,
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
        f"{reason}: phase={driver.phase}, trace={driver.trace!r}, "
        f"errors={driver.errors!r}, active_modal={modal_name}, "
        f"step_index={step_index}, "
        f"active_commands={application_command_registry().active_count(panel)}, "
        f"active_threads={active_threads}."
    )


def _table_text(panel: DatasetPanel, row: int, column: int) -> str:
    item = panel.table.item(row, column)
    assert item is not None, f"Dataset table cell ({row}, {column}) is empty."
    return item.text()


def _non_interpretation_state(
    state: ApplicationStateSnapshot,
) -> dict[str, Any]:
    serialized = state.to_dict()
    serialized.pop("interpretation")
    return serialized


def _block_first_apply_raw_load(service: Any) -> tuple[Event, Event, Event]:
    """Pause the first detached Raw prepare at the real loader boundary.

    Cancellation wins while the production factory call is active.  Releasing
    the barrier still executes the original MNE/BrainVision loader so this
    test proves that a late native result is discarded rather than committed.
    The retry then uses the same production loader again for the same source.
    """
    load_started = Event()
    release_load = Event()
    real_load_finished = Event()
    original_reader = service.dataset._read_recording
    should_block = True

    class _BlockingRawFactory:
        @staticmethod
        def load(path: str):
            nonlocal should_block
            if should_block:
                should_block = False
                load_started.set()
                if not release_load.wait(timeout=20.0):
                    raise TimeoutError("Timed out waiting to release BIDS Raw load.")
                try:
                    return original_reader(path)
                finally:
                    real_load_finished.set()
            return original_reader(path)

    service.dataset._read_recording = _BlockingRawFactory.load
    return load_started, release_load, real_load_finished


def _assert_epochs_and_recipe_replay(
    service: Any,
    recipe: Path,
    expected_runs: list[tuple[np.ndarray, list[str]]],
) -> None:
    """Check actual epoch samples/classes for UI-authored choices, including replay."""
    source_annotations = [
        raw.get_mne().annotations.copy() for raw in service.study.preprocessed_data_list
    ]
    saved = service.execute(SaveInterpretationRecipeCommand(str(recipe)))
    assert saved.ok, saved.message
    replay_service = ApplicationService()
    try:
        for command in (
            ReloadInterpretationRecipeCommand(str(recipe)),
            ValidateInterpretationCommand(),
            ApplyInterpretationCommand(confirmed=True),
        ):
            result = replay_service.execute(command)
            assert result.ok, result.message
        for imported in (service, replay_service):
            for raw, annotations in zip(
                imported.study.preprocessed_data_list, source_annotations, strict=True
            ):
                np.testing.assert_array_equal(
                    raw.get_mne().annotations.onset, annotations.onset
                )
                np.testing.assert_array_equal(
                    raw.get_mne().annotations.description, annotations.description
                )
            result = imported.execute(CreateEpochCommand(t_min=0.0, t_max=0.25))
            assert result.ok, result.message
            for raw, (samples, classes) in zip(
                imported.study.preprocessed_data_list, expected_runs, strict=True
            ):
                epochs = raw.get_mne()
                assert isinstance(epochs, mne.BaseEpochs)
                np.testing.assert_array_equal(epochs.events[:, 0], samples)
                inverse = {value: name for name, value in epochs.event_id.items()}
                assert [inverse[event[2]] for event in epochs.events] == classes
                assert set(epochs.event_id) == set(classes)
    finally:
        replay_service.close()


@pytest.mark.parametrize(
    "revise_multiple", [False, True], ids=["single", "multi-back-edit"]
)
def test_physionet_internal_classes_from_wizard_survive_epoch_and_recipe(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    revise_multiple: bool,
) -> None:
    """Visible class choices alone must reach real import, epoch and recipe replay."""
    _require_manifest_group("physionet-edf-motor")
    original_bytes = PHYSIONET_MOTOR_EDF.read_bytes()
    source = mne.io.read_raw_edf(str(PHYSIONET_MOTOR_EDF), verbose=False)
    source_onsets = source.annotations.onset.copy()
    source_descriptions = source.annotations.description.copy()
    source_events, source_ids = mne.events_from_annotations(source, verbose=False)
    selected = np.isin(source_events[:, 2], [source_ids["T1"], source_ids["T2"]])
    expected_events = source_events[selected]
    names = ("B", "A") if revise_multiple else ("A", "B")
    expected_classes = [
        names[0] if event[2] == source_ids["T1"] else names[1]
        for event in expected_events
    ]
    assert len(expected_events) == 15
    selected_files = [PHYSIONET_MOTOR_EDF]
    if revise_multiple:
        # A second controlled recording tests shared choice scope, not dataset diversity.
        second = tmp_path / "second-recording.edf"
        shutil.copyfile(PHYSIONET_MOTOR_EDF, second)
        selected_files.append(second)

    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileNames",
        staticmethod(
            lambda *_args, **_kwargs: ([str(path) for path in selected_files], "")
        ),
    )
    host, panel, runtime = _build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    driver = _start_wizard_driver(
        resolve_physionet_internal_events=True,
        revise_physionet_review=revise_multiple,
        runtime=runtime,
    )
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(
        qtbot, driver, runtime, panel, expected_rows=len(selected_files)
    )
    assert driver.fresh_pre_confirm_state == (0, False)
    assert driver.fresh_review_decisions == ["safe"] * (2 if revise_multiple else 1)
    assert driver.revised_physionet_review is revise_multiple
    assert "review T1/T2 as A/B without run mappings" in driver.trace
    assert runtime.get_view_publication().state.interpretation.class_map == {
        "T1": names[0],
        "T2": names[1],
    }

    for imported_raw in service.study.preprocessed_data_list:
        np.testing.assert_array_equal(
            imported_raw.get_mne().annotations.onset, source_onsets
        )
        np.testing.assert_array_equal(
            imported_raw.get_mne().annotations.description, source_descriptions
        )
    _assert_epochs_and_recipe_replay(
        service,
        tmp_path / "physionet-classes.json",
        [(expected_events[:, 0], expected_classes)] * len(selected_files),
    )
    for path in selected_files:
        assert path.read_bytes() == original_bytes


def test_physionet_r04_staged_review_restores_t1_t2_choices(qtbot: Any) -> None:
    """The real PhysicalMI-shaped preview must rehydrate a cancelled T1/T2 draft."""
    _require_manifest_group("physionet-edf-motor")
    service = ApplicationService()
    class_map = {"T1": "left fist", "T2": "right fist"}
    staged_choices = {
        "label_carrier": "embedded_events",
        "class_map": class_map,
        "internal_event_selection": {
            "label_event_codes": ["T1", "T2"],
            "class_map": class_map,
        },
        "run_event_mappings": {PHYSIONET_MOTOR_EDF.name: class_map},
    }
    try:
        scan_result = service.execute(
            ScanSourceCommand(
                source_path=str(PHYSIONET_MOTOR_EDF),
                source_hint="file",
            )
        )
        preview_result = service.execute(PreviewInterpretationCommand(choices={}))
        validation_result = service.execute(ValidateInterpretationCommand())
        assert scan_result.ok, scan_result.message
        assert preview_result.ok, preview_result.message
        assert validation_result.ok, validation_result.message

        dialog = DataInterpretationPreviewDialog(
            scan_result=scan_result.diagnostics["scan_result"],
            preview=preview_result.diagnostics["preview"],
            validation_decision=validation_result.diagnostics["validation_decision"],
            initial_step="Review and Import",
            choices=staged_choices,
        )
        qtbot.addWidget(dialog)
        dialog.resize(1040, 760)
        dialog.show()
        qtbot.wait(0)

        assert dialog.step_stack.currentIndex() == dialog._step_titles.index(
            "Review and Import"
        )
        action_text = "\n".join(
            label.text()
            for label in dialog.review_actions_panel.findChildren(QLabel)
            if label.text().strip()
        )
        assert "Cannot import yet" not in action_text

        dialog._go_to_step(dialog._step_titles.index("Match Labels"))
        qtbot.wait(0)
        table = dialog.event_group.findChild(QFrame, "DataImportInternalLabelsTable")
        assert table is not None and table.isVisibleTo(dialog)
        grid = table.layout()
        assert {
            grid.itemAtPosition(row, 0).widget().text(): grid.itemAtPosition(row, 3)
            .widget()
            .currentText()
            for row in range(1, grid.rowCount())
        } == {"T1": "Left fist", "T2": "Right fist"}
        restored = dialog.get_result()["choices"]
        assert restored["class_map"] == class_map
        assert restored["internal_event_selection"] == {
            **staged_choices["internal_event_selection"],
            "not_label_event_codes": ["T0"],
        }
        assert restored["run_event_mappings"] == staged_choices["run_event_mappings"]
    finally:
        service.close()


def test_bbci_subject_and_internal_event_review_republishes_safe_before_apply(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The visible coordinator revalidates BBCI before its second Confirm."""
    _require_manifest_group("bbci-gdf")
    chooser_calls: list[str] = []

    def _choose_files(
        _parent: QWidget,
        title: str,
        _directory: str,
        _filter_text: str,
        **_kwargs: Any,
    ) -> tuple[list[str], str]:
        chooser_calls.append(title)
        return [str(BBCI_GDF)], ""

    monkeypatch.setattr(QFileDialog, "getOpenFileNames", staticmethod(_choose_files))
    host, panel, runtime = _build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    real_execute = service.execute
    command_types: list[type[Any]] = []
    completed_command_types: list[type[Any]] = []

    def _counting_execute(command: Any, *args: Any, **kwargs: Any) -> Any:
        command_types.append(type(command))
        result = real_execute(command, *args, **kwargs)
        if result.ok:
            completed_command_types.append(type(command))
        return result

    monkeypatch.setattr(service, "execute", _counting_execute)
    before = runtime.get_view_publication().state
    assert before.raw.count == 0
    assert not before.interpretation.has_applied_interpretation

    driver = _start_wizard_driver(
        resolve_bbci_internal_events=True,
        runtime=runtime,
    )
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(qtbot, driver, runtime, panel, timeout=60_000)

    publication = runtime.get_view_publication()
    state = publication.state
    assert chooser_calls == ["Choose EEG files"]
    assert driver.errors == []
    assert driver.dialog_count == 2
    assert driver.fresh_review_count == 1
    assert driver.bbci_review_decisions == ["needs_confirmation", "safe"]
    assert driver.bbci_fresh_action_items == []
    assert driver.bbci_pre_confirm_state == (0, False)
    assert "fresh BBCI review" in driver.trace
    assert command_types.count(PreviewInterpretationCommand) == 1
    assert command_types.count(ValidateInterpretationCommand) == 1
    assert command_types.count(ApplyInterpretationCommand) == 1
    assert completed_command_types.count(ApplyInterpretationCommand) == 1
    assert application_command_registry().active_count(panel) == 0
    assert state.raw.count == 1
    assert state.interpretation.has_applied_interpretation is True
    assert state.interpretation.class_map == {"769": "left hand", "770": "right hand"}


def test_bbci_empty_internal_class_name_cannot_confirm_or_mutate(qtbot: Any) -> None:
    """An incomplete internal-event class decision leaves final Confirm disabled."""
    _require_manifest_group("bbci-gdf")
    service = ApplicationService()
    try:
        scan_result = service.execute(
            ScanSourceCommand(source_path=str(BBCI_GDF), source_hint="file")
        )
        assert scan_result.ok, scan_result.message
        incomplete_choices = {
            "metadata_overrides": {BBCI_GDF.name: {"subject": "subject-01"}},
            "label_carrier": "embedded_events",
            "internal_event_selection": {
                "label_event_codes": ["769", "770"],
                "not_label_event_codes": ["768", "781", "783", "785"],
                "class_map": {"770": "right"},
            },
            "event_roles": {
                "768": "not a label",
                "769": "class label",
                "770": "class label",
                "781": "not a label",
                "783": "not a label",
                "785": "not a label",
            },
            "class_map": {"770": "right"},
        }
        preview = service.execute(
            PreviewInterpretationCommand(choices=incomplete_choices)
        )
        validation = service.execute(ValidateInterpretationCommand())
        assert preview.ok, preview.message
        assert validation.ok, validation.message
        decision = validation.diagnostics["validation_decision"]
        assert decision["decision"] == "needs_confirmation"
        assert not service.get_view_publication().state.interpretation.has_applied_interpretation

        dialog = DataInterpretationPreviewDialog(
            scan_result=scan_result.diagnostics["scan_result"],
            preview=preview.diagnostics["preview"],
            validation_decision=decision,
            initial_step="Match Labels",
            choices=incomplete_choices,
        )
        qtbot.addWidget(dialog)
        dialog.show()
        qtbot.wait(0)
        assert not dialog.next_button.isEnabled()
        assert dialog.result() == 0
        dialog.close()
        assert not service.get_view_publication().state.interpretation.has_applied_interpretation
    finally:
        service.close()


@pytest.mark.parametrize(
    "case",
    PUBLIC_FILE_ACCEPTANCE_CASES,
    ids=lambda case: case.fixture_group,
)
def test_public_file_formats_run_five_steps_and_apply_without_labels(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    case: _PublicFileAcceptanceCase,
) -> None:
    """Pinned public formats must apply through the visible wizard boundary."""
    _require_manifest_group(case.fixture_group)
    chooser_calls: list[str] = []

    def _choose_files(
        _parent: QWidget,
        title: str,
        _directory: str,
        _filter_text: str,
        **_kwargs: Any,
    ) -> tuple[list[str], str]:
        chooser_calls.append(title)
        return [str(case.source)], ""

    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileNames",
        staticmethod(_choose_files),
    )
    _host, panel, runtime = _build_dataset_panel(qtbot)
    before = runtime.get_view_publication().state
    assert before.raw.count == 0

    driver = _start_wizard_driver(skip_labels=True, runtime=runtime)
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(qtbot, driver, runtime, panel)

    assert chooser_calls == ["Choose EEG files"]
    assert driver.phase == 5
    assert driver.trace == [
        "Choose EEG Data",
        "Load Labels",
        "continue without labels",
        "Review Metadata",
        "Match Labels",
        "Review and Import",
        "confirm changed review",
        "fresh review",
        "Review and Import",
        "return from no-label review without refresh",
        "confirm and import",
    ]
    assert driver.fresh_review_count == 1
    assert driver.fresh_review_decisions == ["safe"]
    assert driver.fresh_pre_confirm_state == (0, False)

    publication = runtime.get_view_publication()
    state = publication.state
    interpretation = state.interpretation
    assert publication.usable is True
    assert state.raw.count == 1
    assert state.raw.files == [case.source.name]
    assert state.raw.event_total == case.expected_event_total
    assert state.raw.unique_events == list(case.expected_unique_events)
    assert state.active_dataset.has_raw_data is True
    assert interpretation.has_applied_interpretation is True
    assert interpretation.source_kind == "file"
    assert interpretation.class_map == {}
    assert interpretation.epoch_handoff["supervised_ready"] is False
    assert interpretation.epoch_handoff["supervised_blocker_codes"] == [
        "missing_class_labels"
    ]
    assert panel.data_surface.currentWidget() is panel.table
    assert _table_text(panel, 0, 0) == case.source.name
    assert _table_text(panel, 0, 6) == case.expected_table_summary


@pytest.mark.parametrize(
    "case",
    PUBLIC_FOLDER_ACCEPTANCE_CASES,
    ids=lambda case: case.fixture_group,
)
def test_public_raw_folders_ignore_context_sidecars_and_apply_selected_eeg(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    case: _PublicFolderAcceptanceCase,
) -> None:
    """Clinical/sleep folders must not promote context sidecars into EEG data."""
    _require_manifest_group(case.fixture_group)
    chooser_calls: list[str] = []

    def _choose_folder(
        _parent: QWidget,
        title: str,
        _directory: str,
        **_kwargs: Any,
    ) -> str:
        chooser_calls.append(title)
        return str(case.source)

    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        staticmethod(_choose_folder),
    )
    _host, panel, runtime = _build_dataset_panel(qtbot)

    driver = _start_wizard_driver(
        skip_labels=True,
        source_picker="folder",
        runtime=runtime,
    )
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(
        qtbot,
        driver,
        runtime,
        panel,
        timeout=60_000,
    )

    assert chooser_calls == ["Choose EEG folder"]
    assert driver.phase == 5
    assert driver.trace == [
        "Choose EEG Data",
        "Load Labels",
        "continue without labels",
        "Review Metadata",
        "Match Labels",
        "Review and Import",
        "confirm changed review",
        "fresh review",
        "Review and Import",
        "return from no-label review without refresh",
        "confirm and import",
    ]
    assert driver.fresh_review_count == 1
    assert driver.fresh_review_decisions == ["safe"]
    assert driver.fresh_pre_confirm_state == (0, False)

    publication = runtime.get_view_publication()
    state = publication.state
    interpretation = state.interpretation
    assert publication.usable is True
    assert state.raw.count == 1
    assert state.raw.files == [case.expected_eeg.name]
    assert state.raw.event_total == 0
    assert state.raw.unique_events == []
    assert interpretation.has_applied_interpretation is True
    assert interpretation.source_kind == "folder"
    assert interpretation.label_carriers == []
    assert interpretation.epoch_handoff["supervised_ready"] is False
    assert interpretation.epoch_handoff["supervised_blocker_codes"] == [
        "missing_class_labels"
    ]
    assert panel.data_surface.currentWidget() is panel.table
    assert panel.table.rowCount() == 1
    assert _table_text(panel, 0, 0) == case.expected_eeg.name
    assert _table_text(panel, 0, 6) == "No events"


def test_openneuro_p300_import_bids_uses_recommended_value_field_and_applies(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user can choose the public BIDS root and review its real label values."""
    _require_manifest_group("openneuro-ds003061-p300")
    chooser_calls: list[str] = []

    def _choose_bids_folder(
        _parent: QWidget,
        title: str,
        _directory: str,
        **_kwargs: Any,
    ) -> str:
        chooser_calls.append(title)
        return str(OPENNEURO_P300_ROOT)

    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        staticmethod(_choose_bids_folder),
    )
    _host, panel, runtime = _build_dataset_panel(qtbot)

    driver = P300BidsWizardDriver(visible_modal_dialog)
    driver.start()
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(
        qtbot,
        driver,
        runtime,
        panel,
        timeout=300_000,
        expected_rows=3,
    )

    assert chooser_calls == ["Choose EEG folder"]
    assert driver.phase == 5
    assert driver.trace == [
        "select BIDS subjects: 001",
        "Choose EEG Data",
        "Load Labels",
        "Review Metadata",
        "Match Labels",
        "accept recommended label field value",
        "review OpenNeuro event values",
        "fresh BIDS review",
        "Review and Import",
        "confirm and import",
    ]
    publication = runtime.get_view_publication()
    state = publication.state
    interpretation = state.interpretation
    assert publication.usable is True
    assert state.raw.count == 3
    assert state.raw.files == [
        "sub-001_task-P300_run-1_eeg.set",
        "sub-001_task-P300_run-2_eeg.set",
        "sub-001_task-P300_run-3_eeg.set",
    ]
    assert interpretation.has_applied_interpretation is True
    assert interpretation.source_kind == "bids"
    assert interpretation.bids["is_bids"] is True
    assert interpretation.class_map == {
        "noise": "noise",
        "noise_with_reponse": "noise",
        "oddball": "oddball",
        "oddball_with_reponse": "oddball",
        "standard": "standard",
        "standard_with_reponse": "standard",
    }
    assert interpretation.epoch_handoff["supervised_ready"] is True
    assert interpretation.epoch_handoff["default_epoch_events"] == [
        "noise",
        "oddball",
        "standard",
    ]
    assert driver.max_heartbeat_gap_seconds < 5.0, (
        f"Maximum GUI heartbeat gap was {driver.max_heartbeat_gap_seconds:.3f}s "
        f"after {driver.max_heartbeat_gap_context}."
    )
    assert panel.data_surface.currentWidget() is panel.table
    assert panel.table.rowCount() == 3


def test_openneuro_p300_import_bids_trial_type_excludes_na_and_applies(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The visible trial_type flow must not block on sparse BIDS n/a rows."""
    _require_manifest_group("openneuro-ds003061-p300")

    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        staticmethod(
            lambda _parent, _title, _directory, **_kwargs: str(OPENNEURO_P300_ROOT)
        ),
    )
    _host, panel, runtime = _build_dataset_panel(qtbot)
    driver = _start_wizard_driver(
        resolve_openneuro_trial_types=True,
        source_picker="folder",
    )

    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(
        qtbot,
        driver,
        runtime,
        panel,
        timeout=300_000,
        expected_rows=3,
    )

    assert driver.phase == 5
    assert driver.errors == []
    assert "review OpenNeuro trial_type values" in driver.trace
    publication = runtime.get_view_publication()
    assert publication.state.raw.count == 3
    assert publication.state.interpretation.class_map == {"stimulus": "stimulus"}
    assert publication.state.interpretation.epoch_handoff["default_epoch_events"] == [
        "stimulus"
    ]
    assert panel.table.rowCount() == 3


@pytest.mark.parametrize("events_present", [True, False])
def test_visible_bids_wizard_can_explicitly_import_without_labels(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, events_present: bool
) -> None:
    """The folder route must honor the same no-label choice as ordinary files."""
    _require_manifest_group("mne-bids-tiny-eeg")
    source = tmp_path / "bids-no-label"
    shutil.copytree(PUBLIC_BIDS_ROOT, source)
    if not events_present:
        for events_path in source.rglob("*_events.tsv"):
            events_path.unlink()
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        staticmethod(lambda _parent, _title, _directory, **_kwargs: str(source)),
    )
    host, panel, runtime = _build_dataset_panel(qtbot)
    driver = _start_wizard_driver(
        skip_labels=True, source_picker="folder", runtime=runtime
    )
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(qtbot, driver, runtime, panel)

    state = runtime.get_view_publication().state
    assert state.raw.count == 1
    assert state.interpretation.source_kind == "bids"
    assert state.interpretation.class_map == {}
    assert not state.interpretation.epoch_handoff["supervised_ready"]
    assert state.interpretation.epoch_handoff["supervised_blocker_codes"] == [
        "missing_class_labels"
    ]
    assert "continue without labels" in driver.trace
    assert "return from no-label review without refresh" in driver.trace
    assert "confirm and import" in driver.trace
    assert driver.fresh_review_decisions == ["safe"]
    assert driver.fresh_pre_confirm_state == (0, False)
    assert panel.table.rowCount() == 1
    service = get_application_service(host.study)
    working_raw = host.study.preprocessed_data_list[0].get_mne()
    before = working_raw.get_data().copy()
    result = service.execute(CreateEpochCommand(t_min=0.0, t_max=0.25))
    assert not result.ok
    assert host.study.preprocessed_data_list[0].get_mne() is working_raw
    np.testing.assert_array_equal(working_raw.get_data(), before)
    assert not isinstance(working_raw, mne.BaseEpochs)


@pytest.mark.parametrize("has_events_sidecar", [False, True])
def test_visible_bids_wizard_reviews_embedded_labels_with_or_without_sidecar(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    has_events_sidecar: bool,
) -> None:
    _require_manifest_group("mne-bids-tiny-eeg")
    source = tmp_path / "bids-embedded-labels"
    shutil.copytree(PUBLIC_BIDS_ROOT, source)
    if not has_events_sidecar:
        for events in source.rglob("*_events.tsv"):
            events.unlink()
    marker = next(source.rglob("*.vmrk"))
    with marker.open("a", encoding="utf-8") as stream:
        stream.write("\nMk3=Stimulus,S  1,101,1,0\nMk4=Stimulus,S  2,201,1,0\n")
    source_bytes = {
        path: path.read_bytes() for path in source.rglob("*") if path.is_file()
    }
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        staticmethod(lambda *args, **kwargs: str(source)),
    )
    host, panel, runtime = _build_dataset_panel(qtbot)
    driver = _start_wizard_driver(
        source_picker="folder", resolve_bids_internal_events=True, runtime=runtime
    )
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(qtbot, driver, runtime, panel)
    state = runtime.get_view_publication().state
    assert state.raw.count == 1
    assert state.interpretation.class_map == {
        "Stimulus/S  1": "alpha",
        "Stimulus/S  2": "beta",
    }
    assert state.interpretation.epoch_handoff["supervised_ready"]
    assert driver.fresh_pre_confirm_state == (0, False)
    assert driver.fresh_review_decisions == ["safe"]
    assert "review BIDS internal events" in driver.trace
    assert ("refresh internal label source" in driver.trace) == has_events_sidecar
    _assert_epochs_and_recipe_replay(
        get_application_service(host.study),
        tmp_path / "bids-embedded-recipe.json",
        [(np.array([100, 200]), ["alpha", "beta"])],
    )
    assert {path: path.read_bytes() for path in source_bytes} == source_bytes


def _observe_real_apply(monkeypatch, service):
    submitted = []
    execute = service.execute

    def observe(command, *args, **kwargs):
        if isinstance(command, ApplyInterpretationCommand):
            submitted.append(
                (command.candidate_id, kwargs["expected_publication_generation"])
            )
        return execute(command, *args, **kwargs)

    monkeypatch.setattr(service, "execute", observe)
    return submitted


def _event_class_controls(editor: QWidget) -> dict[str, tuple[str, str, str]]:
    values = editor.findChildren(QLabel, "DataImportValueDecisionValue")
    uses = editor.findChildren(QComboBox, "EventValueUseSelector")
    names = editor.findChildren(QLineEdit, "EventValueClassNameEditor")
    counts = editor.findChildren(QLabel, "DataImportValueDecisionCoverage")
    return {
        value.accessibleName(): (use.currentData(), name.text(), count.toolTip())
        for value, use, name, count in zip(values, uses, names, counts, strict=True)
    }


def test_visible_bids_apply_cancel_reopens_identical_review_and_retries(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real BIDS Apply Cancel preserves and reopens its exact review."""
    _require_manifest_group("mne-bids-tiny-eeg")
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        staticmethod(
            lambda _parent, _title, _directory, **_kwargs: str(PUBLIC_BIDS_ROOT)
        ),
    )
    host, panel, runtime = _build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    load_started, release_load, real_load_finished = _block_first_apply_raw_load(
        service
    )
    driver = _start_wizard_driver(
        resolve_bids_values=True,
        source_picker="folder",
    )

    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(load_started.is_set, timeout=45_000)
    driver.timer.stop()

    before = runtime.get_view_publication()
    review_before = runtime.get_interpretation_review()
    expected_identity = {
        "scan_id": review_before["scan_result"]["scan_id"],
        "candidate_id": review_before["candidate"]["candidate_id"],
        "preview_id": review_before["preview"]["preview_id"],
    }
    presenter = panel.action_handler._data_interpretation._operation_presenter
    assert presenter is not None
    cancelled_operation_id = presenter.active_operation_id
    assert isinstance(cancelled_operation_id, str) and cancelled_operation_id
    assert panel.sidebar.import_cancel_btn.isVisibleTo(panel)
    assert panel.sidebar.import_cancel_btn.isEnabled()
    assert service.get_owned_operation(cancelled_operation_id).phase.value in {
        "pending",
        "running",
        "cancelling",
    }

    reopened_identities: list[dict[str, Any]] = []
    submitted = _observe_real_apply(monkeypatch, service)
    reopened_classes = []
    retry_timer = QTimer()

    def _accept_reopened_review() -> None:
        modal = visible_modal_dialog()
        if not isinstance(modal, DataInterpretationPreviewDialog):
            return
        reopened_identities.append(
            {
                "scan_id": modal.scan_result["scan_id"],
                "candidate_id": modal.validation_decision["candidate_id"],
                "preview_id": modal.preview["preview_id"],
            }
        )
        editor = modal.event_value_editor
        assert editor is not None
        reopened_classes.append(_event_class_controls(editor)["show_stimulus"][:2])
        assert modal.apply_button.isEnabled()
        QTEST.mouseClick(modal.apply_button, Qt.MouseButton.LeftButton)
        retry_timer.stop()

    retry_timer.timeout.connect(_accept_reopened_review)
    retry_timer.start(10)
    cancel_started_at = time.monotonic()
    QTEST.mouseClick(panel.sidebar.import_cancel_btn, Qt.MouseButton.LeftButton)
    assert time.monotonic() - cancel_started_at <= 0.1
    release_load.set()
    qtbot.waitUntil(real_load_finished.is_set, timeout=20_000)
    qtbot.waitUntil(
        lambda: service.get_owned_operation(cancelled_operation_id).phase
        is OwnedWorkPhase.CANCELLED,
        timeout=20_000,
    )
    qtbot.waitUntil(
        lambda: bool(reopened_identities),
        timeout=20_000,
    )
    assert reopened_identities == [expected_identity]
    assert reopened_classes == [("class", "show stimulus")]
    assert runtime.get_view_publication() == before
    assert runtime.get_interpretation_review() == review_before
    assert host.study.loaded_data_list == []

    qtbot.waitUntil(
        lambda: presenter.active_operation_id is not None
        and presenter.active_operation_id != cancelled_operation_id,
        timeout=10_000,
    )
    retry_operation_id = presenter.active_operation_id
    assert isinstance(retry_operation_id, str) and retry_operation_id
    qtbot.waitUntil(
        lambda: runtime.get_view_publication().state.interpretation.has_applied_interpretation,
        timeout=45_000,
    )
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=20_000,
    )
    assert service.get_owned_operation(cancelled_operation_id).phase is (
        OwnedWorkPhase.CANCELLED
    )
    assert submitted == [(expected_identity["candidate_id"], before.generation)]
    assert service.get_owned_operation(retry_operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )


@pytest.mark.parametrize("cancelled_phase", ["preview", "validation"])
def test_visible_bids_revalidation_cancel_preserves_counts_and_recheck(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    cancelled_phase: str,
) -> None:
    """Cancel before or after Preview publication, then confirm a fresh review."""
    _require_manifest_group("mne-bids-tiny-eeg")
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        staticmethod(
            lambda _parent, _title, _directory, **_kwargs: str(PUBLIC_BIDS_ROOT)
        ),
    )
    real_builder = data_interpretation_service.build_interpretation_candidate
    revalidation_started = Event()
    release_revalidation = Event()
    request.addfinalizer(release_revalidation.set)
    builder_calls = 0

    def _blocking_second_candidate(*args: Any, **kwargs: Any):
        nonlocal builder_calls
        builder_calls += 1
        if cancelled_phase == "preview" and builder_calls == 2:
            revalidation_started.set()
            if not release_revalidation.wait(timeout=20.0):
                raise TimeoutError("Timed out waiting to release BIDS revalidation.")
        return real_builder(*args, **kwargs)

    monkeypatch.setattr(
        data_interpretation_service,
        "build_interpretation_candidate",
        _blocking_second_candidate,
    )
    command_service = data_interpretation_service.DataInterpretationCommandService
    real_validation = command_service._prepare_validate_interpretation
    validation_calls = 0

    def _blocking_first_validation(owner: Any, command: Any):
        nonlocal validation_calls
        validation_calls += 1
        if cancelled_phase == "validation" and validation_calls == 1:
            revalidation_started.set()
            if not release_revalidation.wait(timeout=20.0):
                raise TimeoutError("Timed out waiting to release BIDS validation.")
        return real_validation(owner, command)

    monkeypatch.setattr(
        command_service, "_prepare_validate_interpretation", _blocking_first_validation
    )
    host, panel, runtime = _build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    driver = _start_wizard_driver(
        resolve_bids_values=True,
        source_picker="folder",
    )

    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(revalidation_started.is_set, timeout=45_000)
    driver.timer.stop()
    publication_before = runtime.get_view_publication()
    assert driver.dialog is not None
    preview = driver.dialog.preview
    carriers = preview.get("label_carrier_preview") or []
    expected_counts = {
        str(raw_value): int(decision.get("count") or 0)
        for carrier in carriers
        if isinstance(carrier, dict)
        for raw_value, decision in (carrier.get("value_decisions") or {}).items()
        if isinstance(decision, dict)
    }
    assert expected_counts
    presenter = panel.action_handler._data_interpretation._operation_presenter
    assert presenter is not None
    cancelled_operation_id = presenter.active_operation_id
    assert isinstance(cancelled_operation_id, str) and cancelled_operation_id
    loading = visible_modal_dialog()
    assert isinstance(loading, DataInterpretationLoadingDialog)
    assert loading.cancel_button.isEnabled()
    assert not panel.sidebar.import_cancel_btn.isVisibleTo(panel)

    reopened_snapshots: list[dict[str, Any]] = []
    submitted = _observe_real_apply(monkeypatch, get_application_service(host.study))
    fresh_reviews = []
    reopen_timer = QTimer()

    def _inspect_and_confirm_reopened_review() -> None:
        modal = visible_modal_dialog()
        if not isinstance(modal, DataInterpretationPreviewDialog):
            return
        if reopened_snapshots:
            assert modal.decision == "safe"
            assert modal.apply_button.isEnabled()
            assert host.study.loaded_data_list == []
            current = runtime.get_view_publication()
            assert current.generation > publication_before.generation
            candidate_id = modal.validation_decision["candidate_id"]
            assert candidate_id == current.state.interpretation.latest_candidate_id
            fresh_reviews.append((candidate_id, current.generation))
            capture_teacher_ui(modal, f"bids-{cancelled_phase}-cancel-fresh-review.png")
            QTEST.mouseClick(modal.apply_button, Qt.MouseButton.LeftButton)
            reopen_timer.stop()
            return
        editor = modal.event_value_editor
        if editor is None:
            return
        action_text = "\n".join(
            label.text()
            for label in modal.review_actions_panel.findChildren(QLabel)
            if label.text().strip()
        )
        reopened_snapshots.append(
            {
                "step": modal._step_titles[modal.step_stack.currentIndex()],
                "classes": _event_class_controls(editor),
                "recheck": modal._event_value_decisions_ready_for_recheck(),
                "action_text": action_text,
                "apply_enabled": modal.apply_button.isEnabled(),
            }
        )
        assert runtime.get_view_publication() == publication_before
        assert host.study.loaded_data_list == []
        capture_teacher_ui(modal, f"bids-{cancelled_phase}-cancel-preserved-review.png")
        QTEST.mouseClick(modal.apply_button, Qt.MouseButton.LeftButton)

    reopen_timer.timeout.connect(_inspect_and_confirm_reopened_review)
    reopen_timer.start(10)
    QTEST.mouseClick(loading.cancel_button, Qt.MouseButton.LeftButton)
    release_revalidation.set()
    qtbot.waitUntil(
        lambda: service.get_owned_operation(cancelled_operation_id).phase
        is OwnedWorkPhase.CANCELLED,
        timeout=20_000,
    )
    qtbot.waitUntil(
        lambda: bool(reopened_snapshots),
        timeout=20_000,
    )
    assert len(reopened_snapshots) == 1
    reopened = reopened_snapshots[0]
    assert reopened["step"] == "Review and Import"
    for raw_value, count in expected_counts.items():
        assert f"{count} occurrences" in reopened["classes"][raw_value][2]
    assert reopened["classes"]["show_stimulus"][:2] == ("class", "show stimulus")
    assert reopened["recheck"] is True
    assert "Cannot import yet" not in reopened["action_text"]
    assert reopened["apply_enabled"] is True
    qtbot.waitUntil(
        lambda: runtime.get_view_publication().state.interpretation.has_applied_interpretation,
        timeout=45_000,
    )
    assert len(fresh_reviews) == 1
    assert submitted == fresh_reviews
    assert runtime.get_view_publication().state.interpretation.class_map == {
        "show_stimulus": "show stimulus",
    }
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=20_000,
    )


def test_visible_bids_subject_review_has_one_cancel_surface_and_retries(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-subject loading must expose one cancel and discard late metadata."""
    _require_manifest_group("mne-bids-tiny-eeg")

    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        staticmethod(
            lambda _parent, _title, _directory, **_kwargs: str(PUBLIC_BIDS_ROOT)
        ),
    )
    original_bids_summary = data_interpretation_scan._bids_summary
    metadata_read_started = Event()
    release_metadata_read = Event()
    real_metadata_read_finished = Event()
    block_materialized_summary = True

    def _blocking_bids_summary(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal block_materialized_summary
        if block_materialized_summary and kwargs.get("materialize") is True:
            block_materialized_summary = False
            metadata_read_started.set()
            if not release_metadata_read.wait(timeout=20.0):
                raise TimeoutError("Timed out waiting to release BIDS metadata read.")
            try:
                return original_bids_summary(*args, **kwargs)
            finally:
                real_metadata_read_finished.set()
        return original_bids_summary(*args, **kwargs)

    monkeypatch.setattr(
        data_interpretation_scan,
        "_bids_summary",
        _blocking_bids_summary,
    )
    host, panel, runtime = _build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    before = runtime.get_view_publication()
    driver = _start_wizard_driver(source_picker="folder")

    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(metadata_read_started.is_set, timeout=45_000)
    driver.timer.stop()
    loading = visible_modal_dialog()
    assert isinstance(loading, DataInterpretationLoadingDialog)
    operation_id = (
        panel.action_handler._data_interpretation._loading_session.operation_id
    )
    assert isinstance(operation_id, str) and operation_id
    assert loading.cancel_button.text() == "Cancel Import"
    assert loading.cancel_button.isEnabled()
    assert not panel.sidebar.import_cancel_btn.isVisibleTo(panel)

    cancel_started_at = time.monotonic()
    QTEST.mouseClick(loading.cancel_button, Qt.MouseButton.LeftButton)
    assert time.monotonic() - cancel_started_at <= 0.1
    assert not loading.isVisible()
    release_metadata_read.set()
    qtbot.waitUntil(real_metadata_read_finished.is_set, timeout=20_000)
    qtbot.waitUntil(
        lambda: service.get_owned_operation(operation_id).phase
        is OwnedWorkPhase.CANCELLED,
        timeout=20_000,
    )
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=20_000,
    )
    qtbot.wait(100)
    assert runtime.get_view_publication() == before
    assert host.study.loaded_data_list == []
    assert visible_modal_dialog() is None

    retry_driver = _start_wizard_driver(
        source_picker="folder",
        resolve_bids_values=True,
    )
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(
        qtbot,
        retry_driver,
        runtime,
        panel,
        timeout=60_000,
    )
    assert retry_driver.errors == []
    assert runtime.get_view_publication().state.raw.count == 1


def test_bids_missing_events_preserves_data_state_then_valid_root_recovers(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A blocked derived BIDS root must not load data; the next valid import must."""
    _require_manifest_group("mne-bids-tiny-eeg")
    broken_bids_root = tmp_path / "mne-bids-missing-events"
    shutil.copytree(PUBLIC_BIDS_ROOT, broken_bids_root)
    broken_events = broken_bids_root / PUBLIC_BIDS_EVENTS.relative_to(PUBLIC_BIDS_ROOT)
    broken_events.unlink()

    chooser_paths = iter((str(broken_bids_root), str(PUBLIC_BIDS_ROOT)))
    chooser_calls: list[str] = []

    def _choose_bids_folder(
        _parent: QWidget,
        title: str,
        _directory: str,
        **_kwargs: Any,
    ) -> str:
        chooser_calls.append(title)
        return next(chooser_paths)

    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        staticmethod(_choose_bids_folder),
    )
    _host, panel, runtime = _build_dataset_panel(qtbot)
    before = runtime.get_view_publication().state
    before_non_interpretation_state = _non_interpretation_state(before)

    blocked_driver = _start_wizard_driver(
        expect_blocked=True,
        source_picker="folder",
    )
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_blocked_cancel(qtbot, blocked_driver, panel)

    blocked_state = runtime.get_view_publication().state
    assert blocked_driver.phase == 5
    assert blocked_driver.trace == [
        "select BIDS subjects: 01",
        "Choose EEG Data",
        "Load Labels",
        "Review Metadata",
        "Match Labels",
        "Review and Import",
        "cancel blocked review",
    ]
    assert _non_interpretation_state(blocked_state) == before_non_interpretation_state
    assert blocked_state.interpretation.has_applied_interpretation is False
    assert panel.table.rowCount() == 0

    recovery_driver = _start_wizard_driver(
        resolve_bids_values=True,
        restore_labels=True,
        source_picker="folder",
        runtime=runtime,
    )
    QTEST.mouseClick(panel.sidebar.import_btn, Qt.MouseButton.LeftButton)
    _wait_for_applied_interpretation(qtbot, recovery_driver, runtime, panel)

    assert chooser_calls == [
        "Choose EEG folder",
        "Choose EEG folder",
    ]
    assert recovery_driver.phase == 5
    assert recovery_driver.fresh_review_count == 1
    assert recovery_driver.fresh_review_decisions == ["safe"]
    assert all(
        severity not in {"needs_confirmation", "blocked"}
        for _issue, severity, _target_step in recovery_driver.fresh_review_action_items
    )
    assert recovery_driver.fresh_pre_confirm_state == (0, False)
    assert recovery_driver.trace == [
        "select BIDS subjects: 01",
        "Choose EEG Data",
        "Load Labels",
        "continue without labels",
        "restore labels",
        "Review Metadata",
        "Match Labels",
        "review BIDS event values",
        "fresh BIDS review",
        "Review and Import",
        "confirm and import",
    ]

    publication = runtime.get_view_publication()
    state = publication.state
    interpretation = state.interpretation
    assert publication.usable is True
    assert state.raw.count == 1
    assert state.raw.files == [PUBLIC_BIDS_EEG.name]
    assert state.active_dataset.has_raw_data is True
    assert interpretation.has_applied_interpretation is True
    assert interpretation.source_kind == "bids"
    assert interpretation.bids["is_bids"] is True
    assert interpretation.label_carriers == [str(PUBLIC_BIDS_EVENTS.resolve())]
    assert interpretation.class_map == {"show_stimulus": "show stimulus"}
    assert interpretation.epoch_handoff["label_source"] == "bids_events"
    assert interpretation.epoch_handoff["default_epoch_events"] == ["show stimulus"]
    [carrier] = interpretation.label_carrier_plan
    assert carrier["path"] == str(PUBLIC_BIDS_EVENTS.resolve())
    assert carrier["selected_label_field"] == "trial_type"
    assert carrier["selected_anchor"] == "onset"
    assert carrier["selected_duration_field"] == "duration"
    assert carrier["placement_method"] == "interval"
    assert carrier["time_model"] == "seconds"
    assert panel.data_surface.currentWidget() is panel.table
    assert _table_text(panel, 0, 0) == PUBLIC_BIDS_EEG.name
    assert _table_text(panel, 0, 6) == "Labels (1)"
