"""Drive the public fixture wizard through its visible dialogs and controls."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, Literal

import pytest
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QMessageBox,
    QPushButton,
    QWidget,
)
from pytestqt.exceptions import TimeoutError as QtBotTimeoutError
from pytestqt.qtbot import QtBot

from scripts.validation.fetch_public_eeg_fixtures import (
    FIXTURE_GROUPS,
    fixture_file_is_valid,
    resolve_public_fixture_dir,
)
from tests.integration.ui.data_import_wizard_harness import (
    STEP_TITLES,
    capture_teacher_ui,
    choose_eeg_source,
    complete_bbci_internal_event_choices,
    complete_event_values,
    complete_openneuro_event_values,
    complete_required_metadata,
    confirm_dataset_resources,
    continue_bids_subjects,
    fail_with_runtime_state,
    left_click,
    replace_line_edit_text,
    select_combo_data,
    visible_step_text,
)
from tests.integration.ui.data_import_wizard_harness import (
    wait_for_import_publication as _wait_for_applied_interpretation,
)
from tests.integration.ui.modal_helpers import visible_modal_dialog
from XBrainLab.backend.application.state import ApplicationStateSnapshot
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

PUBLIC_ROOT = resolve_public_fixture_dir()
REQUIRE_REAL_FIXTURES = (
    os.environ.get("XBRAINLAB_REQUIRE_REAL_FIXTURES", "").strip() == "1"
)


@dataclass(kw_only=True)
class _WizardDriver:
    timer: QTimer = field(default_factory=QTimer, init=False)
    source_picker: str = "files"
    skip_labels: bool = False
    restore_labels: bool = False
    resolve_bids_values: bool = False
    openneuro_field: Literal["value", "trial_type"] | None = None
    bbci_picker: QtBot | None = None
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
    last_surface_key: tuple[int, int] | None = None
    last_heartbeat_at: float = field(default_factory=time.monotonic)
    max_heartbeat_gap_seconds: float = 0.0
    max_heartbeat_gap_context: str = ""
    last_progress_at: float = field(default_factory=time.monotonic)
    last_progress_key: tuple[object, ...] | None = None
    initial_decision: str | None = None
    fresh_review_decisions: list[str] = field(default_factory=list)
    fresh_review_action_items: list[tuple[str, str, str]] = field(default_factory=list)
    fresh_pre_confirm_state: tuple[int, bool] | None = None
    runtime: Any | None = None

    @property
    def fresh_review_count(self) -> int:
        return len(self.fresh_review_decisions)

    def start(self) -> None:
        # Leave an event-loop turn for popups, geometry and async delivery.
        self.timer.timeout.connect(self._poll)
        self.timer.start(20 if self.openneuro_field == "value" else 25)

    def run_until_blocked(
        self, qtbot: Any, panel: DatasetPanel, started: Event
    ) -> None:
        """Pause automation at the test's blocking worker to let the test cancel."""
        self.start()
        try:
            left_click(panel.sidebar.import_btn)
            qtbot.waitUntil(
                lambda: bool(self.errors) or started.is_set(), timeout=45_000
            )
            assert self.errors == []
        finally:
            self.timer.stop()

    def _poll(self) -> None:
        now = time.monotonic()
        gap = now - self.last_heartbeat_at
        if gap > self.max_heartbeat_gap_seconds:
            self.max_heartbeat_gap_seconds = gap
            self.max_heartbeat_gap_context = f"phase={self.phase}"
        self.last_heartbeat_at = now
        modal = visible_modal_dialog()
        try:
            self._check_progress(modal)
            if isinstance(modal, EegSourceChooserDialog):
                choose_eeg_source(modal, self.source_picker)
            elif isinstance(modal, BidsSubjectSelectionDialog):
                continue_bids_subjects(modal, self.trace)
            elif isinstance(modal, QMessageBox):
                confirm_dataset_resources(modal, self.trace)
            elif isinstance(modal, DataInterpretationPreviewDialog):
                if modal is not self.dialog:
                    self._observe_dialog(modal)
                _advance_wizard(self, modal)
        except Exception as exc:
            self.errors.append(f"{type(exc).__name__}: {exc}")
            self.timer.stop()
            if isinstance(modal, QDialog):
                modal.reject()

    def _check_progress(self, modal: QWidget | None) -> None:
        now = time.monotonic()
        key = (
            self.phase,
            self.dialog_count,
            self.awaiting_label_field_refresh,
            type(modal).__name__,
        )
        if key != self.last_progress_key:
            self.last_progress_key = key
            self.last_progress_at = now
        # Public EEGLAB reads have no row-level progress after Confirm.
        limit = 240.0 if self.phase >= len(STEP_TITLES) else 60.0
        if now - self.last_progress_at > limit:
            raise AssertionError(
                f"Wizard stalled for {limit:.0f}s at phase={self.phase}, "
                f"dialog_count={self.dialog_count}, awaiting_refresh={self.awaiting_label_field_refresh}, "
                f"modal={type(modal).__name__}, trace={self.trace!r}"
            )

    def _observe_dialog(self, modal: DataInterpretationPreviewDialog) -> None:
        can_refresh_labels = (
            self.openneuro_field == "trial_type" or self.resolve_bids_internal_events
        )
        if self.dialog is None:
            self.initial_decision = str(modal.decision)
        elif (
            can_refresh_labels and self.phase == 3 and self.awaiting_label_field_refresh
        ):
            self.awaiting_label_field_refresh = False
            self.trace.append("label field preview refreshed")
        else:
            # A second confirmation can follow a revised PhysioNet mapping.
            review = len(STEP_TITLES) - 1
            repeat_allowed = (
                self.revised_physionet_review and self.fresh_review_count == 1
            )
            refreshed = can_refresh_labels and not self.awaiting_label_field_refresh
            if not (
                self.phase in {review, review + 1}
                and (self.fresh_review_count == 0 or repeat_allowed)
                and not self.expect_blocked
                and modal.step_stack.currentIndex() == review
                and (
                    self.dialog_count == 1
                    or (
                        self.dialog_count == 2
                        and (self.revised_physionet_review or refreshed)
                    )
                )
            ):
                raise AssertionError(
                    f"Unexpected wizard at phase={self.phase}, fresh_review_count={self.fresh_review_count}, "
                    f"expect_blocked={self.expect_blocked}, step={modal.step_stack.currentIndex()}, "
                    f"dialog_count={self.dialog_count}"
                )
            self._record_review(modal)
        self.dialog = modal
        self.dialog_count += 1

    def _record_review(self, modal: DataInterpretationPreviewDialog) -> None:
        if self.phase == len(STEP_TITLES):
            assert self.trace[-1] == "confirm and import"
            self.trace[-1] = "confirm changed review"
            self.phase -= 1
        self.fresh_review_decisions.append(str(modal.decision))
        self.fresh_review_action_items = [
            (item.issue, item.severity, item.target_step)
            for item in modal.review._validation_review.action_items
        ]
        if self.bbci_picker is not None:
            self.trace.append("fresh BBCI review")
        elif self.resolve_bids_values or self.openneuro_field:
            self.trace.append("fresh BIDS review")
        else:
            self.trace.append("fresh review")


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


def _use_internal_classes(
    modal: DataInterpretationPreviewDialog,
    codes: tuple[str, str],
    names: tuple[str, str],
) -> None:
    for code in codes:
        button = next(
            button
            for button in modal.findChildren(QPushButton)
            if button.property("event_code") == code
            and button.text() == "Use for training"
        )
        modal.scroll_area.ensureWidgetVisible(button)
        left_click(button)
    _edit_class_names(modal, names)


def _edit_class_names(modal, names, *, previous=None):
    table = modal.findChild(QFrame, "DataImportInternalLabelsTable")
    assert table is not None
    selectors = [item for item in table.findChildren(QComboBox) if item.isEditable()]
    assert len(selectors) == len(names)
    if previous is not None:
        assert [c.currentText() for c in selectors] == previous
    for selector, name in zip(selectors, names, strict=True):
        editor = selector.lineEdit()
        assert editor is not None
        modal.scroll_area.ensureWidgetVisible(editor)
        replace_line_edit_text(editor, name)
        QtBot.keyClick(editor, Qt.Key.Key_Tab)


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
    if not visible_step_text(dialog).strip():
        raise AssertionError(f"{expected_title} rendered no visible step text.")
    if not dialog.cancel_button.isVisibleTo(dialog):
        raise AssertionError(f"{expected_title} did not expose Cancel.")
    if expected_index == len(STEP_TITLES) - 1:
        if not dialog.apply_button.isVisibleTo(dialog):
            raise AssertionError("Review and Import did not expose Confirm and Import.")
    elif not dialog.next_button.isVisibleTo(dialog):
        raise AssertionError(f"{expected_title} did not expose Next.")


def _drive_match_labels(
    driver: _WizardDriver, modal: DataInterpretationPreviewDialog
) -> None:
    """Advance only after any source or column refresh has returned to this step."""
    if driver.resolve_physionet_internal_events:
        assert not modal.get_result()["choices"].get("run_event_mappings")
        _use_internal_classes(modal, ("T1", "T2"), ("A", "B"))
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
        if not modal.match.internal.payload:
            assert not driver.awaiting_label_field_refresh
            select_combo_data(modal.match.label_source_mode_combo, "internal_events")
            assert modal.next_button.isEnabled(), (
                "Internal source refresh is unreachable"
            )
            assert modal.next_button.text() == "Refresh label preview"
            assert not modal.match.internal.events.roles, (
                "External fields presented as internal events"
            )
            capture_teacher_ui(modal, "bids-internal-source-refresh.png")
            driver.awaiting_label_field_refresh = True
            driver.trace.append("refresh internal label source")
            left_click(modal.next_button)
            return
        _use_internal_classes(
            modal, ("Stimulus/S  1", "Stimulus/S  2"), ("alpha", "beta")
        )
        driver.trace.append("review BIDS internal events")
        capture_teacher_ui(modal, "bids-embedded-labels.png")
    if driver.bbci_picker is not None:
        complete_bbci_internal_event_choices(driver.bbci_picker, modal)
        driver.trace.append("review BBCI internal events")
    if driver.openneuro_field == "value":
        assert modal.match.placement.rule_label_field_combo.currentData() == "value"
        driver.trace.append("accept recommended label field value")
        left_click(modal.match.placement.placement_method_buttons["time_field"])
        select_combo_data(modal.match.placement.time_field_combo, "onset")
        complete_openneuro_event_values(modal)
        driver.trace.append("review OpenNeuro event values")
    elif driver.openneuro_field == "trial_type":
        if (
            driver.dialog_count == 1
            and not driver.awaiting_label_field_refresh
            and modal.match.placement.rule_label_field_combo.currentData()
            != "trial_type"
        ):
            select_combo_data(
                modal.match.placement.rule_label_field_combo,
                "trial_type",
            )
            driver.awaiting_label_field_refresh = True
            driver.trace.append("select label field trial_type")
            left_click(modal.next_button)
            return
        assert (
            modal.match.placement.rule_label_field_combo.currentData() == "trial_type"
        )
        complete_event_values(
            modal,
            {
                "response": ("response", "ignore", ""),
                "stimulus": ("stimulus", "class", "stimulus"),
            },
            scroll_to_use=True,
        )
        driver.trace.append("review OpenNeuro trial_type values")
    if driver.resolve_bids_values:
        if modal.match.label_source_mode_combo.currentData() != "loaded_label_files":
            select_combo_data(modal.match.label_source_mode_combo, "loaded_label_files")
        complete_event_values(
            modal,
            {
                "show_stimulus": ("stimulus", "class", "show stimulus"),
                "start_experiment": ("system", "ignore", ""),
            },
            ordered=True,
        )
        driver.trace.append("review BIDS event values")
    driver.phase = 4
    left_click(modal.next_button)


def _advance_wizard(
    driver: _WizardDriver, modal: DataInterpretationPreviewDialog
) -> None:
    if driver.phase >= len(STEP_TITLES):
        return
    _assert_step_surface(modal, driver.phase)
    surface_key = (driver.dialog_count, driver.phase)
    if driver.last_surface_key != surface_key:
        driver.trace.append(STEP_TITLES[driver.phase])
        driver.last_surface_key = surface_key

    if driver.phase == 3:
        _drive_match_labels(driver, modal)
    elif driver.phase == 4:
        _drive_review(driver, modal)
    else:
        if driver.phase == 1 and (driver.skip_labels or driver.restore_labels):
            driver.phase = 2
            _drive_skip_labels(driver, modal)
            return
        if driver.phase == 2:
            complete_required_metadata(modal)
        driver.phase += 1
        left_click(modal.next_button)


def _drive_skip_labels(
    driver: _WizardDriver, modal: DataInterpretationPreviewDialog
) -> None:
    assert modal.labels.skip_labels_btn.isVisibleTo(modal), (
        "Missing Continue without labels"
    )
    left_click(modal.labels.skip_labels_btn)
    assert modal.get_result()["choices"].get("skip_labels")
    driver.trace.append("continue without labels")
    if not driver.restore_labels:
        return
    _assert_step_surface(modal, 2)
    left_click(modal.back_button)
    _assert_step_surface(modal, 1)
    assert modal.labels.skip_labels_btn.text() == "Use labels"
    left_click(modal.labels.skip_labels_btn)
    _assert_step_surface(modal, 1)
    assert not modal.get_result()["choices"].get("skip_labels")
    driver.trace.append("restore labels")
    left_click(modal.next_button)


def _drive_review(
    driver: _WizardDriver, modal: DataInterpretationPreviewDialog
) -> None:
    if driver.expect_blocked:
        assert not modal.apply_button.isEnabled(), (
            f"Blocked BIDS review enabled Apply: submission={modal.review.render().submission!r}, "
            f"choices={modal.get_result()['choices']!r}, actions={modal.preview.get('action_items')!r}"
        )
        driver.blocked_reasons = [
            str(reason)
            for reason in modal.validation_decision.get("blocked_reasons", [])
        ]
        assert any("events.tsv" in reason for reason in driver.blocked_reasons), (
            driver.blocked_reasons
        )
        driver.trace.append("cancel blocked review")
        driver.phase = len(STEP_TITLES)
        left_click(modal.cancel_button)
        return
    if (
        driver.revise_physionet_review
        and driver.fresh_review_count == 1
        and not driver.revised_physionet_review
    ):
        assert driver.runtime is not None
        assert driver.runtime.get_view_publication().state.raw.count == 0
        left_click(modal.back_button)
        assert modal.step_stack.currentIndex() == 3
        _edit_class_names(modal, ("B", "A"), previous=["A", "B"])
        driver.revised_physionet_review = True
        driver.trace.append("revise reviewed internal classes to B/A")
        left_click(modal.next_button)
        return

    assert modal.apply_button.isEnabled(), (
        f"Reviewed import disabled Apply: submission={modal.review.render().submission!r}, "
        f"decision={modal.validation_decision!r}"
    )
    if driver.fresh_review_count:
        if driver.skip_labels:
            left_click(modal.back_button)
            assert modal.step_stack.currentIndex() == 3
            assert modal.next_button.isEnabled()
            assert modal.next_button.text() == "Next: Review and Import"
            assert modal.get_result()["choices"]["skip_labels"]
            left_click(modal.next_button)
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
            assert driver.fresh_pre_confirm_state == (0, False), (
                "Fresh Review mutated before Confirm"
            )
    if driver.openneuro_field == "value":
        assert driver.fresh_review_count == 1
        capture_teacher_ui(modal, "openneuro-review-and-import.png")
    driver.trace.append("confirm and import")
    driver.phase = len(STEP_TITLES)
    left_click(modal.apply_button)


def _import_and_wait(qtbot, driver, runtime, panel, *, timeout=45000, expected_rows=1):
    driver.start()
    left_click(panel.sidebar.import_btn)
    _wait_for_applied_interpretation(
        qtbot, driver, runtime, panel, timeout=timeout, expected_rows=expected_rows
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
        fail_with_runtime_state(driver, panel, "blocked review cancel timed out")
    finally:
        driver.timer.stop()
    assert driver.errors == []
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=10_000,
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


def _choose_folders(monkeypatch, first: Path, *retries: Path):
    """Reopen the same folder unless a retry selects a different source."""
    choices = iter((first, *retries))
    calls = []

    def choose(_parent, title, _directory, **_kwargs):
        calls.append(title)
        return str(next(choices) if retries else first)

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", staticmethod(choose))
    return calls
