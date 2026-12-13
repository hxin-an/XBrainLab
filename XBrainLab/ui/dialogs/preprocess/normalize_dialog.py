"""Normalization dialog for selecting EEG data normalization method.

Provides a choice between Z-Score (standardization) and Min-Max scaling.
"""

from PyQt6.QtWidgets import (
    QRadioButton,
    QVBoxLayout,
)

from XBrainLab.ui.core.base_dialog import BaseDialog
from XBrainLab.ui.dialogs.preprocess.common import (
    add_preprocess_buttons,
    configure_preprocess_dialog_layout,
    create_preprocess_section,
)


class NormalizeDialog(BaseDialog):
    """Dialog for selecting data normalization method.

    Provides radio button selection between Z-Score (standardization)
    and Min-Max scaling methods.

    Attributes:
        params: Selected normalization method string after acceptance.
        section_container: Unframed section containing the method radio buttons.
        zscore_radio: QRadioButton for Z-Score normalization.
        minmax_radio: QRadioButton for Min-Max normalization.

    """

    def __init__(self, parent):
        self.params: str | None = None
        super().__init__(parent, title="Normalize", width=380, height=220)
        self.fit_to_content(minimum_width=380)

    def init_ui(self):
        """Initialize the dialog UI with normalization method selection."""
        layout = QVBoxLayout(self)
        configure_preprocess_dialog_layout(layout)

        self.section_container, self.section_title, method_layout = (
            create_preprocess_section("Normalization method", parent=self)
        )

        self.zscore_radio = QRadioButton("Z-Score (Standardization)")
        self.zscore_radio.setChecked(True)
        self.minmax_radio = QRadioButton("Min-Max Scaling")

        method_layout.addWidget(self.zscore_radio)
        method_layout.addWidget(self.minmax_radio)
        layout.addWidget(self.section_container)

        add_preprocess_buttons(self, layout)

    def accept(self):
        """Store the selected normalization method and accept the dialog."""
        self.params = "z score" if self.zscore_radio.isChecked() else "minmax"
        super().accept()

    def get_result(self):
        """Return the selected normalization method.

        Returns:
            String ``'z score'`` or ``'minmax'``, or None if not set.

        """
        return self.params
