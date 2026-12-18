"""Bounded real-fixture acceptance for the user-facing Data Import wizard."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Literal

import mne
import numpy as np
import pytest
from PyQt6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QLabel,
)

from tests.integration.data_interpretation_support import (
    MNE_BIDS_ROOT as PUBLIC_BIDS_ROOT,
)
from tests.integration.data_interpretation_support import (
    execute_ok,
)
from tests.integration.ui.data_import_wizard_harness import (
    build_dataset_panel,
    install_file_chooser,
)
from tests.interpretation_choices import embedded_run_choices
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CreateEpochCommand,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
    get_application_service,
)
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)

from .data_import_public_driver import (
    PUBLIC_ROOT,
    _choose_folders,
    _import_and_wait,
    _require_manifest_group,
    _table_text,
    _WizardDriver,
)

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

pytestmark = [
    pytest.mark.optional_public_fixture,
    pytest.mark.usefixtures("allow_real_modals"),
]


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
    assert isinstance(source_ids, dict)
    t1, t2 = source_ids.get("T1"), source_ids.get("T2")
    assert t1 is not None and t2 is not None and t1 != t2
    selected = np.isin(source_events[:, 2], [t1, t2])
    expected_events = source_events[selected]
    names = ("B", "A") if revise_multiple else ("A", "B")
    expected_classes = [
        names[0] if event[2] == t1 else names[1] for event in expected_events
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
    host, panel, runtime = build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    driver = _WizardDriver(
        resolve_physionet_internal_events=True,
        revise_physionet_review=revise_multiple,
        runtime=runtime,
    )
    _import_and_wait(qtbot, driver, runtime, panel, expected_rows=len(selected_files))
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


def _review_inputs(service, source, choices):
    scan = execute_ok(
        service, ScanSourceCommand(source_path=str(source), source_hint="file")
    )
    preview = execute_ok(service, PreviewInterpretationCommand(choices=choices))
    validation = execute_ok(service, ValidateInterpretationCommand())
    return (
        scan.diagnostics["scan_result"],
        preview.diagnostics["preview"],
        validation.diagnostics["validation_decision"],
    )


def test_physionet_r04_staged_review_restores_t1_t2_choices(qtbot: Any) -> None:
    """The real PhysicalMI-shaped preview must rehydrate a cancelled T1/T2 draft."""
    _require_manifest_group("physionet-edf-motor")
    service = ApplicationService()
    class_map = {"T1": "left fist", "T2": "right fist"}
    staged_choices = embedded_run_choices(PHYSIONET_MOTOR_EDF.name, class_map)
    try:
        scan, preview, decision = _review_inputs(service, PHYSIONET_MOTOR_EDF, {})
        dialog = DataInterpretationPreviewDialog(
            scan_result=scan,
            preview=preview,
            validation_decision=decision,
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
            for label in dialog.review.review_actions_panel.findChildren(QLabel)
            if label.text().strip()
        )
        assert "Cannot import yet" not in action_text

        dialog._go_to_step(dialog._step_titles.index("Match Labels"))
        qtbot.wait(0)
        table = dialog.match.internal.event_group.findChild(
            QFrame, "DataImportInternalLabelsTable"
        )
        assert table is not None and table.isVisibleTo(dialog)
        grid = table.layout()
        assert isinstance(grid, QGridLayout)
        visible_classes = {}
        for row in range(1, grid.rowCount()):
            event_item = grid.itemAtPosition(row, 0)
            name_item = grid.itemAtPosition(row, 3)
            assert event_item is not None and name_item is not None
            event, selector = event_item.widget(), name_item.widget()
            assert isinstance(event, QLabel) and isinstance(selector, QComboBox)
            visible_classes[event.text()] = selector.currentText()
        assert visible_classes == {"T1": "Left fist", "T2": "Right fist"}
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
    chooser_calls = install_file_chooser(monkeypatch, BBCI_GDF)
    host, panel, runtime = build_dataset_panel(qtbot)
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

    driver = _WizardDriver(
        bbci_picker=qtbot,
        runtime=runtime,
    )
    _import_and_wait(qtbot, driver, runtime, panel, timeout=60_000)

    publication = runtime.get_view_publication()
    state = publication.state
    assert chooser_calls == ["Choose EEG files"]
    assert driver.errors == []
    assert driver.dialog_count == 2
    assert driver.fresh_review_count == 1
    assert driver.initial_decision == "needs_confirmation"
    assert driver.fresh_review_decisions == ["safe"]
    assert driver.fresh_review_action_items == []
    assert driver.fresh_pre_confirm_state == (0, False)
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
        scan, preview, decision = _review_inputs(service, BBCI_GDF, incomplete_choices)
        assert decision["decision"] == "needs_confirmation"
        assert not service.get_view_publication().state.interpretation.has_applied_interpretation

        dialog = DataInterpretationPreviewDialog(
            scan_result=scan,
            preview=preview,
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
    ("group", "source", "eeg", "total", "events", "summary"),
    [
        ("physionet-edf-rest", PHYSIONET_REST_EDF, None, 1, ("T0",), "Events (1)"),
        (
            "physionet-edf-motor",
            PHYSIONET_MOTOR_EDF,
            None,
            30,
            ("T0", "T1", "T2"),
            "Events (30)",
        ),
        (
            "bbci-gdf",
            BBCI_GDF,
            None,
            2560,
            ("768", "769", "770", "781", "783", "785"),
            "Events (2560)",
        ),
        ("sccn-eeglab", SCCN_EEGLAB_SET, None, 154, ("rt", "square"), "Events (154)"),
        ("mne-testing-cnt", MNE_CNT, None, 6, ("0", "109", "7"), "Events (6)"),
        ("mne-testing-brainvision", MNE_BRAINVISION, None, 0, (), "No events"),
        ("chbmit-chb01", CHBMIT_ROOT, CHBMIT_EDF, 0, (), "No events"),
        ("sleep-edfx-st7011", SLEEP_EDFX_ROOT, SLEEP_EDFX_PSG, 0, (), "No events"),
    ],
)
def test_public_recording_wizard_applies_only_eeg_without_labels(
    qtbot, monkeypatch, group, source, eeg, total, events, summary
):
    """Folder context files must remain outside the applied recording."""
    _require_manifest_group(group)
    folder = eeg is not None
    calls = (
        _choose_folders(monkeypatch, source)
        if folder
        else install_file_chooser(monkeypatch, source)
    )
    _host, panel, runtime = build_dataset_panel(qtbot)
    assert runtime.get_view_publication().state.raw.count == 0
    driver = _WizardDriver(
        skip_labels=True, source_picker="folder" if folder else "files", runtime=runtime
    )
    _import_and_wait(
        qtbot, driver, runtime, panel, timeout=60_000 if folder else 45_000
    )
    assert calls == ["Choose EEG folder" if folder else "Choose EEG files"]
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
    recording = eeg or source
    assert state.raw.files == [recording.name]
    assert state.raw.event_total == total
    assert state.raw.unique_events == list(events)
    assert state.active_dataset.has_raw_data is True
    assert interpretation.has_applied_interpretation is True
    assert interpretation.source_kind == ("folder" if folder else "file")
    assert interpretation.class_map == {}
    if folder:
        assert interpretation.label_carriers == []
    assert interpretation.epoch_handoff["supervised_ready"] is False
    assert interpretation.epoch_handoff["supervised_blocker_codes"] == [
        "missing_class_labels"
    ]
    assert panel.data_surface.currentWidget() is panel.table
    assert panel.table.rowCount() == 1
    assert _table_text(panel, 0, 0) == recording.name
    assert _table_text(panel, 0, 6) == summary


def _import_openneuro(qtbot, monkeypatch, field: Literal["value", "trial_type"]):
    _require_manifest_group("openneuro-ds003061-p300")
    chooser_calls = _choose_folders(monkeypatch, OPENNEURO_P300_ROOT)
    _host, panel, runtime = build_dataset_panel(qtbot)

    driver = _WizardDriver(source_picker="folder", openneuro_field=field)
    _import_and_wait(
        qtbot,
        driver,
        runtime,
        panel,
        timeout=300_000,
        expected_rows=3,
    )

    assert chooser_calls == ["Choose EEG folder"]
    assert driver.phase == 5
    return driver, _host, panel, runtime


def test_openneuro_p300_import_bids_uses_recommended_value_field_and_applies(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user can choose the public BIDS root and review its real label values."""
    driver, _host, panel, runtime = _import_openneuro(qtbot, monkeypatch, "value")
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
    driver, _host, panel, runtime = _import_openneuro(qtbot, monkeypatch, "trial_type")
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
    _choose_folders(monkeypatch, source)
    host, panel, runtime = build_dataset_panel(qtbot)
    driver = _WizardDriver(skip_labels=True, source_picker="folder", runtime=runtime)
    _import_and_wait(qtbot, driver, runtime, panel)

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
    assert isinstance(working_raw, mne.io.BaseRaw)
    samples = working_raw.get_data()
    assert isinstance(samples, np.ndarray)
    before = samples.copy()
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
    _choose_folders(monkeypatch, source)
    host, panel, runtime = build_dataset_panel(qtbot)
    driver = _WizardDriver(
        source_picker="folder", resolve_bids_internal_events=True, runtime=runtime
    )
    _import_and_wait(qtbot, driver, runtime, panel)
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
