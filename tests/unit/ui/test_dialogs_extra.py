"""Channel validation and epoch dialog behavior."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtWidgets import (
    QDialogButtonBox,
    QLabel,
    QScrollArea,
)

from XBrainLab.backend.application.epoch_context import (
    EPOCH_HINT_KEY,
    build_epoching_context,
)
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.dialogs.dataset import ChannelSelectionDialog
from XBrainLab.ui.dialogs.preprocess.epoching_dialog import EpochingDialog


class TestChannelSelectionDialog:
    def test_accept_none_selected(self, qtbot, modal_alerts):
        dlg = ChannelSelectionDialog(None, ["C3", "C4", "Cz", "Fz", "Pz", "O1", "O2"])
        qtbot.addWidget(dlg)
        dlg.show()
        dlg.set_all_checked(False)
        dlg.accept()
        assert dlg.isVisible()
        assert modal_alerts == [
            (
                dlg,
                AlertSeverity.WARNING,
                "Warning",
                "Please select at least one channel.",
            )
        ]


@dataclass
class _UncountedEvents:
    """Event names are known before sample counts are available."""

    events: dict[str, int]
    hint: dict | None = None

    def get_event_list(self):
        return None, self.events

    def get_runtime_detail(self, key):
        return self.hint if key == EPOCH_HINT_KEY else None


def _event_rows(dialog: EpochingDialog):
    table = dialog.event_list
    assert table is not None
    for row in range(table.rowCount()):
        check, name = table.item(row, 0), table.item(row, 1)
        assert check is not None and name is not None
        yield check, name.text()


def _checked_events(dialog):
    return [
        name
        for check, name in _event_rows(dialog)
        if check.checkState() == Qt.CheckState.Checked
    ]


def _handoff(names, source, mode, *, blockers=()):
    handoff = {
        "ready": not blockers,
        "supervised_ready": not blockers,
        "label_source": source,
        "placement_modes": [mode],
        "default_epoch_events": list(names),
        "selected_event_names": list(names),
    }
    if blockers:
        handoff["supervised_blockers"] = list(blockers)
    return handoff


def _epoch_dialog(qtbot, data, handoff=None, **kwargs):
    dialog = EpochingDialog(
        None,
        epoch_context=build_epoching_context([data], epoch_handoff=handoff),
        **kwargs,
    )
    qtbot.addWidget(dialog)
    return dialog


class TestEpochingDialog:
    @pytest.fixture
    def dlg(self, qtbot):
        data = _UncountedEvents(
            {"left": 1, "right": 2},
            {
                "source": "Labels inside EEG files",
                "placement_method": "internal_events",
                "class_map": {"left": "left", "right": "right"},
            },
        )
        return _epoch_dialog(
            qtbot,
            data,
            _handoff(["left", "right"], "internal_events", "internal_events"),
        )

    def test_title_and_subtitle_stay_together_when_dialog_grows(self, dlg, qtbot):
        dlg.show()
        for height in (740, 900):
            dlg.resize(dlg.width(), height)
            qtbot.wait(0)
            title = dlg.findChild(QLabel, "EpochDialogTitle")
            subtitle = dlg.findChild(QLabel, "EpochDialogSubtitle")
            assert title is not None and subtitle is not None
            assert title.height() <= title.sizeHint().height() + 2
            assert subtitle.height() <= subtitle.sizeHint().height() + 2
            assert 0 <= subtitle.y() - (title.y() + title.height()) <= 12

    def test_default_height_fits_content_without_footer_void(self, dlg, qtbot):
        dlg.show()
        qtbot.wait(0)
        content = dlg.content_scroll.widget()
        assert content is not None
        assert (
            dlg.content_scroll.viewport().height() <= content.sizeHint().height() + 12
        )

    def test_baseline_uses_right_aligned_on_off_toggle(self, dlg, qtbot):
        from PyQt6.QtWidgets import QCheckBox

        assert isinstance(dlg.baseline_check, QCheckBox)

        dlg.show()
        qtbot.wait(0)

        assert dlg.baseline_check.x() > dlg.baseline_title_label.x()
        assert dlg.baseline_title_label.isEnabled()
        assert dlg.baseline_check.accessibleName() == "Baseline correction"

    def test_disabled_baseline_retains_values_without_blocking_create(self, dlg):
        dlg.baseline_check.setChecked(True)
        dlg.b_min_spin.setValue(0.5)
        dlg.b_max_spin.setValue(0.2)

        retained_values = (dlg.b_min_spin.value(), dlg.b_max_spin.value())
        assert not dlg.create_button.isEnabled()
        assert dlg.baseline_error_label.isVisibleTo(dlg)

        dlg.baseline_check.setChecked(False)

        assert not dlg.baseline_check.isChecked()
        assert not dlg.baseline_content.isEnabled()
        assert not dlg.baseline_help_label.isEnabled()
        assert not dlg.baseline_min_label.isEnabled()
        assert not dlg.baseline_max_label.isEnabled()
        assert not dlg.baseline_error_label.isEnabled()
        assert not dlg.b_min_spin.isEnabled()
        assert not dlg.b_max_spin.isEnabled()
        assert (dlg.b_min_spin.value(), dlg.b_max_spin.value()) == retained_values
        assert not dlg.baseline_error_label.isVisibleTo(dlg)
        assert dlg.create_button.isEnabled()

        dlg.baseline_check.setChecked(True)

        assert dlg.baseline_check.isChecked()
        assert dlg.baseline_content.isEnabled()
        assert dlg.baseline_help_label.isEnabled()
        assert dlg.baseline_min_label.isEnabled()
        assert dlg.baseline_max_label.isEnabled()
        assert dlg.baseline_error_label.isEnabled()
        assert (dlg.b_min_spin.value(), dlg.b_max_spin.value()) == retained_values
        assert dlg.baseline_error_label.isVisibleTo(dlg)
        assert not dlg.create_button.isEnabled()

    def test_disabled_baseline_submits_none_through_create_button(self, dlg, qtbot):
        dlg.show()
        dlg.baseline_check.setChecked(True)
        dlg.b_min_spin.setValue(0.5)
        dlg.b_max_spin.setValue(0.2)
        assert not dlg.create_button.isEnabled()

        dlg.baseline_check.setChecked(False)
        assert dlg.create_button.isEnabled()
        assert dlg.baseline_help_label.text().startswith("When enabled,")

        with qtbot.waitSignal(dlg.accepted, timeout=1000):
            qtbot.mouseClick(dlg.create_button, Qt.MouseButton.LeftButton)

        params = dlg.get_result()
        assert params is not None
        baseline, selected_events, _t_min, _t_max = params
        assert baseline is None
        assert selected_events == ["left", "right"]

    def test_baseline_surface_matches_section_and_never_paints_black(self, dlg, qtbot):
        assert dlg.baseline_group is not None
        assert "QWidget#EpochBaselineContent:disabled" in dlg.styleSheet()

        dlg.show()
        for enabled in (True, False):
            dlg.baseline_check.setChecked(enabled)
            dlg.repaint()
            qtbot.wait(0)
            sample = dlg.baseline_content.mapTo(
                dlg,
                QPoint(
                    max(dlg.baseline_content.width() - 6, 0),
                    max(dlg.baseline_content.height() - 6, 0),
                ),
            )
            color = dlg.grab().toImage().pixelColor(sample).getRgb()[:3]

            assert (
                max(
                    abs(actual - expected)
                    for actual, expected in zip(color, (30, 30, 30), strict=True)
                )
                <= 5
            )
            assert min(color) >= 24
            assert dlg.baseline_help_label.isVisibleTo(dlg)
            assert dlg.baseline_min_label.isVisibleTo(dlg)
            assert dlg.baseline_max_label.isVisibleTo(dlg)
            assert dlg.b_min_spin.isVisibleTo(dlg)
            assert dlg.b_max_spin.isVisibleTo(dlg)
            for label in (
                dlg.baseline_help_label,
                dlg.baseline_min_label,
                dlg.baseline_max_label,
            ):
                required_height = (
                    label.heightForWidth(label.width())
                    if label.wordWrap()
                    else label.fontMetrics().lineSpacing()
                )
                assert required_height <= label.contentsRect().height()

    def test_baseline_first_layer_does_not_restore_legacy_checkbox_copy(self):
        from inspect import getsource

        assert 'QCheckBox("Apply baseline correction")' not in getsource(
            EpochingDialog.init_ui
        )

    def test_label_backgrounds_are_transparent(self, dlg):
        assert "QLabel {" in dlg.styleSheet()
        assert "background-color: transparent" in dlg.styleSheet()

        labels_with_local_style = [
            label for label in dlg.findChildren(QLabel) if label.styleSheet().strip()
        ]
        assert labels_with_local_style
        assert all(
            "background-color: transparent" in label.styleSheet()
            for label in labels_with_local_style
        )

    def test_content_scrolls_above_fixed_footer(self, qtbot):
        dialog = EpochingDialog(
            None,
            epoch_context={
                "available_events": [
                    {"name": f"event_{index:02d}", "count": 20} for index in range(16)
                ],
                "has_import_hint": True,
                "source": "loaded label files",
                "placement_label": "Label interval",
                "label_field": "trial_type",
                "time_field": "onset",
                "duration_field": "duration",
                "window_evidence": (
                    "Suggested from imported event timing. Review this if the "
                    "dataset uses a different reference point."
                ),
            },
        )
        qtbot.addWidget(dialog)
        dialog.resize(620, 420)
        dialog.show()
        qtbot.wait(0)

        scroll = dialog.findChild(QScrollArea, "EpochDialogContentScroll")
        assert scroll is not None
        assert scroll.widgetResizable()
        assert (
            scroll.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        assert scroll.isVisibleTo(dialog)

        footer = dialog.findChild(QDialogButtonBox)
        assert footer is not None
        assert footer.isVisibleTo(dialog)

    @staticmethod
    def _bids_epoch_dialog(qtbot, events, *, blockers=()):
        data = _UncountedEvents(
            events,
            {
                "source": "BIDS events.tsv",
                "placement_method": "interval",
                "label_field": "trial_type",
                "time_field": "onset",
                "duration_field": "duration",
                "duration_stats": {"numeric_count": 0, "min": None, "max": None},
                "placement_event_count": len(events),
                "unknown_duration_count": len(events),
                "class_map": {"left": "Left hand", "right": "Right hand"},
            },
        )
        handoff = _handoff(
            ["Left hand", "Right hand"], "bids_events", "interval", blockers=blockers
        )
        return _epoch_dialog(qtbot, data, handoff)

    def test_import_handoff_preselects_epoch_targets(self, qtbot):
        dialog = self._bids_epoch_dialog(
            qtbot, {"Left hand": 1, "Right hand": 2, "Artifact": 99}
        )

        assert dialog.event_list is not None
        assert dialog.handoff_label is None
        assert _checked_events(dialog) == ["Left hand", "Right hand"]
        assert not dialog.event_list.selectedItems()
        assert any(
            "BIDS events from import" in label.text()
            for label in dialog.findChildren(QLabel)
        )

    def test_epoch_event_table_exposes_applied_nonclass_event_catalog(self, qtbot):
        """The visible epoch surface must retain Apply's non-class semantics."""

        data = _UncountedEvents(
            {"left": 1, "right": 2},
            {
                "source": "BIDS events.tsv",
                "placement_method": "interval",
                "label_field": "trial_type",
                "time_field": "onset",
            },
        )
        handoff = _handoff(["left", "right"], "bids_events", "interval")
        handoff["event_catalog"] = [
            {
                "raw_value": name,
                "role": role,
                "keep_event": True,
                "use_as_class": use,
                "class_name": label,
                "target_file": "sub-01_task-mi_events.tsv",
            }
            for name, role, use, label in [
                ("left", "stimulus", True, "left"),
                ("right", "stimulus", True, "right"),
                ("boundary", "boundary", False, ""),
            ]
        ]
        dialog = _epoch_dialog(qtbot, data, handoff)

        assert dialog.event_list is not None
        assert dialog.event_list.property("appliedEventCatalog") == [
            {
                "event_value": "boundary",
                "event_role": "boundary",
                "keep_event": True,
                "use_as_class": False,
                "class_name": "",
                "sources": ["sub-01_task-mi_events.tsv"],
            },
            {
                "event_value": "left",
                "event_role": "stimulus",
                "keep_event": True,
                "use_as_class": True,
                "class_name": "left",
                "sources": ["sub-01_task-mi_events.tsv"],
            },
            {
                "event_value": "right",
                "event_role": "stimulus",
                "keep_event": True,
                "use_as_class": True,
                "class_name": "right",
                "sources": ["sub-01_task-mi_events.tsv"],
            },
        ]

    def test_assistant_handoff_prefills_explicit_event_and_window(self, qtbot):
        data = _UncountedEvents({"768": 1, "769": 2, "770": 3})
        dialog = _epoch_dialog(
            qtbot,
            data,
            assistant_suggestions={
                "target_event": "769",
                "t_min": "-0.2",
                "t_max": "0.8",
            },
        )
        assert _checked_events(dialog) == ["769"]
        count_item = dialog.event_list.item(0, 3)
        assert count_item is not None and count_item.text() == "-"
        assert dialog.tmin_spin.value() == pytest.approx(-0.2)
        assert dialog.tmax_spin.value() == pytest.approx(0.8)

    def test_bids_epoch_dialog_surfaces_duration_policy(self, qtbot):
        data = _UncountedEvents(
            {"left": 1, "right": 2},
            {
                "source": "BIDS events.tsv",
                "placement_method": "interval",
                "label_field": "trial_type",
                "time_field": "onset",
                "duration_field": "duration",
                "duration_stats": {"numeric_count": 3, "min": 0.25, "max": 12.0},
                "placement_event_count": 3,
                "unknown_duration_count": 0,
                "class_map": {"left": "left", "right": "right"},
            },
        )

        dialog = _epoch_dialog(
            qtbot, data, _handoff(["left", "right"], "bids_events", "interval")
        )
        dialog.show()
        qtbot.wait(0)

        labels_text = "\n".join(
            label.text()
            for label in dialog.findChildren(QLabel)
            if label.text().strip()
        )

        assert "BIDS events from import" in labels_text
        assert "BIDS events confirmed in Match Labels" not in labels_text
        assert "Use one fixed window" in labels_text
        assert "Review event durations and the selected window." in labels_text
        assert dialog.tmin_spin.value() == 0.0
        assert dialog.tmax_spin.value() == 12.0
        assert not dialog.baseline_check.isChecked()

    def test_import_handoff_uses_checked_events_not_stale_selection(
        self, qtbot, modal_alerts
    ):
        dialog = self._bids_epoch_dialog(qtbot, {"Left hand": 1, "Right hand": 2})

        for check, _ in _event_rows(dialog):
            check.setCheckState(Qt.CheckState.Unchecked)

        dialog.accept()
        (alert,) = modal_alerts
        assert alert[:2] == (dialog, AlertSeverity.WARNING)
        assert dialog.get_result() is None

    def test_rejects_baseline_outside_epoch_window(self, qtbot, modal_alerts):
        data = _UncountedEvents({"Left hand": 1})
        dialog = _epoch_dialog(qtbot, data)
        ((check, _),) = _event_rows(dialog)
        check.setCheckState(Qt.CheckState.Checked)
        dialog.tmin_spin.setValue(0.0)
        dialog.tmax_spin.setValue(1.0)
        dialog.baseline_check.setChecked(True)
        dialog.b_min_spin.setValue(-0.2)
        dialog.b_max_spin.setValue(0.0)

        dialog.accept()
        (alert,) = modal_alerts
        assert alert[:2] == (dialog, AlertSeverity.WARNING)
        assert dialog.get_result() is None

    def test_import_handoff_blockers_override_epoch_defaults(self, qtbot):
        dialog = self._bids_epoch_dialog(
            qtbot,
            {"Left hand": 1, "Right hand": 2, "Artifact": 99},
            blockers=("No class labels were reviewed.",),
        )

        assert dialog.event_list is not None
        assert dialog.handoff_label is not None
        selected = [item.text() for item in dialog.event_list.selectedItems()]

        assert selected == []
        assert "needs review" in dialog.handoff_label.text()
        assert "No class labels" in dialog.handoff_label.text()
