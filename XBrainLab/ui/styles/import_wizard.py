"""Qt stylesheet for the EEG import wizard and its converted-label dialog."""

from XBrainLab.ui.styles import icon_path
from XBrainLab.ui.styles.theme import Theme

_CHECKMARK_ICON = icon_path("checkmark.svg")

IMPORT_WIZARD_STYLE = f"""
QDialog#DataImportWizardDialog,
QDialog#DataImportConvertedLabelDialog {{
    background-color: {Theme.BACKGROUND_DARK};
    color: {Theme.TEXT_MUTED};
    font-family: "Segoe UI", Arial, sans-serif;
    font-size: 12px;
}}
QWidget#DataImportStepPanel,
QStackedWidget#DataImportWizardSteps,
QScrollArea#DataImportStepScrollArea,
QScrollArea#DataImportStepScrollArea > QWidget,
QScrollArea#DataImportStepScrollArea > QWidget > QWidget {{
    background-color: {Theme.BACKGROUND_DARK};
    color: {Theme.TEXT_MUTED};
}}
QLabel {{
    color: {Theme.TEXT_MUTED};
    background-color: transparent;
    border: none;
}}
QLabel#InterpretationDecision {{
    color: {Theme.TEXT_MUTED};
    padding: 2px 0 8px 0;
}}
QLabel#InterpretationConfirmation {{
    color: {Theme.TEXT_SECONDARY};
    padding-top: 2px;
}}
QFrame#DataImportPanelHeader {{
    background-color: transparent;
    border: none;
    padding: 0 0 2px 0;
}}
QFrame#DataImportMetadataToolHolder {{
    background-color: transparent;
    border: none;
}}
QLabel#DataImportPanelTitle {{
    color: #f1f1f1;
    font-size: 16px;
    font-weight: 700;
}}
QLabel#DataImportPanelSubtitle {{
    color: {Theme.TEXT_SECONDARY};
    font-size: 12px;
}}
QFrame#DataImportCard,
QFrame#DataImportMetricCard {{
    background-color: #252526;
    border: 1px solid {Theme.BACKGROUND_LIGHT};
    border-radius: 6px;
}}
QLabel#DataImportCardTitle {{
    color: #eeeeee;
    font-size: 13px;
    font-weight: 700;
}}
QLabel#DataImportMetricTitle {{
    color: {Theme.TEXT_SECONDARY};
    font-size: 11px;
    font-weight: 600;
}}
QLabel#DataImportMetricValue {{
    color: #eeeeee;
    font-size: 15px;
    font-weight: 700;
}}
QLabel#DataImportMetricDetail,
QLabel#DataImportSummaryValue,
QLabel#DataImportActionText,
QLabel#DataImportActionMeta,
QLabel#DataImportSourceDetail,
QLabel#DataImportEmptyState {{
    color: {Theme.TEXT_MUTED};
    font-size: 12px;
}}
QLabel#DataImportSourceTitle,
QLabel#DataImportActionIssue,
QLabel#DataImportReviewItem {{
    color: #eeeeee;
    font-size: 12px;
    font-weight: 600;
}}
QLabel#DataImportReviewSummary {{
    color: {Theme.TEXT_SECONDARY};
    background-color: transparent;
    border: none;
    font-size: 12px;
}}
QLabel#DataImportReviewStatusReady,
QLabel#DataImportReviewStatusReadyWithNotes,
QLabel#DataImportReviewStatusNeedsReview,
QLabel#DataImportReviewStatusMissing,
QLabel#DataImportReviewStatusIncomplete,
QLabel#DataImportReviewStatusNeutral,
QLabel#DataImportReviewStatus {{
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 700;
}}
QLabel#DataImportReviewStatusReady {{
    color: #d9f7df;
    background-color: #173424;
    border: 1px solid #2b6a44;
}}
QLabel#DataImportReviewStatusNeedsReview {{
    color: #ffe3b0;
    background-color: #3a2a12;
    border: 1px solid #7a5520;
}}
QLabel#DataImportReviewStatusReadyWithNotes {{
    color: #ffe3b0;
    background-color: #3a2a12;
    border: 1px solid #7a5520;
}}
QLabel#DataImportReviewStatusMissing,
QLabel#DataImportReviewStatusIncomplete {{
    color: #ffd0d0;
    background-color: #3a1717;
    border: 1px solid #783030;
}}
QLabel#DataImportReviewStatusNeutral {{
    color: {Theme.TEXT_SECONDARY};
    background-color: #2b2b2b;
    border: 1px solid #4a4a4a;
}}
QLabel#DataImportCodeBlock {{
    color: #d8ecff;
    background-color: #1b1b1b;
    border: 1px solid #343434;
    border-radius: 4px;
    padding: 7px 9px;
    font-family: Consolas, "Courier New", monospace;
    font-size: 12px;
}}
QLabel#DataImportCodeInline {{
    color: #d8ecff;
    background-color: #1b1b1b;
    border: 1px solid #343434;
    border-radius: 4px;
    padding: 3px 7px;
    font-family: Consolas, "Courier New", monospace;
    font-size: 12px;
}}
QLabel#DataImportStepNumber {{
    color: #f7fbff;
    background-color: #0b6ea8;
    border: 1px solid #2d8fc3;
    border-radius: 12px;
    font-size: 12px;
    font-weight: 700;
}}
QLabel#DataImportInternalGroupTitle {{
    color: #f0f0f0;
    background-color: transparent;
    border: none;
    padding: 0 0 4px 0;
    font-size: 13px;
    font-weight: 700;
}}
QLabel#DataImportInternalSummaryLine,
QLabel#DataImportInternalCheckLine {{
    color: {Theme.TEXT_SECONDARY};
    background-color: transparent;
    border: none;
    padding: 0 0 2px 0;
    font-size: 12px;
}}
QWidget#DataImportEventSectionSpacer {{
    background-color: transparent;
    border: none;
}}
QFrame#DataImportSourceRow,
QFrame#DataImportSourceScopeRow,
QFrame#DataImportConversionActionCard,
QFrame#DataImportFormatRequirement,
QFrame#DataImportFormatTile,
QFrame#DataImportActionCard,
QFrame#DataImportRuleControl,
QFrame#DataImportPairingRow,
QFrame#DataImportTimePreviewTable,
QFrame#DataImportTimeCheckPanel,
QFrame#DataImportEventRulesTable,
QFrame#DataImportClassMapTable,
QFrame#DataImportValueDecisionTable,
QFrame#DataImportInternalLabelsTable,
QFrame#DataImportInternalOtherEventsTable {{
    background-color: #202020;
    border: 1px solid #343434;
    border-radius: 5px;
}}
QFrame#DataImportSourceScopeRow {{
    background-color: #1b242b;
    border: 1px solid #2a3f4f;
}}
QLabel#DataImportSourceScopeText {{
    color: {Theme.TEXT_SECONDARY};
    background-color: transparent;
    border: none;
    padding: 0;
    font-size: 12px;
}}
QFrame#DataImportPlacementSelector,
QFrame#DataImportPlacementSectionTitle {{
    background-color: transparent;
    border: none;
}}
QFrame#DataImportPlacementOption {{
    background-color: #202020;
    border: 1px solid #343434;
    border-radius: 5px;
}}
QFrame#DataImportPlacementOption[selected="true"] {{
    background-color: #17354b;
    border: 1px solid #2f6690;
}}
QFrame#DataImportPlacementDetail {{
    background-color: #202020;
    border: 1px solid #343434;
    border-radius: 5px;
}}
QFrame#DataImportTargetEventRow {{
    background-color: #1b1b1b;
    border: 1px solid #303030;
    border-radius: 5px;
}}
QFrame#DataImportTargetEventRow[selected="true"] {{
    background-color: #1e2f3d;
    border: 1px solid #3b79a5;
}}
QFrame#DataImportPairingHeader {{
    background-color: transparent;
    border: none;
}}
QFrame#DataImportTimePreviewHeader {{
    background-color: transparent;
    border: none;
}}
QFrame#DataImportTimePreviewRow {{
    background-color: transparent;
    border: none;
}}
QLabel#DataImportRuleLabel {{
    color: {Theme.TEXT_SECONDARY};
    font-size: 11px;
    font-weight: 600;
}}
QFrame#DataImportLabelSourceModeControl {{
    background-color: transparent;
    border: none;
}}
QLabel#DataImportLabelSourceChoiceLabel {{
    color: {Theme.TEXT_SECONDARY};
    background-color: transparent;
    border: none;
    padding: 0;
    font-size: 11px;
    font-weight: 600;
}}
QLabel#DataImportPairingSummary {{
    color: #eeeeee;
    font-size: 13px;
    font-weight: 600;
}}
QLabel#DataImportPairingHeaderLabel {{
    color: {Theme.TEXT_SECONDARY};
    background-color: transparent;
    border: none;
    padding: 2px 0;
    font-size: 11px;
    font-weight: 600;
}}
QLabel#DataImportPairingFile {{
    color: #eeeeee;
    font-size: 13px;
    font-weight: 600;
}}
QLabel#DataImportValueDecisionValue {{
    color: #eeeeee;
    background-color: transparent;
    border: none;
    font-size: 12px;
    font-weight: 600;
}}
QLabel#DataImportValueDecisionCoverage {{
    color: {Theme.TEXT_SECONDARY};
    background-color: transparent;
    border: none;
    font-size: 11px;
}}
QWidget#EventValueDecisionEditor {{
    background-color: transparent;
    border: none;
}}
QLineEdit#EventValueClassNameEditor {{
    color: #eeeeee;
    background-color: #2a2a2a;
    border: 1px solid #454545;
    border-radius: 4px;
    padding: 4px 7px;
    min-height: 20px;
}}
QLineEdit#EventValueClassNameEditor:focus {{
    border-color: {Theme.ACCENT_PRIMARY};
}}
QLineEdit#EventValueClassNameEditor:read-only {{
    color: {Theme.TEXT_MUTED};
    background-color: #1f1f1f;
    border-color: #343434;
}}
QLabel#DataImportTimePreviewTime {{
    color: #eeeeee;
    background-color: transparent;
    border: none;
    font-size: 12px;
    font-weight: 700;
}}
QLabel#DataImportTimePreviewValue {{
    color: #eeeeee;
    background-color: transparent;
    border: none;
    font-size: 12px;
    font-weight: 600;
}}
QLabel#DataImportPlacementOptionDetail {{
    color: {Theme.TEXT_SECONDARY};
    background-color: transparent;
    border: none;
    font-size: 11px;
}}
QLabel#DataImportTargetEventCode {{
    color: #eeeeee;
    background-color: #191919;
    border: 1px solid #303030;
    border-radius: 4px;
    padding: 3px 0;
    font-size: 12px;
    font-weight: 700;
}}
QLabel#DataImportPairingBadge {{
    color: #cfe8ff;
    background-color: #17354b;
    border: 1px solid #2f6690;
    border-radius: 4px;
    padding: 4px 0;
    font-size: 11px;
    font-weight: 600;
}}
QLabel#DataImportPairingBadge[pairingState="review"] {{
    color: #ffd9a1;
    background-color: #4a341a;
    border: 1px solid #8a6429;
}}
QLabel#DataImportPairingNotice {{
    color: #ffd9a1;
    background-color: transparent;
    border: none;
    padding: 2px 0 0 0;
    font-size: 12px;
}}
QLabel#DataImportRuleStatus {{
    color: {Theme.TEXT_MUTED};
    background-color: transparent;
    border: none;
    padding: 4px 2px 0 2px;
    font-size: 12px;
}}
QLabel#DataImportStatusLabel {{
    color: {Theme.TEXT_SECONDARY};
    background-color: transparent;
    border: none;
    padding: 2px 0 0 0;
    font-size: 12px;
}}
QLabel#DataImportStepLabel {{
    color: {Theme.TEXT_SECONDARY};
    background-color: {Theme.BACKGROUND_MID};
    border: 1px solid {Theme.BACKGROUND_LIGHT};
    border-radius: 4px;
    padding: 7px 8px;
    font-weight: 600;
}}
QLabel#DataImportStepLabel[stepState="active"] {{
    color: #e8e8e8;
    background-color: {Theme.BLUE_PRESSED};
    border: 1px solid {Theme.BLUE_FOCUS_BORDER};
}}
QLabel#DataImportStepLabel[stepState="done"] {{
    color: {Theme.TEXT_MUTED};
    background-color: #23303a;
    border: 1px solid {Theme.ACCENT_PRIMARY};
}}
QLabel#DataImportStepLabel[stepState="upcoming"] {{
    color: {Theme.TEXT_SECONDARY};
}}
QGroupBox {{
    background-color: #252526;
    border: 1px solid {Theme.BACKGROUND_LIGHT};
    border-radius: 6px;
    margin-top: 10px;
    padding: 8px 8px 8px 8px;
    color: #e8e8e8;
    font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    padding: 0 6px;
    left: 8px;
    color: #e8e8e8;
    background-color: {Theme.BACKGROUND_DARK};
}}
QPushButton#DataImportPrimaryButton {{
    background-color: {Theme.BLUE_PRIMARY};
    color: #e8e8e8;
    border: 1px solid {Theme.BLUE_HOVER};
    border-radius: 4px;
    padding: 6px 14px;
    min-height: 20px;
    font-weight: 600;
}}
QPushButton#DataImportPrimaryButton:hover {{
    background-color: {Theme.BLUE_HOVER};
}}
QPushButton#DataImportPrimaryButton:pressed {{
    background-color: {Theme.BLUE_PRESSED};
}}
QPushButton#DataImportPrimaryButton:disabled {{
    background-color: {Theme.BTN_DISABLED_BG};
    color: {Theme.BTN_DISABLED_TEXT};
    border: 1px solid {Theme.BTN_DISABLED_BORDER};
}}
QPushButton#DataImportSecondaryButton {{
    background-color: {Theme.BACKGROUND_MID};
    color: {Theme.TEXT_MUTED};
    border: 1px solid {Theme.BACKGROUND_LIGHT};
    border-radius: 4px;
    padding: 6px 12px;
    min-height: 20px;
}}
QPushButton#DataImportSecondaryButton:hover {{
    color: #e8e8e8;
    border-color: {Theme.ACCENT_PRIMARY};
    background-color: {Theme.BACKGROUND_LIGHT};
}}
QPushButton#DataImportSecondaryButton:disabled {{
    color: {Theme.BTN_DISABLED_TEXT};
    background-color: {Theme.BTN_DISABLED_BG};
    border: 1px solid {Theme.BTN_DISABLED_BORDER};
}}
QPushButton#DataImportToolButton {{
    background-color: #17354b;
    color: #e8e8e8;
    border: 1px solid #2f6690;
    border-radius: 4px;
    padding: 5px 10px;
    min-height: 18px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#DataImportToolButton:hover {{
    background-color: #1f4561;
    border-color: {Theme.BLUE_FOCUS_BORDER};
}}
QPushButton#DataImportToolButton:pressed {{
    background-color: {Theme.BLUE_PRESSED};
}}
QPushButton#DataImportToolButton:disabled {{
    color: {Theme.BTN_DISABLED_TEXT};
    background-color: {Theme.BTN_DISABLED_BG};
    border: 1px solid {Theme.BTN_DISABLED_BORDER};
}}
QPushButton#DataImportTertiaryButton {{
    background-color: transparent;
    color: {Theme.TEXT_MUTED};
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 5px 10px;
    min-height: 18px;
    font-size: 12px;
}}
QPushButton#DataImportTertiaryButton:hover {{
    color: #e8e8e8;
    border-color: {Theme.BACKGROUND_LIGHT};
    background-color: {Theme.BACKGROUND_DARK};
}}
QPushButton#DataImportTertiaryButton:pressed {{
    background-color: {Theme.BACKGROUND_MID};
}}
QPushButton#DataImportInlineAction {{
    background-color: #243240;
    color: #d8ecff;
    border: 1px solid #3b5f7b;
    border-radius: 4px;
    padding: 4px 9px;
    min-height: 18px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#DataImportInlineAction:hover {{
    background-color: #2b3d4e;
    border-color: #4b7798;
}}
QPushButton#DataImportInlineAction:pressed {{
    background-color: #1f2b36;
}}
QPushButton#DataImportReviewAction {{
    background-color: #2b2b2b;
    color: #f1f1f1;
    border: 1px solid #4a4a4a;
    border-radius: 4px;
    padding: 5px 10px;
    min-height: 18px;
    min-width: 112px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#DataImportReviewAction:hover {{
    background-color: #333333;
    border-color: #5a5a5a;
}}
QPushButton#DataImportReviewAction:pressed {{
    background-color: #242424;
}}
QDialogButtonBox QPushButton {{
    background-color: {Theme.BACKGROUND_MID};
    color: {Theme.TEXT_MUTED};
    border: 1px solid {Theme.BACKGROUND_LIGHT};
    border-radius: 4px;
    padding: 6px 12px;
    min-height: 20px;
}}
QDialogButtonBox QPushButton:hover {{
    color: #e8e8e8;
    border-color: {Theme.ACCENT_PRIMARY};
    background-color: {Theme.BACKGROUND_LIGHT};
}}
QDialogButtonBox QPushButton#DataImportPrimaryButton {{
    background-color: {Theme.BLUE_PRIMARY};
    color: #e8e8e8;
    border: 1px solid {Theme.BLUE_HOVER};
    font-weight: 600;
}}
QDialogButtonBox QPushButton#DataImportPrimaryButton:hover {{
    background-color: {Theme.BLUE_HOVER};
}}
QFrame#DataImportFooterSeparator {{
    background-color: {Theme.BACKGROUND_LIGHT};
    border: none;
    max-height: 1px;
}}
QFrame#DataImportFooter {{
    background-color: transparent;
    border: none;
}}
QCheckBox {{
    color: {Theme.TEXT_SECONDARY};
    spacing: 8px;
}}
QRadioButton#DataImportPlacementRadio {{
    color: #eeeeee;
    background-color: transparent;
    border: none;
    font-size: 12px;
    font-weight: 700;
    spacing: 7px;
}}
QCheckBox#DataImportTargetEventCheckbox {{
    color: #eeeeee;
    background-color: transparent;
    border: none;
    font-size: 11px;
    font-weight: 600;
    spacing: 6px;
}}
QRadioButton::indicator,
QCheckBox::indicator {{
    width: 12px;
    height: 12px;
}}
QCheckBox#DataImportTargetEventCheckbox::indicator {{
    border: 1px solid #6b6b6b;
    border-radius: 2px;
    background-color: #1b1b1b;
}}
QCheckBox#DataImportTargetEventCheckbox::indicator:checked {{
    border: 1px solid #2d8fc3;
    background-color: {Theme.METRICS_TABLE_BG};
    image: url("{_CHECKMARK_ICON}");
}}
QTreeWidget {{
    background-color: #1f1f1f;
    alternate-background-color: #242424;
    color: {Theme.TEXT_MUTED};
    border: 1px solid {Theme.BACKGROUND_LIGHT};
    border-radius: 4px;
    selection-background-color: {Theme.TABLE_SELECTION};
    selection-color: {Theme.TEXT_MUTED};
}}
QTreeWidget::item {{
    padding: 5px 7px;
    border-bottom: 1px solid #2a2a2a;
}}
QHeaderView::section {{
    background-color: {Theme.BACKGROUND_MID};
    color: {Theme.TEXT_SECONDARY};
    padding: 5px 6px;
    border: 0;
    border-right: 1px solid {Theme.BACKGROUND_LIGHT};
    border-bottom: 1px solid {Theme.BACKGROUND_LIGHT};
}}
QComboBox {{
    background-color: {Theme.BACKGROUND_MID};
    color: {Theme.TEXT_MUTED};
    border: 1px solid {Theme.BACKGROUND_LIGHT};
    border-radius: 3px;
    padding: 2px 6px;
    min-width: 0px;
}}
QComboBox:hover {{
    border-color: {Theme.ACCENT_PRIMARY};
}}
QScrollBar:vertical {{
    border: none;
    background: {Theme.BACKGROUND_DARK};
    width: 10px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {Theme.SCROLLBAR_BG};
    min-height: 20px;
    border-radius: 5px;
}}
QScrollBar::handle:vertical:hover {{
    background: {Theme.SCROLLBAR_HANDLE};
}}
QScrollBar::add-line:vertical,
QScrollBar::sub-line:vertical {{
    border: none;
    background: none;
}}
"""
