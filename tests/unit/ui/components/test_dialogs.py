import numpy as np
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QDialogButtonBox,
    QFrame,
    QLabel,
    QPushButton,
    QRadioButton,
)

from tests.unit.backend.recording_fixtures import _generate_mne
from tests.unit.ui.button_pixels import button_contains_color
from XBrainLab.backend.application.epoch_context import (
    EPOCH_HINT_KEY,
    build_epoching_context,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.ui.dialogs.dataset import ChannelSelectionDialog
from XBrainLab.ui.dialogs.dataset.smart_parser_dialog import SmartParserDialog
from XBrainLab.ui.dialogs.preprocess import (
    EpochingDialog,
    FilteringDialog,
    NormalizeDialog,
    RereferenceDialog,
    ResampleDialog,
)
from XBrainLab.ui.styles.theme import Theme


def test_channel_selection_dialog(qtbot):
    """Test ChannelSelectionDialog initialization and selection."""
    channels = ["C3", "C4", "Cz"]

    dialog = ChannelSelectionDialog(None, channels)
    qtbot.addWidget(dialog)
    assert dialog.list_widget.count() == len(channels)
    for row, channel in enumerate(channels):
        item = dialog.list_widget.item(row)
        assert item is not None and item.text() == channel
        item.setCheckState(Qt.CheckState.Checked)
    dialog.accept()
    assert dialog.selected_channels == channels


def test_smart_parser_dialog(qtbot):
    """Test SmartParserDialog regex logic."""
    filepaths = ["/data/sub-01_ses-01_eeg.set", "/data/sub-02_ses-01_eeg.set"]
    dialog = SmartParserDialog(filepaths, None)
    qtbot.addWidget(dialog)

    dialog.radio_regex.setChecked(True)
    dialog.regex_preset_combo.setCurrentIndex(0)
    dialog.regex_input.setText(r"sub-(\d+)_ses-(\d+)")
    dialog.regex_sub_idx.setValue(1)
    dialog.regex_sess_idx.setValue(2)

    dialog.update_preview()

    assert dialog.table.rowCount() == 2

    for row, subject in enumerate(("01", "02")):
        item_sub = dialog.table.item(row, 1)
        item_ses = dialog.table.item(row, 2)
        assert item_sub is not None and item_sub.text() == subject
        assert item_ses is not None and item_ses.text() == "01"


@pytest.fixture
def recording():
    raw = Raw("events.fif", _generate_mne(128, ["Cz"], ["eeg"], length=3))
    raw.set_event(np.array([[128, 0, 1]]), {"Event1": 1})
    return raw


def test_epoching_dialog_init(qtbot, recording):
    recording.set_runtime_detail(
        EPOCH_HINT_KEY,
        {
            "source": "Labels inside EEG files",
            "placement_method": "internal_events",
            "class_map": {"Event1": "Event1", "Event2": "Event2"},
        },
    )
    dialog = EpochingDialog(
        None,
        epoch_context=build_epoching_context(
            [recording],
            epoch_handoff={
                "ready": True,
                "supervised_ready": True,
                "label_source": "internal_events",
                "placement_modes": ["internal_events"],
                "default_epoch_events": ["Event1", "Event2"],
                "selected_event_names": ["Event1", "Event2"],
            },
        ),
    )
    qtbot.addWidget(dialog)

    assert dialog.event_list.rowCount() > 0
    header = dialog.event_list.horizontalHeaderItem(0)
    event = dialog.event_list.item(0, 1)
    use = dialog.event_list.item(0, 0)
    assert header is not None and header.text() == "Use"
    assert event is not None and event.text() == "Event1"
    assert use is not None

    assert isinstance(dialog.duration_label, QLabel)
    assert isinstance(dialog.warning_label, QLabel)
    assert callable(dialog.update_duration_info)

    use.setCheckState(Qt.CheckState.Checked)

    dialog.accept()

    params = dialog.get_result()
    assert params is not None
    assert params[1] == ["Event1"]
    assert isinstance(params[2], float)  # tmin
    assert isinstance(params[3], float)  # tmax


def test_epoching_dialog_baseline_and_primary_button_are_product_styled(
    qtbot, recording
):
    dialog = EpochingDialog(
        None,
        epoch_context=build_epoching_context([recording]),
    )
    qtbot.addWidget(dialog)

    baseline = dialog.findChild(QCheckBox, "PreprocessSwitch")
    assert baseline is not None
    assert baseline.isCheckable()
    assert baseline.accessibleName() == "Baseline correction"

    create_button = dialog.findChild(QPushButton, "EpochPrimaryButton")
    assert create_button is not None
    assert create_button.text() == "Confirm"
    assert not create_button.autoDefault()
    assert not create_button.isDefault()

    title = dialog.findChild(QLabel, "EpochDialogTitle")
    assert title is not None
    assert title.text() == "Create EEG Epochs"
    assert dialog.findChild(QFrame, "EpochFooterRule") is None


def test_resample_dialog_accepts_typed_frequency(qtbot):
    dialog = ResampleDialog(None)
    qtbot.addWidget(dialog)
    assert dialog.sfreq_spin.buttonSymbols() == QAbstractSpinBox.ButtonSymbols.NoButtons
    assert not dialog.sfreq_spin.isReadOnly()
    dialog.sfreq_spin.setValue(250)
    dialog.accept()
    assert dialog.get_result() == 250


def test_filtering_dialog_accepts_typed_cutoffs_and_custom_notch(qtbot):
    dialog = FilteringDialog(None)
    qtbot.addWidget(dialog)
    for spin in (dialog.l_freq_spin, dialog.h_freq_spin, dialog.notch_spin):
        assert spin.buttonSymbols() == QAbstractSpinBox.ButtonSymbols.NoButtons
        assert not spin.isReadOnly()
    dialog.l_freq_spin.setValue(1.0)
    dialog.h_freq_spin.setValue(40.0)
    dialog.notch_check.setChecked(True)
    dialog.notch_mode_combo.setCurrentText("Custom")
    dialog.notch_spin.setValue(60.0)
    dialog.accept()
    assert dialog.get_result() == (1.0, 40.0, 60.0)


@pytest.fixture
def filter_dialog(qtbot):
    dialog = FilteringDialog(None, sampling_rate_hz=250.0)
    qtbot.addWidget(dialog)
    return dialog


def test_filtering_dialog_uses_section_toggles_and_inline_validation(qtbot):
    dialog = FilteringDialog(None, sampling_rate_hz=100.0)
    qtbot.addWidget(dialog)

    assert dialog.bandpass_check.isChecked()
    assert not dialog.notch_check.isChecked()
    assert dialog.bandpass_title.text() == "Band-pass filter"
    assert dialog.notch_title.text() == "Notch filter"
    assert dialog.frequency_range_label.text() == "Frequency range"

    dialog.h_freq_spin.setValue(50.0)
    assert not dialog.ok_button.isEnabled()
    assert "below 50" in dialog.validation_label.text()

    dialog.h_freq_spin.setValue(40.0)
    assert dialog.ok_button.isEnabled()
    assert not dialog.validation_label.isVisibleTo(dialog)


def test_filtering_switches_show_checked_state_and_preserve_validation(
    qtbot, filter_dialog
):
    filter_dialog.show()
    qtbot.waitUntil(lambda: filter_dialog.bandpass_check.isVisible())

    bandpass = filter_dialog.bandpass_check
    notch = filter_dialog.notch_check
    assert bandpass.isChecked()
    assert not notch.isChecked()
    assert abs(bandpass.width() - notch.width()) <= 1
    assert bandpass.height() == notch.height()
    assert bandpass.height() <= 30
    assert button_contains_color(bandpass, Theme.BLUE_PRIMARY)
    assert not button_contains_color(notch, Theme.BLUE_PRIMARY)

    bandpass.click()
    qtbot.waitUntil(lambda: not filter_dialog.ok_button.isEnabled())
    assert not bandpass.isChecked()
    assert not filter_dialog.l_freq_spin.isEnabled()
    assert not filter_dialog.h_freq_spin.isEnabled()
    assert not button_contains_color(bandpass, Theme.BLUE_PRIMARY)
    assert filter_dialog.validation_label.text() == "Enable at least one filter."

    notch.click()
    qtbot.waitUntil(lambda: filter_dialog.ok_button.isEnabled())
    assert notch.isChecked()
    assert filter_dialog.notch_mode_combo.isEnabled()
    assert button_contains_color(notch, Theme.BLUE_PRIMARY)


def test_filtering_dialog_preserves_values_when_sections_are_disabled(filter_dialog):
    filter_dialog.l_freq_spin.setValue(2.5)
    filter_dialog.h_freq_spin.setValue(45.0)
    filter_dialog.bandpass_check.setChecked(False)

    assert not filter_dialog.l_freq_spin.isEnabled()
    assert not filter_dialog.h_freq_spin.isEnabled()

    filter_dialog.bandpass_check.setChecked(True)
    assert filter_dialog.l_freq_spin.value() == 2.5
    assert filter_dialog.h_freq_spin.value() == 45.0


def test_filtering_dialog_validates_and_preserves_notch_mode(qtbot):
    dialog = FilteringDialog(None, sampling_rate_hz=100.0)
    qtbot.addWidget(dialog)
    dialog.notch_check.setChecked(True)
    dialog.notch_mode_combo.setCurrentText("Custom")
    dialog.notch_spin.setValue(49.0)

    assert dialog.ok_button.isEnabled()
    dialog.notch_spin.setValue(50.0)
    assert not dialog.ok_button.isEnabled()
    assert "below 50" in dialog.validation_label.text()

    dialog.notch_check.setChecked(False)
    dialog.notch_check.setChecked(True)
    assert dialog.notch_mode_combo.currentText() == "Custom"
    assert dialog.notch_spin.value() == 50.0


@pytest.mark.parametrize("custom", [True, False])
def test_rereference_dialog_returns_selected_mode(qtbot, custom):
    dialog = RereferenceDialog(None, ["C3", "C4", "Cz"])
    qtbot.addWidget(dialog)

    assert dialog.average_radio.isChecked()
    for row, name in enumerate(("C3", "C4", "Cz")):
        item = dialog.chan_list.item(row)
        assert item is not None and item.text() == name
    if custom:
        dialog.selected_channels_radio.setChecked(True)
        first = dialog.chan_list.item(0)
        assert first is not None
        first.setSelected(True)
    dialog.accept()
    assert dialog.get_result() == (["C3"] if custom else "average")


def test_rereference_dialog_explains_mutually_exclusive_reference_modes(qtbot):
    dialog = RereferenceDialog(None, ["C3", "C4"])
    qtbot.addWidget(dialog)

    assert isinstance(dialog.average_radio, QRadioButton)
    assert isinstance(dialog.selected_channels_radio, QRadioButton)
    assert dialog.average_radio.text() == "Average reference"
    assert dialog.selected_channels_radio.text() == "Selected reference channels"
    assert not dialog.chan_list.isEnabled()

    dialog.selected_channels_radio.setChecked(True)
    assert dialog.chan_list.isEnabled()
    assert not dialog.ok_button.isEnabled()
    first = dialog.chan_list.item(0)
    assert first is not None
    first.setSelected(True)
    assert dialog.ok_button.isEnabled()

    buttons = dialog.findChild(QDialogButtonBox)
    assert buttons is not None
    for button in buttons.buttons():
        assert isinstance(button, QPushButton)
        assert not button.autoDefault()
        assert not button.isDefault()


def test_normalize_dialog_init(qtbot):
    """Test NormalizeDialog."""
    dialog = NormalizeDialog(None)
    qtbot.addWidget(dialog)

    dialog.zscore_radio.setChecked(True)
    dialog.accept()

    assert dialog.get_result() == "z score"
    assert dialog.section_title.text() == "Normalization method"
    assert dialog.zscore_radio.isEnabled()
    assert dialog.minmax_radio.isEnabled()
    assert "QGroupBox" not in type(dialog.section_container).__name__


def test_preprocess_setting_dialogs_fit_their_visible_content(qtbot):
    """Compact setting dialogs must not distribute surplus height between rows."""
    dialogs = (
        NormalizeDialog(None),
        ResampleDialog(None),
        FilteringDialog(None, sampling_rate_hz=250.0),
        RereferenceDialog(None, ["Fz", "C3", "Cz", "C4", "Pz"]),
    )

    for dialog in dialogs:
        qtbot.addWidget(dialog)
        layout = dialog.layout()
        assert layout is not None
        layout.activate()
        assert dialog.height() <= dialog.sizeHint().height() + 2


def test_filtering_validation_resize_keeps_dialog_center_stable(qtbot, filter_dialog):
    filter_dialog.show()
    qtbot.wait(0)
    original_center = filter_dialog.geometry().center()

    filter_dialog.h_freq_spin.setValue(0.0)
    qtbot.wait(0)

    updated_center = filter_dialog.geometry().center()
    assert abs(updated_center.x() - original_center.x()) <= 1
    assert abs(updated_center.y() - original_center.y()) <= 1
