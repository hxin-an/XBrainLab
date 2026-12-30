"""Cancellation, safe retry and recovery using the public BIDS wizard."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from threading import Event
from typing import Any
from weakref import ref

import pytest
from PyQt6.QtWidgets import (
    QComboBox,
    QLabel,
    QLineEdit,
    QWidget,
)

from tests.integration.data_interpretation_support import (
    MNE_BIDS_EEG,
    MNE_BIDS_EVENTS,
)
from tests.integration.data_interpretation_support import (
    MNE_BIDS_ROOT as PUBLIC_BIDS_ROOT,
)
from tests.integration.ui.data_import_wizard_harness import (
    build_dataset_panel,
    capture_teacher_ui,
    left_click,
)
from tests.integration.ui.modal_helpers import answer_dialogs, visible_modal_dialog
from XBrainLab.backend.application import (
    ApplyInterpretationCommand,
    PreviewInterpretationCommand,
    ValidateInterpretationCommand,
    get_application_service,
)
from XBrainLab.backend.application.owned_work import OwnedWorkPhase
from XBrainLab.backend.load_data import scan as data_interpretation_scan
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.dialogs.dataset.data_interpretation_loading_dialog import (
    DataInterpretationLoadingDialog,
)
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)

from .data_import_public_driver import (
    _choose_folders,
    _import_and_wait,
    _non_interpretation_state,
    _require_manifest_group,
    _table_text,
    _wait_for_blocked_cancel,
    _WizardDriver,
)

pytestmark = [
    pytest.mark.optional_public_fixture,
    pytest.mark.usefixtures("allow_real_modals"),
]


@pytest.fixture
def pause_read(monkeypatch):
    """Release one in-flight read after cancellation and still run the real reader."""
    entered, release, finished = Event(), Event(), Event()

    def pause(owner, name, *, when=None):
        read = getattr(owner, name)

        def delayed(*args, **kwargs):
            if entered.is_set() or (when is not None and not when(*args, **kwargs)):
                return read(*args, **kwargs)
            entered.set()
            if not release.wait(timeout=20):
                raise TimeoutError(f"Timed out waiting to release {name}")
            try:
                return read(*args, **kwargs)
            finally:
                finished.set()

        monkeypatch.setattr(owner, name, delayed)
        return entered, release, finished

    yield pause
    release.set()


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


def _choose_public_bids(monkeypatch):
    _require_manifest_group("mne-bids-tiny-eeg")
    _choose_folders(monkeypatch, PUBLIC_BIDS_ROOT)


def _wait_for_cancel(qtbot, service, operation_id):
    qtbot.waitUntil(
        lambda: service.get_owned_operation(operation_id).phase
        is OwnedWorkPhase.CANCELLED,
        timeout=20_000,
    )


def test_visible_bids_apply_cancel_reopens_identical_review_and_retries(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    pause_read,
) -> None:
    """The real BIDS Apply Cancel preserves and reopens its exact review."""
    _choose_public_bids(monkeypatch)
    host, panel, runtime = build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    load_started, release_load, real_load_finished = pause_read(
        service.dataset, "_read_recording"
    )
    driver = _WizardDriver(
        resolve_bids_values=True,
        source_picker="folder",
    )
    driver.run_until_blocked(qtbot, panel, load_started)

    before = runtime.get_view_publication()
    review_before = runtime.get_interpretation_review()
    expected_identity = {
        "scan_id": review_before["scan_result"]["scan_id"],
        "candidate_id": review_before["candidate"]["candidate_id"],
        "preview_id": review_before["preview"]["preview_id"],
    }
    presenter = panel.action_handler._data_interpretation.surface.presenter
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

    submitted = _observe_real_apply(monkeypatch, service)
    reopened = []

    def accept_reopened_review(modal):
        identity = {
            "scan_id": modal.scan_result["scan_id"],
            "candidate_id": modal.validation_decision["candidate_id"],
            "preview_id": modal.preview["preview_id"],
        }
        reopened.append(identity)
        editor = modal.match.event_value_editor
        assert editor is not None
        assert _event_class_controls(editor)["show_stimulus"][:2] == (
            "class",
            "show stimulus",
        )
        assert modal.apply_button.isEnabled()
        left_click(modal.apply_button)

    with answer_dialogs(
        (DataInterpretationPreviewDialog, accept_reopened_review),
        expected_result=None,
        timeout_ms=60_000,
    ):
        cancel_started_at = time.monotonic()
        left_click(panel.sidebar.import_cancel_btn)
        assert time.monotonic() - cancel_started_at <= 0.1
        release_load.set()
        qtbot.waitUntil(real_load_finished.is_set, timeout=20_000)
        _wait_for_cancel(qtbot, service, cancelled_operation_id)
        qtbot.waitUntil(lambda: bool(reopened), timeout=20_000)
    assert reopened == [expected_identity]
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
    pause_read,
    cancelled_phase: str,
) -> None:
    """Cancel before or after Preview publication, then confirm a fresh review."""
    _choose_public_bids(monkeypatch)
    host, panel, runtime = build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    target = (
        PreviewInterpretationCommand
        if cancelled_phase == "preview"
        else ValidateInterpretationCommand
    )
    revalidation_started, release_revalidation, _ = pause_read(
        service.interpretation,
        "prepare_interpretation_discovery",
        when=lambda plan: isinstance(plan.command, target),
    )
    driver = _WizardDriver(
        resolve_bids_values=True,
        source_picker="folder",
    )
    driver.run_until_blocked(qtbot, panel, revalidation_started)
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
    loading = visible_modal_dialog()
    assert isinstance(loading, DataInterpretationLoadingDialog)
    cancelled_operation_id = loading.progress_bar.property("operationId")
    assert isinstance(cancelled_operation_id, str) and cancelled_operation_id
    assert loading.cancel_button.isEnabled()
    assert not panel.sidebar.import_cancel_btn.isVisibleTo(panel)

    submitted = _observe_real_apply(monkeypatch, service)
    fresh_reviews = []
    inspected = []

    def inspect_preserved(modal):
        assert (
            modal._step_titles[modal.step_stack.currentIndex()] == "Review and Import"
        )
        editor = modal.match.event_value_editor
        assert editor is not None
        classes = _event_class_controls(editor)
        for raw_value, count in expected_counts.items():
            assert f"{count} occurrences" in classes[raw_value][2]
        assert classes["show_stimulus"][:2] == ("class", "show stimulus")
        assert modal.match.values_ready_for_recheck() is True
        actions = modal.review.review_actions_panel.findChildren(QLabel)
        assert all("Cannot import yet" not in label.text() for label in actions)
        assert modal.apply_button.isEnabled()
        assert runtime.get_view_publication() == publication_before
        assert host.study.loaded_data_list == []
        capture_teacher_ui(modal, f"bids-{cancelled_phase}-cancel-preserved-review.png")
        inspected.append(ref(modal))
        left_click(modal.apply_button)

    def confirm_fresh(modal):
        assert modal is not inspected[0]()
        assert modal.decision == "safe"
        assert modal.apply_button.isEnabled()
        assert host.study.loaded_data_list == []
        current = runtime.get_view_publication()
        assert current.generation > publication_before.generation
        candidate_id = modal.validation_decision["candidate_id"]
        assert candidate_id == current.state.interpretation.latest_candidate_id
        fresh_reviews.append((candidate_id, current.generation))
        capture_teacher_ui(modal, f"bids-{cancelled_phase}-cancel-fresh-review.png")
        left_click(modal.apply_button)

    with answer_dialogs(
        (DataInterpretationPreviewDialog, inspect_preserved),
        (DataInterpretationPreviewDialog, confirm_fresh),
        expected_result=None,
        timeout_ms=85_000,
    ):
        left_click(loading.cancel_button)
        release_revalidation.set()
        _wait_for_cancel(qtbot, service, cancelled_operation_id)
        qtbot.waitUntil(lambda: bool(inspected), timeout=20_000)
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
    pause_read,
) -> None:
    """Post-subject loading must expose one cancel and discard late metadata."""
    _choose_public_bids(monkeypatch)
    metadata_read_started, release_metadata_read, real_metadata_read_finished = (
        pause_read(
            data_interpretation_scan,
            "_bids_summary",
            when=lambda *args, **kwargs: kwargs.get("materialize") is True,
        )
    )
    host, panel, runtime = build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    before = runtime.get_view_publication()
    driver = _WizardDriver(source_picker="folder")
    driver.run_until_blocked(qtbot, panel, metadata_read_started)
    loading = visible_modal_dialog()
    assert isinstance(loading, DataInterpretationLoadingDialog)
    operation_id = loading.progress_bar.property("operationId")
    assert isinstance(operation_id, str) and operation_id
    assert loading.cancel_button.text() == "Cancel Import"
    assert loading.cancel_button.isEnabled()
    assert not panel.sidebar.import_cancel_btn.isVisibleTo(panel)

    cancel_started_at = time.monotonic()
    left_click(loading.cancel_button)
    assert time.monotonic() - cancel_started_at <= 0.1
    assert not loading.isVisible()
    release_metadata_read.set()
    qtbot.waitUntil(real_metadata_read_finished.is_set, timeout=20_000)
    _wait_for_cancel(qtbot, service, operation_id)
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=20_000,
    )
    qtbot.wait(100)
    assert runtime.get_view_publication() == before
    assert host.study.loaded_data_list == []
    assert visible_modal_dialog() is None

    retry_driver = _WizardDriver(
        source_picker="folder",
        resolve_bids_values=True,
    )
    _import_and_wait(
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
    broken_events = broken_bids_root / MNE_BIDS_EVENTS.relative_to(PUBLIC_BIDS_ROOT)
    broken_events.unlink()

    chooser_calls = _choose_folders(monkeypatch, broken_bids_root, PUBLIC_BIDS_ROOT)
    _host, panel, runtime = build_dataset_panel(qtbot)
    before = runtime.get_view_publication().state
    before_non_interpretation_state = _non_interpretation_state(before)

    blocked_driver = _WizardDriver(
        expect_blocked=True,
        source_picker="folder",
    )
    blocked_driver.start()
    left_click(panel.sidebar.import_btn)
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

    recovery_driver = _WizardDriver(
        resolve_bids_values=True,
        restore_labels=True,
        source_picker="folder",
        runtime=runtime,
    )
    _import_and_wait(qtbot, recovery_driver, runtime, panel)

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
    assert state.raw.files == [MNE_BIDS_EEG.name]
    assert state.active_dataset.has_raw_data is True
    assert interpretation.has_applied_interpretation is True
    assert interpretation.source_kind == "bids"
    assert interpretation.bids["is_bids"] is True
    assert interpretation.label_carriers == [str(MNE_BIDS_EVENTS.resolve())]
    assert interpretation.class_map == {"show_stimulus": "show stimulus"}
    assert interpretation.epoch_handoff["label_source"] == "bids_events"
    assert interpretation.epoch_handoff["default_epoch_events"] == ["show stimulus"]
    [carrier] = interpretation.label_carrier_plan
    assert carrier["path"] == str(MNE_BIDS_EVENTS.resolve())
    assert carrier["selected_label_field"] == "trial_type"
    assert carrier["selected_anchor"] == "onset"
    assert carrier["selected_duration_field"] == "duration"
    assert carrier["placement_method"] == "interval"
    assert carrier["time_model"] == "seconds"
    assert panel.data_surface.currentWidget() is panel.table
    assert _table_text(panel, 0, 0) == MNE_BIDS_EEG.name
    assert _table_text(panel, 0, 6) == "Labels (1)"
