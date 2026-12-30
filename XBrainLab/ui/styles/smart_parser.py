"""Styles for the standalone metadata parser dialog."""

from XBrainLab.ui.styles.theme import Theme

SMART_PARSER_STYLE = f"""
            QDialog#SmartParserDialog {{
                background-color: {Theme.BACKGROUND_DARK};
                color: #e8e8e8;
                font-family: 'Segoe UI', sans-serif;
            }}
            QFrame#SmartParserHeader {{
                background-color: transparent;
                border: none;
            }}
            QLabel#SmartParserTitle {{
                color: #ffffff;
                font-size: 18px;
                font-weight: 700;
            }}
            QLabel#SmartParserSubtitle {{
                color: {Theme.TEXT_SECONDARY};
                font-size: 12px;
            }}
            QLabel#SmartParserSectionTitle {{
                color: #e8e8e8;
                font-size: 14px;
                font-weight: 700;
            }}
            QFrame#SmartParserMethodPanel {{
                background-color: transparent;
                border: 1px solid #323232;
                border-radius: 4px;
            }}
            QLabel#SmartParserMethodTitle {{
                color: #e8e8e8;
                background-color: transparent;
                border: none;
                font-size: 13px;
                font-weight: 700;
            }}
            QRadioButton {{
                color: #e8e8e8;
                background-color: transparent;
                border: none;
                spacing: 7px;
            }}
            QRadioButton:checked {{
                color: #ffffff;
                font-weight: 600;
            }}
            QRadioButton::indicator {{
                width: 13px;
                height: 13px;
                border-radius: 7px;
                border: 1px solid #8a8a8a;
                background-color: {Theme.BACKGROUND_DARK};
            }}
            QRadioButton::indicator:hover {{
                border-color: {Theme.BLUE_FOCUS_BORDER};
            }}
            QRadioButton::indicator:checked {{
                background-color: {Theme.BLUE_PRIMARY};
                border: 2px solid #9bd8ff;
            }}
            QLabel {{
                color: #e8e8e8;
                background-color: transparent;
                border: none;
            }}
            QLabel#SmartParserSettingsLabel,
            QLabel#SmartParserInlineFieldLabel,
            QLabel#SmartParserFixedHeader,
            QLabel#SmartParserFixedField,
            QLabel#SmartParserFolderHint,
            QLabel#SmartParserFolderMuted {{
                color: {Theme.TEXT_SECONDARY};
                font-size: 12px;
            }}
            QLabel#SmartParserFixedHeader {{
                color: #9f9f9f;
                font-weight: 600;
            }}
            QLabel#SmartParserFixedField {{
                color: #e0e0e0;
            }}
            QLabel#SmartParserSettingsLabel {{
                color: #e0e0e0;
            }}
            QFrame#SmartParserFolderExample {{
                background-color: transparent;
                border: none;
            }}
            QLabel#SmartParserFolderChip {{
                color: #eeeeee;
                background-color: transparent;
                border: none;
                padding: 0;
                font-size: 12px;
                font-weight: 600;
            }}
            QComboBox,
            QLineEdit,
            QSpinBox {{
                background-color: {Theme.BACKGROUND_MID};
                color: #e8e8e8;
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                border-radius: 4px;
                padding: 4px 6px;
                min-height: 20px;
            }}
            QComboBox:hover,
            QLineEdit:hover,
            QSpinBox:hover {{
                border-color: {Theme.ACCENT_PRIMARY};
            }}
            QTableWidget#SmartParserPreviewTable {{
                background-color: {Theme.BACKGROUND_DARK};
                alternate-background-color: #252526;
                color: #e8e8e8;
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                border-radius: 4px;
                gridline-color: #303030;
                selection-background-color: {Theme.TABLE_SELECTION};
            }}
            QTableWidget#SmartParserPreviewTable::item {{
                padding: 3px 6px;
            }}
            QHeaderView::section {{
                background-color: #2a2a2a;
                color: {Theme.TEXT_MUTED};
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                padding: 5px 6px;
                font-weight: 500;
            }}
            QTableCornerButton::section {{
                background-color: #2a2a2a;
                border: 1px solid {Theme.BACKGROUND_LIGHT};
            }}
            QPushButton#SmartParserApplyButton {{
                background-color: {Theme.BLUE_PRIMARY};
                color: #e8e8e8;
                border: 1px solid {Theme.BLUE_HOVER};
                border-radius: 4px;
                padding: 6px 14px;
                min-height: 20px;
                font-weight: 600;
            }}
            QPushButton#SmartParserApplyButton:hover {{
                background-color: {Theme.BLUE_HOVER};
            }}
            QPushButton#SmartParserApplyButton:pressed {{
                background-color: {Theme.BLUE_PRESSED};
            }}
            QPushButton#SmartParserSecondaryButton {{
                background-color: {Theme.BACKGROUND_MID};
                color: {Theme.TEXT_MUTED};
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                border-radius: 4px;
                padding: 6px 12px;
                min-height: 20px;
            }}
            QPushButton#SmartParserSecondaryButton:hover {{
                color: #e8e8e8;
                border-color: {Theme.ACCENT_PRIMARY};
                background-color: {Theme.BACKGROUND_LIGHT};
            }}
        """
