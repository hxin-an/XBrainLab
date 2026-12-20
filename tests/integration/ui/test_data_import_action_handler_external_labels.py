"""Real Qt gate for the DatasetActionHandler external-label wizard path."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import mne
import numpy as np
import pytest
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QLabel,
    QMessageBox,
    QPushButton,
)
from scipy.io import loadmat, savemat

from tests.integration.ui.data_import_wizard_harness import (
    SuggestedLabelWizardDriver,
    build_dataset_panel,
    choose_eeg_source,
    complete_event_values,
    confirm_dataset_resources,
    install_file_chooser,
    left_click,
    select_combo_data,
    wait_for_import_publication,
)
from tests.integration.ui.modal_helpers import visible_modal_dialog
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CreateEpochCommand,
    ReloadInterpretationRecipeCommand,
    ValidateInterpretationCommand,
    get_application_service,
)
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)
from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (
    EegSourceChooserDialog,
)
from XBrainLab.ui.panels.dataset.panel import DatasetPanel

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "data"
GDF_PATH = FIXTURE_ROOT / "A01T.gdf"
LABEL_PATH = FIXTURE_ROOT / "label" / "A01T.mat"
EXPECTED_CLASS_MAP = {
    "1": "left hand",
    "2": "right hand",
    "3": "feet",
    "4": "tongue",
}
EXPECTED_TARGET_EVENT_CODES = {"769", "770", "771", "772"}
pytestmark = pytest.mark.usefixtures("allow_real_modals")


def _assert_label_count(panel: DatasetPanel) -> None:
    labels = panel.table.item(0, 6)
    assert labels is not None and labels.text() == "Labels (288)"


def _source_cues(source: mne.io.BaseRaw) -> np.ndarray:
    """Read the source independently of the product's reviewed label plan."""
    events, event_ids = mne.events_from_annotations(source, verbose=False)
    assert isinstance(event_ids, dict)
    assert event_ids.keys() >= EXPECTED_TARGET_EVENT_CODES
    selected_ids = {
        value
        for code, value in event_ids.items()
        if code in EXPECTED_TARGET_EVENT_CODES
    }
    cues = events[np.isin(events[:, 2], list(selected_ids))]
    assert len(cues) == 288
    return cues


def _assert_external_labels_and_epochs(
    service: ApplicationService, eeg_path: Path, label_path: Path
) -> None:
    """Verify UI-derived choices against source cue times and the MAT sequence."""
    with mne.io.read_raw_gdf(eeg_path, verbose=False) as source:
        cues = _source_cues(source)
        label_codes = loadmat(label_path)["classlabel"].ravel().astype(int)
        assert len(label_codes) == len(cues)
        expected_classes = [EXPECTED_CLASS_MAP[str(code)] for code in label_codes]
        raw = service.study.loaded_data_list[0]
        events, event_ids = raw.get_event_list()
        names = {value: key for key, value in event_ids.items()}
        np.testing.assert_array_equal(events[:, 0], cues[:, 0])
        assert [names[event[2]] for event in events] == expected_classes

        # GDF rejected-trial markers must still exclude overlapping epochs.
        # Use an independent MNE reference, not the imported hint or its result.
        source.annotations.rename({"1023": "BAD_rejected_trial"})
        reference_events = cues.copy()
        reference_events[:, 2] = label_codes
        reference = mne.Epochs(
            source,
            reference_events,
            event_id={name: int(code) for code, name in EXPECTED_CLASS_MAP.items()},
            tmin=0.0,
            tmax=0.25,
            baseline=None,
            picks=[0],
            preload=True,
            verbose=False,
        )
        assert 0 < len(reference) < len(cues)
        result = service.execute(CreateEpochCommand(t_min=0.0, t_max=0.25))
        assert result.ok, result.message
        epochs = service.study.preprocessed_data_list[0].get_mne()
        assert isinstance(epochs, mne.BaseEpochs)
        np.testing.assert_array_equal(epochs.events[:, 0], reference.events[:, 0])
        epoch_names = {value: key for key, value in epochs.event_id.items()}
        assert [epoch_names[event[2]] for event in epochs.events] == [
            expected_classes[index] for index in reference.selection
        ]


@dataclass
class _WizardDriver:
    timer: QTimer = field(default_factory=QTimer)
    dialogs: list[DataInterpretationPreviewDialog] = field(default_factory=list)
    trace: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    phase: str = "choose EEG"

    def start(self, *steps: Callable[[DataInterpretationPreviewDialog], None]) -> None:
        """Each outer rescan must present a different wizard and close it once."""

        def poll() -> None:
            modal = visible_modal_dialog()
            try:
                if isinstance(modal, EegSourceChooserDialog):
                    choose_eeg_source(modal, "files")
                elif isinstance(modal, QMessageBox):
                    confirm_dataset_resources(modal, self.trace)
                elif isinstance(modal, DataInterpretationPreviewDialog):
                    assert modal not in self.dialogs
                    assert len(self.dialogs) < len(steps), (
                        "Unexpected additional review"
                    )
                    respond = steps[len(self.dialogs)]
                    self.phase = respond.__name__
                    self.dialogs.append(modal)
                    respond(modal)
                    assert not modal.isVisible(), (
                        f"{self.phase} did not close the wizard"
                    )
                    if len(self.dialogs) == len(steps):
                        self.phase = "submitted"
            except Exception as exc:
                self.errors.append(f"{self.phase}: {exc!r}")
                self.timer.stop()
                if isinstance(modal, QDialog):
                    modal.reject()

        self.timer.timeout.connect(poll)
        self.timer.start(5)

    def click(self, button, action=None):
        assert button.isEnabled()
        self.trace.append(action or button.text())
        left_click(button)


def _confirm_import(modal, driver, *, save_recipe: bool | None = None, action=None):
    assert modal.step_stack.currentIndex() == 4
    assert modal.decision == "safe" and not modal.validation_decision.get(
        "action_items"
    ), modal.validation_decision
    assert modal.apply_button.isVisibleTo(modal)
    assert modal.apply_button.isEnabled(), modal.review.render().submission
    check = modal.review.save_recipe_check
    if save_recipe and not check.isChecked():
        driver.click(check, "Save recipe")
    if save_recipe is not None:
        assert check.isChecked() is save_recipe
    driver.click(modal.apply_button, action)


def _complete_visible_external_label_controls(
    dialog: DataInterpretationPreviewDialog,
) -> None:
    dialog.scroll_area.ensureWidgetVisible(dialog.match.label_source_mode_combo)
    select_combo_data(
        dialog.match.label_source_mode_combo,
        "loaded_label_files",
    )

    target_checks = {
        str(check.property("event_code")): check
        for check in dialog.findChildren(QCheckBox)
        if check.objectName() == "DataImportTargetEventCheckbox"
    }
    if not set(target_checks).issuperset(EXPECTED_TARGET_EVENT_CODES):
        raise AssertionError(
            "Match Labels did not expose all checked-in GDF class event controls."
        )
    for event_code, check in target_checks.items():
        expected = event_code in EXPECTED_TARGET_EVENT_CODES
        if check.isChecked() != expected:
            dialog.scroll_area.ensureWidgetVisible(check)
            left_click(check)

    editor = dialog.match.event_value_editor
    if editor is None or not editor.isVisibleTo(dialog):
        raise AssertionError(
            "Match Labels did not expose event-value decisions: "
            f"source={dialog.match.label_source_mode_combo.currentData()!r}, "
            f"field={dialog.match.placement.rule_label_field_combo.currentData()!r}, "
            f"fallback={dialog.match.label_table_fallback_reason_label.text()!r}, "
            f"plans={dialog.match._event_value_carrier_plans()!r}, "
            f"scan_sources={dialog.scan_result.get('label_sources')!r}, "
            f"scan_carriers={dialog.scan_result.get('label_carriers')!r}, "
            "preview_carriers="
            f"{dialog.preview.get('label_carrier_preview')!r}."
        )
    labels = editor.findChildren(QLabel, "DataImportValueDecisionValue")
    assert [label.text() for label in labels] == list(EXPECTED_CLASS_MAP)
    complete_event_values(
        dialog,
        {
            code: ("stimulus", "class", name)
            for code, name in EXPECTED_CLASS_MAP.items()
        },
        ordered=True,
    )


def _start_wizard_driver(*, save_recipe: bool, restore_labels: bool) -> _WizardDriver:
    driver = _WizardDriver()

    def select_label(modal):
        assert modal.step_stack.currentIndex() == 0
        driver.click(modal.next_button)
        assert modal.step_stack.currentIndex() == 1
        assert modal.labels.add_label_file_btn.isVisibleTo(modal)
        if restore_labels:
            left_click(_visible_button(modal, "Remove file"))
        driver.click(modal.labels.add_label_file_btn, "Load label file")
        driver.click(
            modal.labels.skip_labels_btn if restore_labels else modal.next_button
        )

    def restore_skipped(modal):
        assert modal.step_stack.currentIndex() == 2
        _complete_metadata(modal)
        left_click(modal.back_button)
        assert modal.labels.skip_labels_btn.text() == "Use labels"
        driver.click(modal.labels.skip_labels_btn)

    def review_metadata(modal):
        if restore_labels:
            assert modal.step_stack.currentIndex() == 1
            assert _visible_label_source_titles(modal) == [LABEL_PATH.name]
            driver.click(modal.next_button)
            item = modal.file_tree.topLevelItem(0)
            assert item is not None and item.text(1) == "A01"
            assert item.text(3) == "motor-imagery"
        else:
            _complete_metadata(modal)
        assert modal.step_stack.currentIndex() == 2
        driver.trace.append("complete Review Metadata controls")
        driver.click(modal.next_button)
        assert modal.step_stack.currentIndex() == 3
        assert modal.match.label_source_mode_combo.currentData() == "loaded_label_files"
        _complete_visible_external_label_controls(modal)
        driver.trace.append("complete Match Labels controls")
        driver.click(modal.next_button)

    def confirm(modal):
        _confirm_import(modal, driver, save_recipe=save_recipe)

    driver.start(
        select_label,
        *([restore_skipped] if restore_labels else []),
        review_metadata,
        confirm,
    )
    return driver


def _visible_label_source_titles(
    dialog: DataInterpretationPreviewDialog,
) -> list[str]:
    return [
        label.text()
        for label in dialog.findChildren(QLabel, "DataImportSourceTitle")
        if label.isVisibleTo(dialog)
    ]


def _visible_button(
    dialog: DataInterpretationPreviewDialog,
    text: str,
) -> QPushButton:
    matches = [
        button
        for button in dialog.findChildren(QPushButton)
        if button.text() == text and button.isVisibleTo(dialog)
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"Expected one visible {text!r} button, found {len(matches)}."
        )
    return matches[0]


def _complete_metadata(dialog: DataInterpretationPreviewDialog) -> None:
    metadata_item = dialog.file_tree.topLevelItem(0)
    if metadata_item is None:
        raise AssertionError("Review Metadata did not expose the selected EEG file.")
    metadata_item.setText(1, "A01")
    metadata_item.setText(3, "motor-imagery")
    if dialog.file_tree.has_missing_subject():
        raise AssertionError("Required metadata remains incomplete.")


def _start_label_source_lifecycle_driver(label: Path) -> _WizardDriver:
    """Drive add/remove/re-add through the outer asynchronous rescan loop."""
    driver = _WizardDriver()

    def add(modal):
        assert modal.step_stack.currentIndex() == 0
        driver.click(modal.next_button, "open Load Labels")
        assert modal.step_stack.currentIndex() == 1
        driver.click(modal.labels.add_label_file_btn, "add label")
        left_click(modal.next_button)

    def revisit(modal, action):
        assert modal.step_stack.currentIndex() == 2
        driver.click(modal.back_button, action)
        assert modal.step_stack.currentIndex() == 1
        return _visible_label_source_titles(modal)

    def remove(modal):
        titles = revisit(modal, "return to Load Labels")
        assert titles == [label.name]
        assert modal.scan_result.get("label_carriers") == [str(label)]
        driver.click(_visible_button(modal, "Remove file"), "remove label")
        assert label.name not in _visible_label_source_titles(modal)
        left_click(modal.next_button)

    def readd(modal):
        titles = revisit(modal, "return to empty Load Labels")
        assert not titles
        driver.click(modal.labels.add_label_file_btn, "re-add label")
        assert _visible_label_source_titles(modal) == [label.name]
        left_click(modal.next_button)

    def review(modal):
        titles = revisit(modal, "verify re-added label")
        assert titles == [label.name]
        assert modal.scan_result.get("label_sources") == [str(label)]
        assert modal.scan_result.get("label_carriers") == [str(label)]
        left_click(modal.next_button)
        assert modal.step_stack.currentIndex() == 2
        _complete_metadata(modal)
        left_click(modal.next_button)
        assert modal.step_stack.currentIndex() == 3
        _complete_visible_external_label_controls(modal)
        left_click(modal.next_button)

    def confirm(modal):
        _confirm_import(modal, driver, action="confirm import")

    driver.start(add, remove, readd, review, confirm)
    return driver


def _external_label_files(tmp_path: Path, *, event_table: bool = False):
    if not GDF_PATH.exists() or not LABEL_PATH.exists():
        pytest.skip("Checked-in A01T GDF/MAT fixtures are unavailable.")

    eeg_dir = tmp_path / "selected-eeg"
    label_dir = tmp_path / "external-labels"
    eeg_dir.mkdir()
    label_dir.mkdir()
    selected_gdf = eeg_dir / GDF_PATH.name
    external_label = label_dir / LABEL_PATH.name
    shutil.copyfile(GDF_PATH, selected_gdf)
    if event_table:
        # The source vector remains the independent oracle for import and replay.
        codes = loadmat(LABEL_PATH)["classlabel"].ravel()
        samples = np.arange(1, len(codes) + 1) * 100
        savemat(
            external_label,
            {"classlabel": np.column_stack((samples, np.zeros_like(codes), codes))},
        )
    else:
        shutil.copyfile(LABEL_PATH, external_label)
    return selected_gdf, external_label


def _install_file_dialogs(
    monkeypatch: pytest.MonkeyPatch,
    selected_gdf: Path,
    external_label: Path,
    recipe_path: Path,
) -> list[str]:
    chooser_calls = install_file_chooser(
        monkeypatch, selected_gdf, label=external_label
    )
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *_args, **_kwargs: (str(recipe_path), "JSON (*.json)")),
    )
    return chooser_calls


@pytest.mark.parametrize(
    ("save_recipe", "restore_labels", "event_table"),
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, False, True),
    ],
    ids=["False", "True", "restore-after-skip-rescan", "mat-event-table"],
)
def test_dataset_action_handler_imports_real_gdf_with_external_mat_labels(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    save_recipe: bool,
    restore_labels: bool,
    event_table: bool,
) -> None:
    """The visible Dataset action must publish one reviewed label import."""
    selected_gdf, external_label = _external_label_files(
        tmp_path, event_table=event_table
    )
    recipe_path = tmp_path / "import-recipe.json"
    if restore_labels:
        # Removing the auto-detected copy must survive restoring the external one.
        shutil.copyfile(LABEL_PATH, selected_gdf.parent / LABEL_PATH.name)
    source_bytes = {path: path.read_bytes() for path in (selected_gdf, external_label)}

    chooser_calls = _install_file_dialogs(
        monkeypatch, selected_gdf, external_label, recipe_path
    )

    host, panel, runtime = build_dataset_panel(qtbot)
    driver = _start_wizard_driver(
        save_recipe=save_recipe, restore_labels=restore_labels
    )

    try:
        assert panel.sidebar.import_btn.isVisibleTo(panel)
        assert panel.sidebar.import_btn.isEnabled()
        left_click(panel.sidebar.import_btn)
        wait_for_import_publication(qtbot, driver, runtime, panel, timeout=60000)
    finally:
        driver.timer.stop()
    assert driver.phase == "submitted"
    assert len(driver.dialogs) == (4 if restore_labels else 3)
    assert chooser_calls == [
        "Choose EEG files",
        "Load label file",
    ]
    expected_trace = [
        "Next: Load Labels",
        "Load label file",
        *(["Continue without labels", "Use labels"] if restore_labels else []),
        "Next: Review Metadata",
        "complete Review Metadata controls",
        "Next: Match Labels",
        "complete Match Labels controls",
        "Next: Review and Import",
    ]
    if save_recipe:
        expected_trace.append("Save recipe")
    expected_trace.append("Confirm and Import")
    assert driver.trace == expected_trace

    assert panel.data_surface.currentWidget() is panel.table
    file_item = panel.table.item(0, 0)
    assert file_item is not None and file_item.text() == selected_gdf.name
    assert file_item.data(Qt.ItemDataRole.UserRole) is None
    _assert_label_count(panel)
    assert len(host.study.loaded_data_list) == 1
    raw = host.study.loaded_data_list[0]
    events, label_map = raw.get_event_list()
    assert set(events[:, 2]) == {1, 2, 3, 4}
    assert label_map == {
        class_name: int(raw_value)
        for raw_value, class_name in EXPECTED_CLASS_MAP.items()
    }
    assert raw.is_labels_imported() is True

    publication = runtime.get_view_publication()
    interpretation = publication.state.interpretation
    assert publication.usable is True
    assert publication.state.raw.files == [GDF_PATH.name]
    assert publication.state.active_dataset.has_raw_data is True
    assert interpretation.has_applied_interpretation is True
    assert interpretation.has_recipe is save_recipe
    assert recipe_path.exists() is save_recipe
    assert interpretation.latest_interpretation_id
    assert bool(interpretation.latest_recipe_id) is save_recipe
    assert interpretation.label_sources == [str(external_label)]
    assert interpretation.label_carriers == [str(external_label)]
    assert interpretation.class_map == EXPECTED_CLASS_MAP
    assert interpretation.epoch_handoff["default_epoch_events"] == sorted(
        EXPECTED_CLASS_MAP.values(),
        key=str.casefold,
    )
    [carrier] = interpretation.label_carrier_plan
    assert carrier["path"] == str(external_label)
    assert carrier["selected_label_field"] == "classlabel"
    assert set(carrier["selected_target_event_codes"]) == EXPECTED_TARGET_EVENT_CODES

    _assert_external_labels_and_epochs(
        get_application_service(host.study), selected_gdf, LABEL_PATH
    )
    if save_recipe:
        replay = ApplicationService()
        try:
            for command in (
                ReloadInterpretationRecipeCommand(str(recipe_path)),
                ValidateInterpretationCommand(),
                ApplyInterpretationCommand(confirmed=True),
            ):
                result = replay.execute(command)
                assert result.ok, result.message
            _assert_external_labels_and_epochs(replay, selected_gdf, LABEL_PATH)
        finally:
            replay.close()
    assert {path: path.read_bytes() for path in source_bytes} == source_bytes


def test_multi_gdf_auto_detected_labels_import_without_blocked_dialog(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ordinary three-GDF path must submit its visible suggested mapping."""
    selected = [FIXTURE_ROOT / f"A0{index}T.gdf" for index in (1, 2, 3)]
    if not all(path.exists() for path in selected):
        pytest.skip("Checked-in multi-GDF fixtures are unavailable.")

    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileNames",
        staticmethod(lambda *_args, **_kwargs: ([str(path) for path in selected], "")),
    )

    host, panel, runtime = build_dataset_panel(qtbot)
    driver = SuggestedLabelWizardDriver(visible_modal_dialog)
    driver.start()
    try:
        left_click(panel.sidebar.import_btn)
        wait_for_import_publication(
            qtbot, driver, runtime, panel, timeout=60000, expected_rows=3
        )
    finally:
        driver.stop()

    assert driver.errors == []
    assert driver.unexpected_messages == []
    assert driver.phase == 5
    assert runtime.get_view_publication().state.raw.files == [
        path.name for path in selected
    ]
    expected_carriers = [
        FIXTURE_ROOT / "label" / f"{path.stem}.mat" for path in selected
    ]
    assert runtime.get_view_publication().state.interpretation.label_carriers == [
        str(path) for path in expected_carriers
    ]
    assert len(host.study.loaded_data_list) == 3
    for raw, source_path, carrier_path in zip(
        host.study.loaded_data_list, selected, expected_carriers, strict=True
    ):
        assert Path(raw.get_filepath()) == source_path
        assert raw.is_labels_imported() is True
        with mne.io.read_raw_gdf(source_path, verbose=False) as source:
            cues = _source_cues(source)
        events, event_ids = raw.get_event_list()
        codes = loadmat(carrier_path)["classlabel"].ravel()
        expected_names = [str(int(code)) for code in codes]
        names = {value: key for key, value in event_ids.items()}
        np.testing.assert_array_equal(events[:, 0], cues[:, 0])
        assert [names[event[2]] for event in events] == expected_names


def test_outer_async_review_remove_then_readd_keeps_one_real_label_source(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Remove/re-add must survive each real outer rescan without duplication."""
    selected_gdf, external_label = _external_label_files(tmp_path)
    recipe_path = tmp_path / "remove-readd-recipe.json"

    chooser_calls = _install_file_dialogs(
        monkeypatch, selected_gdf, external_label, recipe_path
    )

    _host, panel, runtime = build_dataset_panel(qtbot)
    driver = _start_label_source_lifecycle_driver(external_label)

    try:
        left_click(panel.sidebar.import_btn)
        qtbot.waitUntil(
            lambda: bool(driver.errors)
            or any(
                record.getMessage() == "Async command result callback failed"
                for record in caplog.records
            )
            or runtime.get_view_publication().state.interpretation.has_applied_interpretation,
            timeout=45_000,
        )
    finally:
        driver.timer.stop()
    callback_failures = [
        record
        for record in caplog.records
        if record.getMessage() == "Async command result callback failed"
    ]
    assert callback_failures == [], (
        "The outer label-source rescan callback crashed before completing; "
        f"phase={driver.phase}, dialogs={len(driver.dialogs)}, "
        f"trace={driver.trace!r}."
    )
    assert driver.errors == []
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=10_000,
    )

    assert driver.phase == "submitted"
    assert len(driver.dialogs) == 5
    assert chooser_calls == [
        "Choose EEG files",
        "Load label file",
        "Load label file",
    ]
    assert driver.trace == [
        "open Load Labels",
        "add label",
        "return to Load Labels",
        "remove label",
        "return to empty Load Labels",
        "re-add label",
        "verify re-added label",
        "confirm import",
    ]

    publication = runtime.get_view_publication()
    interpretation = publication.state.interpretation
    assert publication.state.raw.files == [selected_gdf.name]
    assert interpretation.has_applied_interpretation is True
    assert interpretation.label_sources == [str(external_label)]
    assert interpretation.label_carriers == [str(external_label)]
    assert len(interpretation.label_carrier_plan) == 1
    assert interpretation.label_carrier_plan[0]["path"] == str(external_label)
    qtbot.waitUntil(lambda: panel.table.rowCount() == 1, timeout=5_000)
    _assert_label_count(panel)
