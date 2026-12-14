"""Behavior regressions for montage review, mapping, and dialog lifecycle."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import numpy as np
import pytest
from PyQt6.QtCore import QSettings
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QLabel,
    QStyle,
    QStyleOptionButton,
    QTableWidget,
)

from XBrainLab.ui.dialogs.visualization import montage_picker_dialog as picker_ui
from XBrainLab.ui.dialogs.visualization.montage_picker_dialog import PickMontageDialog
from XBrainLab.ui.styles.theme import Theme


def _bids_dialog(qtbot, channel_names, layout=None, *, layout_changes_allowed=True):
    if layout is None:
        layout = {"source": "bids", "status": "ready"}
    dialog = PickMontageDialog(
        parent=None,
        channel_names=channel_names,
        is_bids_source=True,
        current_layout=layout,
        layout_changes_allowed=layout_changes_allowed,
    )
    qtbot.addWidget(dialog)
    return dialog


def _pending_bids_dialog(qtbot, channel_names):
    return _bids_dialog(
        qtbot,
        channel_names,
        {
            "source": None,
            "status": "pending",
            "preparation_reason": "Reading electrodes.tsv",
        },
    )


@pytest.fixture
def channel_names():
    return ["Fp1", "Fp2", "F3", "F4", "C3", "C4", "P3", "P4", "O1", "O2"]


@pytest.fixture
def montage_positions():
    """Mock montage positions returned by mne_helper."""
    return {
        "Fp1": (0.0, 0.9, 0.0),
        "Fp2": (0.3, 0.9, 0.0),
        "F3": (-0.3, 0.5, 0.0),
        "F4": (0.3, 0.5, 0.0),
        "C3": (-0.3, 0.0, 0.0),
        "C4": (0.3, 0.0, 0.0),
        "P3": (-0.3, -0.5, 0.0),
        "P4": (0.3, -0.5, 0.0),
        "O1": (-0.1, -0.9, 0.0),
        "O2": (0.1, -0.9, 0.0),
    }


@contextmanager
def _montage_catalog(positions):
    with (
        patch.object(picker_ui, "get_builtin_montages", return_value=list(positions)),
        patch.object(
            picker_ui,
            "get_montage_positions",
            side_effect=lambda name: {"ch_pos": positions[name]},
        ),
    ):
        yield


@pytest.fixture
def standard_catalog(montage_positions):
    names = ["standard_1020", "standard_1005", "biosemi64"]
    with _montage_catalog(dict.fromkeys(names, montage_positions)):
        yield


@pytest.fixture
def dialog(qtbot, channel_names, standard_catalog):
    dlg = PickMontageDialog(None, channel_names, default_montage="standard_1020")
    qtbot.addWidget(dlg)
    return dlg


def _electrode(dialog: PickMontageDialog, row: int) -> QComboBox:
    assert dialog.table is not None
    combo = dialog.table.cellWidget(row, 1)
    assert isinstance(combo, QComboBox), f"Missing electrode selector at row {row}"
    return combo


def _apply_button(dialog: PickMontageDialog):
    assert dialog.button_box is not None
    button = dialog.button_box.button(QDialogButtonBox.StandardButton.Ok)
    assert button is not None and button is dialog.apply_button
    return button


def _assert_independent_completions(first: QComboBox, second: QComboBox):
    first_search, second_search = first.completer(), second.completer()
    assert first_search is not None and second_search is not None
    first_search.setCompletionPrefix("P1")
    second_search.setCompletionPrefix("cz")
    assert "p1" in first_search.currentCompletion().lower()
    assert "cz" in second_search.currentCompletion().lower()
    assert first.itemText(0) == second.itemText(0) == ""
    model = first_search.model()
    assert model is not None and model.rowCount() == first.count() - 1


@pytest.mark.parametrize("channel_count", [66, 128])
def test_large_mapping_batches_style_updates_and_keeps_live_feedback(
    qtbot, monkeypatch, channel_count
):
    from mne.channels import make_standard_montage

    standard = make_standard_montage("standard_1005")
    channels = standard.ch_names[:channel_count]
    style_writes = []
    original_set_style = QComboBox.setStyleSheet

    def observe_style_write(combo, style):
        if combo.objectName() == "MontageChannelCombo":
            style_writes.append(style)
        return original_set_style(combo, style)

    monkeypatch.setattr(QComboBox, "setStyleSheet", observe_style_write)

    def open_picker():
        dialog = PickMontageDialog(
            None, channels, default_montage="standard_1005", is_bids_source=True
        )
        qtbot.addWidget(dialog)
        return dialog

    picker = open_picker()
    assert picker.montage_combo is not None
    # Bound real Qt styling work, not wall time or a private helper call count.
    # Populating N rows must not repeatedly restyle every previously created row.
    assert len(style_writes) <= channel_count * 3
    assert _apply_button(picker).isEnabled()

    style_writes.clear()
    picker.montage_combo.setCurrentText("biosemi128")
    assert len(style_writes) <= channel_count * 3
    assert not _apply_button(picker).isEnabled()
    style_writes.clear()
    picker.montage_combo.setCurrentText("standard_1005")
    assert len(style_writes) <= channel_count * 3
    assert _apply_button(picker).isEnabled()

    first = _electrode(picker, 0)
    second = _electrode(picker, 1)
    _assert_independent_completions(first, second)

    original_electrode = first.currentText()
    style_writes.clear()
    first.setCurrentText(second.currentText())
    assert not _apply_button(picker).isEnabled()
    assert first.toolTip()
    assert second.toolTip()
    assert len(style_writes) <= 2
    first.setCurrentText(original_electrode)
    assert _apply_button(picker).isEnabled()
    assert not first.toolTip()
    assert not second.toolTip()

    picker.clear_selections()
    assert not _apply_button(picker).isEnabled()
    assert "mapping" in picker.mapping_status.text()
    picker.on_montage_select("standard_1005")
    assert _apply_button(picker).isEnabled()
    picker.accept()
    actual_channels, actual_positions = picker.get_result()
    assert actual_channels == channels
    standard_positions = standard.get_positions()["ch_pos"]
    np.testing.assert_array_equal(
        actual_positions, [standard_positions[ch] for ch in channels]
    )
    reopened = open_picker()
    assert _apply_button(reopened).isEnabled()
    assert _electrode(reopened, 0).currentText() == original_electrode


@pytest.fixture
def unavailable_layout():
    # The reason must wrap even with narrow offscreen fonts such as Agency FB.
    return {
        "source": None,
        "status": "limited",
        "preparation_state": "ready",
        "preparation_reason": (
            "No BIDS electrode positions were found, so this dataset needs a "
            "reviewed manual layout before it can be used for visualization. "
            "Verify the channel names in channels.tsv and check electrodes.tsv "
            "for missing or invalid positions before selecting the corresponding "
            "electrodes."
        ),
    }


def _summary_label(dialog: PickMontageDialog, name: str) -> QLabel:
    assert dialog.summary_page is not None
    label = dialog.summary_page.findChild(QLabel, f"ElectrodeLayoutSummary{name}")
    assert label is not None
    return label


def _assert_summary_actions(dialog: PickMontageDialog):
    actions = dialog.summary_actions
    spacer = actions.itemAt(0)
    assert spacer is not None and spacer.spacerItem() is not None
    assert dialog.btn_change_layout.text() == "Change layout…"
    assert dialog.btn_change_layout.property("primaryAction") is True
    assert dialog.btn_close.text() == "Close"
    assert dialog.btn_close.property("primaryAction") is not True
    assert dialog.btn_use_bids.property("primaryAction") is not True
    assert actions.indexOf(dialog.btn_use_bids) == -1
    change_index = actions.indexOf(dialog.btn_change_layout)
    assert 0 < actions.indexOf(dialog.btn_close) < change_index
    assert change_index == actions.count() - 1


def _change_bottom_margin(dialog: PickMontageDialog):
    button = dialog.btn_change_layout
    return dialog.height() - button.mapTo(dialog, button.rect().bottomLeft()).y() - 1


def _assert_shown_summary_geometry(dialog: PickMontageDialog, *, wrapped_reason=None):
    page = dialog.summary_page
    assert page is not None
    context = _summary_label(dialog, "Context")
    title = _summary_label(dialog, "Title")
    facts = _summary_label(dialog, "Facts")
    close = dialog.btn_close
    change = dialog.btn_change_layout
    assert dialog.minimumHeight() == 150
    assert dialog.height() >= dialog.minimumHeight()
    assert dialog.rect().contains(page.geometry())
    for widget in (context, title, facts, close, change):
        assert widget is not None and widget.isVisible()
        assert page.rect().contains(widget.geometry())
    assert context.geometry().bottom() < title.y()
    assert title.geometry().bottom() < facts.y()
    required_height = facts.heightForWidth(facts.width())
    assert facts.height() >= required_height
    if wrapped_reason is not None:
        assert facts.text() == wrapped_reason
        assert required_height > facts.fontMetrics().height()
        assert dialog.height() > dialog.minimumHeight()

    assert close.geometry().right() < change.x()
    for button, text in ((close, "Close"), (change, "Change layout…")):
        assert button.y() - facts.geometry().bottom() - 1 >= 16
        assert button.text() == text
        option = QStyleOptionButton()
        button.initStyleOption(option)
        style = button.style()
        assert style is not None
        contents = style.subElementRect(
            QStyle.SubElement.SE_PushButtonContents, option, button
        )
        assert contents.width() >= button.fontMetrics().horizontalAdvance(text)
        assert contents.height() >= button.fontMetrics().height()
    change_bottom = page.y() + change.geometry().bottom() + 1
    floor_surplus = 0
    if dialog.height() == dialog.minimumHeight():
        floor_surplus = max(0, dialog.minimumHeight() - dialog.sizeHint().height())
    assert 14 <= dialog.height() - change_bottom <= 16 + floor_surplus


class TestPickMontageInit:
    def test_creates_dialog(self, dialog):
        assert dialog.windowTitle() == "Electrode Layout"

    def test_empty_channel_rejection_keeps_apply_sync_safe(self, qtbot):
        errors = []
        rejected = []

        def record_error(dialog, title, message):
            errors.append((title, message))
            dialog.rejected.connect(lambda: rejected.append(dialog))

        with patch.object(picker_ui, "show_error", record_error):
            rejected_dialog = PickMontageDialog(parent=None, channel_names=[])
        qtbot.addWidget(rejected_dialog)

        rejected_dialog._sync_apply_enabled()

        assert errors == [("Error", "No valid channel name is provided")]
        assert rejected == [rejected_dialog]
        assert rejected_dialog.button_box is None
        assert getattr(rejected_dialog, "apply_button", None) is None

    def test_has_montage_combo(self, dialog):
        assert isinstance(dialog.montage_combo, QComboBox)
        assert dialog.montage_combo.count() >= 3

    def test_has_table(self, dialog):
        assert isinstance(dialog.table, QTableWidget)
        assert dialog.table.rowCount() == 10
        for column, text in enumerate(("Dataset Channel", "Electrode")):
            header = dialog.table.horizontalHeaderItem(column)
            assert header is not None and header.text() == text

    def test_mapping_table_uses_integrated_dark_table_style(self, dialog):
        assert dialog.table.objectName() == "MontageMappingTable"
        assert dialog.table.alternatingRowColors() is True
        assert dialog.table.showGrid() is False

        stylesheet = dialog.table.styleSheet()
        assert "QTableWidget#MontageMappingTable" in stylesheet
        assert f"alternate-background-color: {Theme.METRICS_TABLE_ALT_BG}" in stylesheet
        assert f"background-color: {Theme.BACKGROUND_MID}" in stylesheet

        first_item = dialog.table.item(0, 0)
        second_item = dialog.table.item(1, 0)
        assert first_item is not None
        assert second_item is not None
        assert first_item.background().color() == QColor(Theme.METRICS_TABLE_BG)
        assert second_item.background().color() == QColor(Theme.METRICS_TABLE_ALT_BG)
        assert first_item.foreground().color() == QColor(Theme.TEXT_PRIMARY)

    def test_montage_channel_combo_is_flat_inside_table_cell(self, dialog):
        combo = _electrode(dialog, 0)
        assert combo.objectName() == "MontageChannelCombo"
        stylesheet = combo.styleSheet()
        assert "border: none" in stylesheet
        assert f"background-color: {Theme.METRICS_TABLE_BG}" in stylesheet
        assert "QAbstractItemView" in stylesheet

    def test_ok_cancel_buttons_have_no_icons(self, dialog):
        from tests.unit.ui.button_pixels import assert_iconless_dialog_buttons

        assert_iconless_dialog_buttons(dialog)

    def test_bids_summary_expands_and_returns_without_persisting_changes(
        self, standard_catalog, qtbot, channel_names
    ):
        bids_dialog = _bids_dialog(
            qtbot,
            channel_names,
            {
                "source": "bids",
                "name": "BIDS coordinates",
                "status": "ready",
                "positioned_channel_count": 10,
                "channel_count": 10,
                "coordinate_summary": "head",
            },
        )
        before = bids_dialog.settings.allKeys()

        assert bids_dialog.summary_page is not None
        assert bids_dialog.summary_page.isHidden() is False
        assert bids_dialog.mapping_page is not None
        assert bids_dialog.mapping_page.isHidden() is True
        assert bids_dialog.minimumHeight() == 150
        with qtbot.waitExposed(bids_dialog):
            bids_dialog.show()
        assert 540 <= bids_dialog.width() <= 560
        bids_dialog.show_mapping_page()
        assert bids_dialog.summary_page.isHidden() is True
        assert bids_dialog.mapping_page.isHidden() is False
        assert bids_dialog.minimumHeight() >= 320
        assert bids_dialog.width() >= 700
        bids_dialog.show_summary_page()
        qtbot.waitUntil(bids_dialog.summary_page.isVisible)
        assert 540 <= bids_dialog.width() <= 560
        assert 14 <= _change_bottom_margin(bids_dialog) <= 16
        bids_dialog.reject()

        assert bids_dialog.settings.allKeys() == before

    def test_bids_page_switch_never_applies_conflicting_width_constraints(
        self, standard_catalog, qtbot, channel_names, monkeypatch
    ):
        """Changing pages must not ask a native window for min-width > max-width."""

        changes = []
        original_set_minimum_width = PickMontageDialog.setMinimumWidth
        original_set_maximum_width = PickMontageDialog.setMaximumWidth

        def record_minimum_width(widget, width):
            original_set_minimum_width(widget, width)
            changes.append((widget.minimumWidth(), widget.maximumWidth()))

        def record_maximum_width(widget, width):
            original_set_maximum_width(widget, width)
            changes.append((widget.minimumWidth(), widget.maximumWidth()))

        monkeypatch.setattr(PickMontageDialog, "setMinimumWidth", record_minimum_width)
        monkeypatch.setattr(PickMontageDialog, "setMaximumWidth", record_maximum_width)
        bids_dialog = _bids_dialog(qtbot, channel_names)
        with qtbot.waitExposed(bids_dialog):
            bids_dialog.show()

        changes.clear()
        bids_dialog.show_mapping_page()
        assert bids_dialog.mapping_page is not None
        qtbot.waitUntil(bids_dialog.mapping_page.isVisible)
        bids_dialog.show_summary_page()
        assert bids_dialog.summary_page is not None
        qtbot.waitUntil(bids_dialog.summary_page.isVisible)

        assert changes
        assert all(minimum <= maximum for minimum, maximum in changes)

    def test_bids_mapping_switch_never_requests_height_below_visible_layout_minimum(
        self, standard_catalog, qtbot, channel_names, monkeypatch
    ):
        """A native mapping window must not first resize below its visible layout."""

        requests = []
        original_set_minimum_height = PickMontageDialog.setMinimumHeight

        def record_minimum_height(widget, height):
            requests.append((height, widget.minimumSizeHint().height()))
            original_set_minimum_height(widget, height)

        monkeypatch.setattr(
            PickMontageDialog, "setMinimumHeight", record_minimum_height
        )
        bids_dialog = _bids_dialog(qtbot, channel_names)
        with qtbot.waitExposed(bids_dialog):
            bids_dialog.show()

        requests.clear()
        bids_dialog.show_mapping_page()
        assert bids_dialog.mapping_page is not None
        qtbot.waitUntil(bids_dialog.mapping_page.isVisible)

        assert requests
        assert all(
            requested >= layout_minimum for requested, layout_minimum in requests
        )

    def test_bids_summary_has_one_primary_change_action(
        self, standard_catalog, qtbot, channel_names
    ):
        bids_dialog = _bids_dialog(qtbot, channel_names)

        _assert_summary_actions(bids_dialog)
        assert bids_dialog.mapping_page is not None
        assert bids_dialog.mapping_page.isHidden() is True

        heading = _summary_label(bids_dialog, "Title")
        context = _summary_label(bids_dialog, "Context")
        facts = _summary_label(bids_dialog, "Facts")
        assert heading.property("role") == "section-title"
        assert context.property("role") == "secondary-status"
        assert context.text() == "FROM BIDS"
        assert "font-size: 11px" in context.styleSheet()
        assert "color:" in context.styleSheet()
        assert "font-size: 18px" in heading.styleSheet()
        assert "font-weight: 600" in heading.styleSheet()
        assert "font-size: 12px" in facts.styleSheet()
        assert "color:" in facts.styleSheet()
        with qtbot.waitExposed(bids_dialog):
            bids_dialog.show()
        facts_bottom = facts.mapTo(bids_dialog, facts.rect().bottomLeft()).y() + 1
        change = bids_dialog.btn_change_layout
        close = bids_dialog.btn_close
        action_start = change.mapTo(bids_dialog, change.rect().topLeft())
        close_right = close.mapTo(bids_dialog, close.rect().bottomRight()).x() + 1
        assert bids_dialog.summary_footer_gap.sizeHint().height() == 16
        assert action_start.y() - facts_bottom >= 16
        assert action_start.x() - close_right >= 8
        assert 14 <= _change_bottom_margin(bids_dialog) <= 16

    def test_ready_automatic_bids_without_name_uses_natural_fallback(
        self, standard_catalog, qtbot, channel_names
    ):
        bids_dialog = _bids_dialog(
            qtbot, channel_names, {"source": "bids", "status": "ready", "name": None}
        )

        title = _summary_label(bids_dialog, "Title")
        assert title.text() == "Dataset electrode coordinates"
        assert "None" not in title.text()

    def test_pending_bids_summary_never_uses_manual_or_unconfigured_copy(
        self, standard_catalog, qtbot, channel_names
    ):
        bids_dialog = _pending_bids_dialog(qtbot, channel_names)

        context = _summary_label(bids_dialog, "Context")
        title = _summary_label(bids_dialog, "Title")
        assert context.text() == "FROM BIDS"
        assert title.text() == "Preparing electrode layout"
        assert bids_dialog.summary_page is not None
        summary_copy = " ".join(
            label.text() for label in bids_dialog.summary_page.findChildren(QLabel)
        ).lower()
        assert "manual override" not in summary_copy
        assert "not configured" not in summary_copy
        assert "none" not in summary_copy
        with qtbot.waitExposed(bids_dialog):
            bids_dialog.show()
        assert bids_dialog.height() >= 150
        assert bids_dialog.minimumHeight() == 150
        floor_surplus = max(
            0, bids_dialog.minimumHeight() - bids_dialog.sizeHint().height()
        )
        assert 14 <= _change_bottom_margin(bids_dialog) <= 16 + floor_surplus
        assert bids_dialog.btn_close.isVisible() is True
        assert bids_dialog.btn_change_layout.isVisible() is True

    def test_unavailable_bids_summary_keeps_eyebrow_and_actions_visible(
        self, standard_catalog, qtbot, channel_names, unavailable_layout
    ):
        bids_dialog = _bids_dialog(qtbot, channel_names, unavailable_layout)
        with qtbot.waitExposed(bids_dialog):
            bids_dialog.show()

        _assert_shown_summary_geometry(
            bids_dialog, wrapped_reason=unavailable_layout["preparation_reason"]
        )

    def test_pending_summary_refreshes_but_mapping_page_is_not_replaced(
        self, standard_catalog, qtbot, channel_names
    ):
        bids_dialog = _bids_dialog(
            qtbot, channel_names, {"source": None, "status": "pending"}
        )
        bids_dialog.refresh_bids_layout(
            {"source": "bids", "status": "ready", "name": None}
        )
        title = _summary_label(bids_dialog, "Title")
        assert title.text() == "Dataset electrode coordinates"

        bids_dialog.refresh_bids_layout(
            {
                "source": None,
                "status": "limited",
                "preparation_state": "ready",
                "preparation_reason": "No BIDS electrode positions were found.",
            }
        )
        assert title.text() == "BIDS coordinates unavailable"

        bids_dialog.show_mapping_page()
        bids_dialog.refresh_bids_layout(
            {"source": "bids", "status": "unavailable", "name": None}
        )
        assert bids_dialog.mapping_page is not None
        assert bids_dialog.mapping_page.isHidden() is False
        bids_dialog.show_summary_page()
        assert title.text() == "BIDS coordinates unavailable"

    def test_shown_summary_refresh_reflows_long_then_short_content(
        self, standard_catalog, qtbot, channel_names, unavailable_layout
    ):
        bids_dialog = _pending_bids_dialog(qtbot, channel_names)
        with qtbot.waitExposed(bids_dialog):
            bids_dialog.show()

        title = _summary_label(bids_dialog, "Title")
        _assert_shown_summary_geometry(bids_dialog)
        pending_height = bids_dialog.height()

        bids_dialog.refresh_bids_layout(unavailable_layout)
        assert title.text() == "BIDS coordinates unavailable"
        _assert_shown_summary_geometry(
            bids_dialog, wrapped_reason=unavailable_layout["preparation_reason"]
        )
        expanded_height = bids_dialog.height()
        assert expanded_height > pending_height

        bids_dialog.refresh_bids_layout(
            {
                "source": "manual",
                "status": "ready",
                "name": "standard_1020",
                "positioned_channel_count": 10,
                "channel_count": 10,
                "coordinate_summary": "head",
            }
        )
        assert title.text() == "standard_1020"
        _assert_shown_summary_geometry(bids_dialog)
        assert bids_dialog.height() < expanded_height

    def test_manual_override_wins_over_stale_bids_preparation_failure(
        self, standard_catalog, qtbot, channel_names
    ):
        bids_dialog = _bids_dialog(
            qtbot,
            channel_names,
            {
                "source": "manual",
                "status": "ready",
                "name": "standard_1020",
                "preparation_state": "failed",
                "preparation_reason": "No BIDS electrode positions were found.",
                "bids_restore_available": True,
            },
        )

        context = _summary_label(bids_dialog, "Context")
        title = _summary_label(bids_dialog, "Title")
        assert context.text() == "Manual override"
        assert title.text() == "standard_1020"
        assert bids_dialog.btn_use_bids.isHidden() is False

    def test_manual_override_keeps_change_layout_as_the_single_primary_action(
        self, standard_catalog, qtbot, channel_names
    ):
        restore_dialog = _bids_dialog(
            qtbot,
            channel_names,
            {
                "source": "manual",
                "status": "ready",
                "name": "standard_1020",
                "positioned_channel_count": 18,
                "channel_count": 22,
                "coordinate_summary": "head",
                "bids_restore_available": True,
            },
        )

        _assert_summary_actions(restore_dialog)
        actions = restore_dialog.summary_actions
        assert actions.indexOf(restore_dialog.btn_close) == 1
        assert actions.indexOf(restore_dialog.btn_change_layout) == 2
        buttons = restore_dialog.button_box
        restore = restore_dialog.btn_use_bids
        assert buttons is not None
        assert restore.parent() is buttons
        assert restore in buttons.buttons()
        assert buttons.buttonRole(restore) == QDialogButtonBox.ButtonRole.ActionRole
        with qtbot.waitExposed(restore_dialog):
            restore_dialog.show()
        assert restore_dialog.height() >= 150
        assert 14 <= _change_bottom_margin(restore_dialog) <= 16
        restore_dialog.show_mapping_page()
        back = next(button for button in buttons.buttons() if button.text() == "Back")
        assert buttons.buttonRole(back) == QDialogButtonBox.ButtonRole.ActionRole
        assert restore_dialog.mapping_page is not None
        assert restore_dialog.mapping_page.isVisible() is True
        assert restore.isVisible() is True
        assert restore.isEnabled() is True
        assert _summary_label(restore_dialog, "Title").text() == "standard_1020"
        assert _summary_label(restore_dialog, "Context").text() == "Manual override"
        assert (
            _summary_label(restore_dialog, "Facts").text()
            == "18 of 22 EEG channels positioned  ·  Head coordinates"
        )
        restore.click()
        assert restore_dialog.restore_bids_requested() is True

    def test_bids_summary_replace_and_restore_intents_are_distinct(
        self, standard_catalog, qtbot, channel_names
    ):
        replace_dialog = _bids_dialog(qtbot, channel_names)
        replace_dialog.show_mapping_page()
        combo = _electrode(replace_dialog, 0)
        combo.setCurrentIndex(1)
        replace_dialog.accept()
        selected, positions = replace_dialog.get_result()
        assert selected is not None
        assert channel_names[0] in selected
        assert positions is not None
        assert replace_dialog.restore_bids_requested() is False

        restore_dialog = _bids_dialog(
            qtbot,
            channel_names,
            {
                "source": "manual",
                "status": "ready",
                "bids_restore_available": True,
            },
        )
        restore_dialog.restore_bids()

        assert restore_dialog.restore_bids_requested() is True
        assert restore_dialog.get_result() == (None, None)

    def test_bids_summary_disables_replace_and_restore_while_training(
        self, standard_catalog, qtbot, channel_names
    ):
        bids_dialog = _bids_dialog(
            qtbot,
            channel_names,
            {"source": "manual", "status": "ready", "bids_restore_available": True},
            layout_changes_allowed=False,
        )

        assert bids_dialog.btn_change_layout.isEnabled() is False
        assert bids_dialog.btn_use_bids.isEnabled() is False

    def test_mapping_has_only_the_clear_mapping_action(self, dialog):
        assert dialog.btn_clear.text() == "Clear mapping"
        assert dialog.btn_clear.minimumWidth() <= dialog.btn_clear.sizeHint().width()
        assert dialog.btn_clear.maximumWidth() >= dialog.btn_clear.sizeHint().width()
        assert not hasattr(dialog, "btn_reset_saved")
        assert dialog.mapping_toolbar.count() == 4
        spacer = dialog.mapping_toolbar.itemAt(2)
        assert spacer is not None and spacer.spacerItem() is not None
        assert dialog.mapping_toolbar.indexOf(dialog.btn_clear) == 3
        assert dialog.mapping_toolbar.indexOf(dialog.montage_combo) < (
            dialog.mapping_toolbar.indexOf(dialog.btn_clear)
        )
        assert _apply_button(dialog).text() == "Apply"

    def test_cancel_after_editing_keeps_saved_mapping_unchanged(
        self, dialog, qtbot, channel_names
    ):
        montage_name = dialog.montage_combo.currentText()
        saved_mapping = {
            "channel_schema": list(channel_names),
            "mapping": {"Fp1": "Fp1", "Fp2": "Fp2"},
        }
        dialog.settings.setValue(f"mapping_v2/{montage_name}", saved_mapping)
        dialog.settings.setValue("last_montage", montage_name)
        bids_dialog = _bids_dialog(qtbot, channel_names)
        bids_dialog.show_mapping_page()
        combo = _electrode(bids_dialog, 0)
        assert combo.currentText() == "Fp1"
        combo.setCurrentText("F3")
        assert combo.currentText() == "F3"
        bids_dialog.reject()

        reopened = _bids_dialog(qtbot, channel_names)
        reopened_combo = _electrode(reopened, 0)
        assert reopened_combo.currentText() == "Fp1"
        assert (
            reopened.settings.value(f"mapping_v2/{montage_name}", {}) == saved_mapping
        )
        assert reopened.settings.value("last_montage", "") == montage_name

    def test_small_channel_list_fits_table_and_dialog_to_content(
        self,
        qtbot,
        montage_positions,
    ):
        """A short channel list must not leave a large empty table viewport."""
        with _montage_catalog({"standard_1020": montage_positions}):
            dlg = PickMontageDialog(
                parent=None,
                channel_names=["F3", "F4", "C3", "C4", "P3"],
            )
        qtbot.addWidget(dlg)
        with qtbot.waitExposed(dlg):
            dlg.show()

        assert dlg.table is not None
        assert dlg.table.height() <= 240
        assert dlg.height() <= 420


def _assert_cannot_save_unselected(picker: PickMontageDialog, previous: str):
    assert picker.montage_combo is not None
    assert picker.montage_combo.currentText() == "Select layout"
    assert _apply_button(picker).isEnabled() is False
    key = f"mapping_v2/{previous}"
    before = picker.settings.value(key, {})
    with patch.object(picker_ui, "show_warning") as warning:
        picker.accept()
    warning.assert_called_once()
    assert picker.settings.value("last_montage", "") == previous
    assert picker.settings.value(key, {}) == before
    return before


class TestMontageSelection:
    def test_unmatched_channel_is_not_inferred_from_row_order(self, dialog):
        # A change to one reviewed row must not fill its neighbour with the
        # next standard-layout electrode.
        first = _electrode(dialog, 0)
        second = _electrode(dialog, 1)
        second.setCurrentIndex(0)
        first.setCurrentIndex(first.findText("F3"))
        assert second.currentText() == ""

    def test_non_bids_unique_best_prefills_only_safe_one_to_one_matches(self, qtbot):
        positions = {
            "candidate-a": {"C3": (0, 0, 0), "C4": (1, 0, 0)},
            "candidate-b": {"F3": (0, 0, 0)},
        }
        with _montage_catalog(positions):
            picker = PickMontageDialog(
                parent=None,
                channel_names=["EEG C3-REF", "C4", "EOG1", "12"],
            )
        qtbot.addWidget(picker)

        assert picker.montage_combo is not None
        assert picker.montage_combo.currentText() == "candidate-a"
        assert [_electrode(picker, row).currentText() for row in range(4)] == [
            "C3",
            "C4",
            "",
            "",
        ]

    def test_non_bids_tied_or_ambiguous_matches_stay_unselected(self, qtbot):
        QSettings("XBrainLab", "MontagePicker").setValue("last_montage", "candidate-a")
        with _montage_catalog(
            {"candidate-a": {"C3": (0, 0, 0)}, "candidate-b": {"C3": (0, 0, 0)}}
        ):
            picker = PickMontageDialog(parent=None, channel_names=["C3"])
            qtbot.addWidget(picker)
            before_mapping = _assert_cannot_save_unselected(picker, "candidate-a")
            assert picker.montage_combo is not None
            picker.montage_combo.setCurrentText("candidate-a")

        assert _apply_button(picker).isEnabled() is False
        assert _electrode(picker, 0).currentText() == "C3"
        assert picker.mapping_status.text() == (
            "Mapped positions do not support a topographic map."
        )
        assert picker.settings.value("mapping_v2/candidate-a", {}) == before_mapping

    def test_non_bids_no_match_stays_unselected_and_cannot_save(self, qtbot):
        QSettings("XBrainLab", "MontagePicker").setValue("last_montage", "candidate")
        with _montage_catalog({"candidate": {"C3": (0, 0, 0)}}):
            picker = PickMontageDialog(parent=None, channel_names=["unknown"])
            qtbot.addWidget(picker)
            _assert_cannot_save_unselected(picker, "candidate")

    def test_saved_mapping_requires_exact_ordered_channel_schema(self, qtbot):
        positions = {"C3": (-1, 0, 0), "Cz": (0, 1, 0), "C4": (1, 0, 0)}
        with _montage_catalog({"candidate": positions}):
            first = PickMontageDialog(parent=None, channel_names=["C3", "Cz", "C4"])
            qtbot.addWidget(first)
            for row, name in enumerate(["C4", "Cz", "C3"]):
                _electrode(first, row).setCurrentText(name)
            first.accept()
            reordered = PickMontageDialog(parent=None, channel_names=["C4", "Cz", "C3"])
        qtbot.addWidget(reordered)

        assert [_electrode(reordered, row).currentText() for row in range(3)] == [
            "C4",
            "Cz",
            "C3",
        ]


class TestTableActions:
    def test_apply_requires_a_complete_topographic_mapping(self, dialog):
        apply_button = _apply_button(dialog)
        missing = _electrode(dialog, 0)
        assert apply_button.isEnabled() is True

        missing.setCurrentIndex(0)

        assert apply_button.isEnabled() is False
        assert dialog.mapping_status.text() == ("1 channel needs mapping.")
        assert missing.toolTip() == "Choose an electrode."
        item = dialog.table.item(0, 0)
        assert item is not None and item.toolTip() == "Choose an electrode."


class TestAcceptReject:
    def test_accept_rejects_duplicate_electrodes_without_persisting(self, dialog):
        montage_name = dialog.montage_combo.currentText()
        existing = {
            "channel_schema": list(dialog.channel_names),
            "mapping": {"Fp1": "Fp1", "Fp2": "Fp2"},
        }
        dialog.settings.setValue(f"mapping_v2/{montage_name}", existing)
        first = _electrode(dialog, 0)
        second = _electrode(dialog, 1)
        first.setCurrentText("F3")
        second.setCurrentText("F3")

        with patch.object(picker_ui, "show_warning") as warning:
            dialog.accept()

        warning.assert_called_once()
        assert dialog.result() == 0
        assert dialog.get_result() == (None, None)
        assert dialog.settings.value(f"mapping_v2/{montage_name}", {}) == existing


class TestMontagePickerEdgeCases:
    """Additional edge-case tests for PickMontageDialog methods."""

    def test_accept_no_mapped_channels(self, dialog):
        dialog.clear_selections()
        with patch.object(picker_ui, "show_warning"):
            dialog.accept()
        # Should not accept
        assert dialog.chs is None

    def test_failed_coordinates_preserve_saved_settings_and_allow_retry(
        self,
        dialog,
        tmp_path,
        montage_positions,
    ):
        dialog.montage_combo.setCurrentText("standard_1020")
        mapping = {}
        for row, channel in enumerate(dialog.channel_names):
            selector = _electrode(dialog, row)
            selector.setCurrentText(channel)
            mapping[channel] = channel
        key = "mapping_v2/standard_1020"
        old_mapping = {"channel_schema": ["C3"], "mapping": {"C3": "C4"}}
        dialog.settings = QSettings(
            str(tmp_path / "montage.ini"), QSettings.Format.IniFormat
        )
        dialog.settings.setValue("last_montage", "biosemi64")
        dialog.settings.setValue(key, old_mapping)
        dialog.show()

        # An invalid coordinate must not publish a partially reviewed mapping.
        invalid = dict(montage_positions, Fp1=(float("nan"), 0.0, 0.0))
        with patch.object(
            picker_ui, "get_montage_positions", return_value={"ch_pos": invalid}
        ):
            dialog.on_montage_select("standard_1020")
        assert not dialog.apply_button.isEnabled()
        with patch.object(picker_ui, "show_warning"):
            dialog.accept()
        assert dialog.isVisible()
        assert dialog.get_result() == (None, None)
        assert dialog.settings.value("last_montage") == "biosemi64"
        assert dialog.settings.value(key) == old_mapping

        dialog.on_montage_select("standard_1020")
        # Apply must return exactly the reviewed coordinates, including row order,
        # even when another read of that montage is impossible.
        with patch(
            "mne.channels.make_standard_montage", side_effect=OSError("unavailable")
        ):
            dialog.apply_button.click()
        assert dialog.result() == dialog.DialogCode.Accepted
        channels, positions = dialog.get_result()
        assert channels == list(dialog.channel_names)
        np.testing.assert_array_equal(
            positions, [montage_positions[ch] for ch in channels]
        )
        assert dialog.get_electrode_names() == list(dialog.channel_names)
        assert dialog.settings.value("last_montage") == "standard_1020"
        assert dialog.settings.value(key) == {
            "channel_schema": list(dialog.channel_names),
            "mapping": mapping,
        }

    def test_switch_to_unreadable_montage_clears_previous_mapping(self, dialog):
        dialog.montage_combo.setCurrentText("standard_1020")
        assert dialog.apply_button.isEnabled()
        with (
            patch.object(
                picker_ui,
                "get_montage_positions",
                side_effect=RuntimeError("layout unavailable"),
            ),
            patch.object(picker_ui, "present_unexpected_error") as warning,
        ):
            dialog.montage_combo.setCurrentText("standard_1005")
        assert warning.called
        assert not dialog.apply_button.isEnabled()
        assert all(
            _electrode(dialog, row).currentText() == ""
            for row in range(dialog.table.rowCount())
        )

        dialog.montage_combo.setCurrentText("standard_1020")
        assert dialog.apply_button.isEnabled()
