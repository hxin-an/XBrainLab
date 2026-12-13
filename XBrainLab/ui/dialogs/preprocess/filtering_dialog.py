"""Frequency filtering settings for EEG preprocessing."""

from __future__ import annotations

import math

from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QComboBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.core.base_dialog import BaseDialog
from XBrainLab.ui.dialogs.preprocess.common import (
    add_preprocess_buttons,
    configure_preprocess_dialog_layout,
    create_preprocess_section,
    create_preprocess_switch,
)


class FilteringDialog(BaseDialog):
    """Configure optional band-pass and notch filters without changing values."""

    def __init__(self, parent, *, sampling_rate_hz: float | None = None):
        self.params: tuple[float | None, float | None, float | None] | None = None
        self.sampling_rate_hz = self._valid_sampling_rate(sampling_rate_hz)
        super().__init__(parent, title="Filtering", width=520, height=360)
        self.fit_to_content(minimum_width=520)

    def init_ui(self) -> None:
        self.setStyleSheet(
            self.styleSheet()
            + """
            QFrame#FilteringSection {
                background: #1e1e1e;
                border: 1px solid #303236;
                border-radius: 6px;
            }
            QWidget#FilteringContent, QWidget#FilteringContent:disabled {
                background: transparent;
                border: none;
            }
            QFrame#FilteringSection QLabel {
                background: transparent;
                border: none;
            }
            QFrame#FilteringSection QLabel:disabled {
                color: #858a91;
            }
            QFrame#FilteringSection QDoubleSpinBox:disabled,
            QFrame#FilteringSection QComboBox:disabled {
                color: #858a91;
                background: #212121;
            }
            """
        )
        layout = QVBoxLayout(self)
        configure_preprocess_dialog_layout(layout)

        (
            self.bandpass_section,
            self.bandpass_title,
            self.bandpass_check,
            self.bandpass_content,
            bandpass_content_layout,
        ) = self._filter_section("Band-pass filter", checked=True)
        self.frequency_range_label = QLabel("Frequency range")
        self.frequency_range_label.setObjectName("PreprocessFieldLabel")
        bandpass_content_layout.addWidget(self.frequency_range_label)
        frequency_row = QHBoxLayout()
        frequency_row.setContentsMargins(0, 0, 0, 0)
        frequency_row.setSpacing(8)
        self.l_freq_spin = self._frequency_spin(1.0)
        self.l_freq_spin.setObjectName("FilteringLowFrequencyInput")
        self.h_freq_spin = self._frequency_spin(40.0)
        self.h_freq_spin.setObjectName("FilteringHighFrequencyInput")
        frequency_row.addWidget(self.l_freq_spin)
        frequency_row.addWidget(QLabel("-"))
        frequency_row.addWidget(self.h_freq_spin)
        frequency_row.addWidget(QLabel("Hz"))
        frequency_row.addStretch()
        bandpass_content_layout.addLayout(frequency_row)
        layout.addWidget(self.bandpass_section)

        (
            self.notch_section,
            self.notch_title,
            self.notch_check,
            self.notch_content,
            notch_content_layout,
        ) = self._filter_section("Notch filter", checked=False)
        notch_label = QLabel("Power-line frequency")
        notch_label.setObjectName("PreprocessFieldLabel")
        notch_content_layout.addWidget(notch_label)
        notch_row = QHBoxLayout()
        notch_row.setContentsMargins(0, 0, 0, 0)
        notch_row.setSpacing(8)
        self.notch_mode_combo = QComboBox()
        self.notch_mode_combo.setObjectName("FilteringNotchModeInput")
        self.notch_mode_combo.addItems(["50 Hz", "60 Hz", "Custom"])
        self.notch_mode_combo.setFixedWidth(140)
        self.notch_spin = self._frequency_spin(50.0)
        self.notch_spin.setObjectName("FilteringNotchFrequencyInput")
        self.notch_spin.setSuffix(" Hz")
        notch_row.addWidget(self.notch_mode_combo)
        notch_row.addWidget(self.notch_spin)
        notch_row.addStretch()
        notch_content_layout.addLayout(notch_row)
        layout.addWidget(self.notch_section)

        self.validation_label = QLabel()
        self.validation_label.setObjectName("PreprocessInlineError")
        self.validation_label.setWordWrap(True)
        self.validation_label.hide()
        layout.addWidget(self.validation_label)

        self.ok_button = add_preprocess_buttons(self, layout)

        self.bandpass_check.toggled.connect(self.toggle_bandpass)
        self.notch_check.toggled.connect(self.toggle_notch)
        self.notch_mode_combo.currentTextChanged.connect(self._sync_notch_mode)
        for spin in (self.l_freq_spin, self.h_freq_spin, self.notch_spin):
            spin.valueChanged.connect(self._update_validation)
        self.toggle_bandpass(True)
        self.toggle_notch(False)

    def _filter_section(self, title: str, *, checked: bool):
        section, label, layout = create_preprocess_section(title, parent=self)
        section.setObjectName("FilteringSection")
        layout.setContentsMargins(12, 8, 12, 10)
        layout.removeWidget(label)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.addWidget(label)
        header.addStretch()
        toggle = create_preprocess_switch(checked=checked)
        toggle.setAccessibleName(title)
        header.addWidget(toggle)
        layout.addLayout(header)
        content = QWidget()
        content.setObjectName("FilteringContent")
        fields = QVBoxLayout(content)
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setSpacing(6)
        layout.addWidget(content)
        return section, label, toggle, content, fields

    @staticmethod
    def _valid_sampling_rate(value: float | None) -> float | None:
        if value is None:
            return None
        try:
            result = float(value)
        except (TypeError, ValueError):
            return None
        return result if math.isfinite(result) and result > 0 else None

    @staticmethod
    def _frequency_spin(value: float) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(0.0, 1000.0)
        spin.setDecimals(2)
        spin.setValue(value)
        spin.setFixedWidth(120)
        spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        return spin

    def toggle_notch(self, checked: bool) -> None:
        self.notch_content.setEnabled(checked)
        self._sync_notch_mode()

    def toggle_bandpass(self, checked: bool) -> None:
        self.bandpass_content.setEnabled(checked)
        self._update_validation()

    def _sync_notch_mode(self, *_args) -> None:
        custom = self.notch_mode_combo.currentText() == "Custom"
        self.notch_spin.setVisible(custom)
        self.notch_spin.setEnabled(self.notch_check.isChecked() and custom)
        self._update_validation()

    def _selected_notch_frequency(self) -> float:
        mode = self.notch_mode_combo.currentText()
        if mode == "50 Hz":
            return 50.0
        if mode == "60 Hz":
            return 60.0
        return float(self.notch_spin.value())

    def _validation_error(self) -> str:
        if not self.bandpass_check.isChecked() and not self.notch_check.isChecked():
            return "Enable at least one filter."
        nyquist = (
            self.sampling_rate_hz / 2.0 if self.sampling_rate_hz is not None else None
        )
        if self.bandpass_check.isChecked():
            lower = float(self.l_freq_spin.value())
            upper = float(self.h_freq_spin.value())
            if lower < 0:
                return "Lower frequency must be zero or greater."
            if upper <= lower:
                return "Upper frequency must be greater than lower frequency."
            if nyquist is not None and upper >= nyquist:
                return f"Upper frequency must be below {nyquist:g} Hz."
        if self.notch_check.isChecked():
            notch = self._selected_notch_frequency()
            if notch <= 0:
                return "Notch frequency must be greater than zero."
            if nyquist is not None and notch >= nyquist:
                return f"Notch frequency must be below {nyquist:g} Hz."
        return ""

    def _update_validation(self, *_args) -> None:
        self._show_validation(self._validation_error())

    def _show_validation(self, error: str) -> None:
        self.validation_label.setText(error)
        self.validation_label.setVisible(bool(error))
        self.ok_button.setEnabled(not error)
        self.fit_to_content(minimum_width=520)

    def accept(self) -> None:
        error = self._validation_error()
        if error:
            self._show_validation(error)
            return
        lower = self.l_freq_spin.value() if self.bandpass_check.isChecked() else None
        upper = self.h_freq_spin.value() if self.bandpass_check.isChecked() else None
        notch = (
            self._selected_notch_frequency() if self.notch_check.isChecked() else None
        )
        self.params = (lower, upper, notch)
        super().accept()

    def get_result(self):
        return self.params
