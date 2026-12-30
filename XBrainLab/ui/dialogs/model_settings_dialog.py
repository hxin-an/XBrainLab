"""Configure Assistant inference, local downloads and response preferences."""

import weakref
from itertools import count

from PyQt6.QtCore import (
    QCoreApplication,
    QMetaObject,
    QObject,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    pyqtSlot,
)
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.utils.logger import logger
from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
    AssistantRuntimeSnapshot,
)
from XBrainLab.llm.core.backends import workstation
from XBrainLab.llm.core.config import ActionConfirmation, LLMConfig
from XBrainLab.llm.core.downloader import (
    ModelDownloadFailureCode,
    ModelDownloadOutcome,
    model_download_public_failure_message,
)
from XBrainLab.llm.core.model_catalog import (
    format_bytes,
    local_model_spec,
)
from XBrainLab.llm.core.model_download_lifecycle import (
    ModelCacheCleanupReason,
    ModelCacheCleanupResult,
    ModelDownloadLifecycle,
    ModelDownloadLifecycleContract,
    ModelStatusInspectionRequest,
    ModelStatusInspectionResult,
)
from XBrainLab.ui.chat.segmented_control import AssistantSegmentedControl
from XBrainLab.ui.components.assistant_runtime_lifecycle import (
    AssistantRuntimeLifecycleState,
    RuntimeCommandAdmissionResult,
    RuntimeCommandAdmissionStatus,
)
from XBrainLab.ui.components.modal_presentation import (
    AlertSeverity,
    ask_confirmation,
    show_alert,
)
from XBrainLab.ui.core.base_dialog import BaseDialog
from XBrainLab.ui.core.worker import PythonThreadWorker
from XBrainLab.ui.styles.theme import Theme

_DISCOVERY_TIMEOUT_MS = 8_000
_RESPONSE_STYLE_PRESETS: dict[str, tuple[float, float]] = {
    "precise": (0.2, 0.8),
    "balanced": (0.7, 0.9),
    "exploratory": (1.0, 0.95),
}
_RESPONSE_LENGTH_PRESETS: dict[str, int] = {
    "short": 256,
    "standard": 512,
    "detailed": 1024,
}

_ASSISTANT_SETTINGS_STYLE = f"""
    QDialog#AssistantSettingsDialog {{
        background-color: {Theme.BACKGROUND_DARK};
        color: {Theme.TEXT_PRIMARY};
    }}
    QLabel#AssistantSettingsHeading {{
        color: {Theme.TEXT_PRIMARY};
        background: transparent;
        border: none;
        font-size: 20px;
        font-weight: 700;
    }}
    QLabel#AssistantSettingsSection {{
        color: {Theme.TEXT_PRIMARY};
        background: transparent;
        border: none;
        font-size: 14px;
        font-weight: 700;
    }}
    QLabel#AssistantSettingsMuted {{
        color: {Theme.TEXT_SECONDARY};
        background: transparent;
        border: none;
        font-size: 12px;
    }}
    QLabel#AssistantSettingsSaveError {{
        color: {Theme.LOG_ERROR};
        background: transparent;
        border: none;
        font-size: 12px;
    }}
    QLineEdit#AssistantConnectionField,
    QComboBox#AssistantModelCombo {{
        min-height: 34px;
        color: {Theme.TEXT_PRIMARY};
        background-color: {Theme.BACKGROUND_MID};
        border: 1px solid {Theme.BORDER};
        border-radius: 5px;
        padding: 2px 9px;
    }}
    QDoubleSpinBox#AssistantExactValue,
    QSpinBox#AssistantExactValue {{
        min-height: 30px;
        color: {Theme.TEXT_PRIMARY};
        background-color: {Theme.BACKGROUND_MID};
        border: 1px solid {Theme.BORDER};
        border-radius: 5px;
        padding: 1px 9px;
    }}
    QDoubleSpinBox#AssistantExactValue::up-button,
    QDoubleSpinBox#AssistantExactValue::down-button,
    QSpinBox#AssistantExactValue::up-button,
    QSpinBox#AssistantExactValue::down-button {{
        width: 0px;
        border: none;
        background: transparent;
    }}
    QLineEdit#AssistantConnectionField:focus,
    QComboBox#AssistantModelCombo:focus,
    QDoubleSpinBox#AssistantExactValue:focus,
    QSpinBox#AssistantExactValue:focus {{
        border-color: {Theme.BLUE_FOCUS_BORDER};
    }}
    QFrame#AssistantModelStatusDot {{
        min-width: 9px;
        max-width: 9px;
        min-height: 9px;
        max-height: 9px;
        border: none;
        border-radius: 4px;
        background-color: {Theme.GRAY_MUTED};
    }}
    QFrame#AssistantModelStatusDot[statusTone="ready"] {{
        background-color: {Theme.LOG_INFO};
    }}
    QFrame#AssistantModelStatusDot[statusTone="warning"] {{
        background-color: {Theme.LOG_WARNING};
    }}
    QFrame#AssistantModelStatusDot[statusTone="error"] {{
        background-color: {Theme.LOG_ERROR};
    }}
    QToolButton#AssistantAdvancedToggle {{
        min-height: 30px;
        color: {Theme.TEXT_MUTED};
        background: transparent;
        border: none;
        border-top: 1px solid {Theme.METRICS_TABLE_GRID};
        padding: 7px 2px 1px 2px;
        text-align: left;
        font-size: 13px;
        font-weight: 600;
    }}
    QToolButton#AssistantAdvancedToggle:hover {{
        color: {Theme.TEXT_PRIMARY};
        background: transparent;
    }}
    QWidget#AssistantAdvancedContent {{
        background: transparent;
        border: 1px solid {Theme.METRICS_TABLE_GRID};
        border-radius: 5px;
    }}
    QPushButton#AssistantModelAction,
    QPushButton#AssistantSecondaryButton {{
        min-height: 34px;
        color: {Theme.TEXT_MUTED};
        background-color: {Theme.BACKGROUND_MID};
        border: 1px solid {Theme.BORDER};
        border-radius: 5px;
        padding: 3px 12px;
    }}
    QPushButton#AssistantModelAction:hover,
    QPushButton#AssistantSecondaryButton:hover {{
        color: {Theme.TEXT_PRIMARY};
        background-color: {Theme.BACKGROUND_LIGHT};
        border-color: {Theme.GRAY_LIGHT};
    }}
    QPushButton#AssistantModelAction[destructive="true"] {{
        color: {Theme.LOG_ERROR};
        background-color: {Theme.BTN_DANGER_BG};
        border-color: {Theme.BTN_DANGER_BORDER};
    }}
    QPushButton#AssistantDisableButton {{
        min-height: 32px;
        color: {Theme.LOG_ERROR};
        background: transparent;
        border: 1px solid {Theme.BTN_DANGER_BORDER};
        border-radius: 5px;
        padding: 3px 12px;
    }}
    QPushButton#AssistantDisableButton:hover {{
        color: {Theme.TEXT_PRIMARY};
        background-color: {Theme.BTN_DANGER_HOVER};
    }}
    QPushButton#AssistantModelAction[destructive="true"]:hover {{
        color: {Theme.TEXT_PRIMARY};
        background-color: {Theme.BTN_DANGER_HOVER};
        border-color: {Theme.ACCENT_ERROR};
    }}
    QPushButton#AssistantPrimaryButton {{
        min-height: 34px;
        color: {Theme.TEXT_PRIMARY};
        background-color: {Theme.BLUE_PRIMARY};
        border: 1px solid transparent;
        border-radius: 5px;
        padding: 3px 18px;
        font-weight: 700;
    }}
    QPushButton#AssistantPrimaryButton:hover {{
        background-color: {Theme.BLUE_HOVER};
    }}
    QPushButton#AssistantPrimaryButton:pressed {{
        background-color: {Theme.BLUE_PRESSED};
    }}
    QPushButton#AssistantPrimaryButton:focus {{
        border-color: {Theme.BLUE_FOCUS_BORDER};
    }}
    QPushButton#AssistantPrimaryButton:disabled {{
        color: {Theme.BTN_DISABLED_TEXT};
        background-color: {Theme.BTN_DISABLED_BG};
        border-color: {Theme.BTN_DISABLED_BORDER};
    }}
    QFrame#AssistantSettingsDivider {{
        color: {Theme.METRICS_TABLE_GRID};
        background-color: {Theme.METRICS_TABLE_GRID};
        border: none;
        max-height: 1px;
    }}
    QProgressBar#AssistantDownloadProgress {{
        min-height: 5px;
        max-height: 5px;
        background-color: {Theme.METRICS_TABLE_BG};
        border: none;
        border-radius: 2px;
        text-align: center;
    }}
    QProgressBar#AssistantDownloadProgress::chunk {{
        background-color: {Theme.BLUE_PRIMARY};
        border-radius: 2px;
    }}
    QScrollArea#AssistantSettingsBodyScroll {{
        background: transparent;
        border: none;
    }}
    QScrollArea#AssistantSettingsBodyScroll > QWidget > QWidget {{
        background: {Theme.BACKGROUND_DARK};
    }}
    QWidget#AssistantAdvancedContent {{
        background: transparent;
        border: none;
    }}
"""


def _discover_models(request: object, url: str, key: str) -> tuple[object, list[str]]:
    """Keep server details and credentials out of worker diagnostics."""
    try:
        return request, workstation.list_models(url, key)
    except Exception:
        return request, []


class ModelSettingsDialog(BaseDialog):
    """Configure the Assistant and observe app-owned operations."""

    def __init__(
        self,
        parent=None,
        config: LLMConfig | None = None,
        agent_manager=None,
        download_lifecycle: ModelDownloadLifecycleContract | None = None,
    ):
        self.agent_manager = agent_manager

        self._persisted_config_pending = config is None
        self.config = config or LLMConfig(device="cpu")
        self.config.normalize_local_runtime()

        # Product composition injects the AgentManager-owned lifecycle. The
        # fallback is parented to the Qt application for standalone dialogs.
        if download_lifecycle is None:
            lifecycle_parent = (
                agent_manager
                if isinstance(agent_manager, QObject)
                else parent
                if isinstance(parent, QObject)
                else QCoreApplication.instance()
            )
            download_lifecycle = ModelDownloadLifecycle(
                parent=lifecycle_parent,
            )
        self.download_lifecycle = download_lifecycle
        self.is_downloading = self.download_lifecycle.active_target is not None
        assistant_runtime = getattr(agent_manager, "assistant_runtime", None)
        self._disabling = (
            getattr(assistant_runtime, "state", None)
            is AssistantRuntimeLifecycleState.DEACTIVATING
            and not self._assistant_is_restarting()
        )
        self._pending_inspection_request_id: int | None = None
        self._current_local_model_state: ModelStatusInspectionResult | None = None
        self._subscriptions: list[QMetaObject.Connection] = []
        self._model_request: object | None = None
        self._refresh_model_id = ""
        self._assistant_runtime_snapshot: AssistantRuntimeSnapshot | None = None

        super().__init__(
            parent=parent,
            title="Assistant Settings",
            width=560,
            height=560,
        )
        self.setMinimumWidth(520)
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_initial_content)
        self._discovery_timer = QTimer(self)
        self._discovery_timer.setSingleShot(True)
        self._discovery_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._discovery_timer.timeout.connect(self._connection_timed_out)

        for signal, slot in (
            (download_lifecycle.progress, self.on_download_progress),
            (download_lifecycle.finished, self.on_download_finished),
            (download_lifecycle.failed, self.on_download_failed),
            (download_lifecycle.cache_cleanup_finished, self.on_cache_cleanup_finished),
            (
                download_lifecycle.inspection_finished,
                self._on_model_inspection_finished,
            ),
            (
                getattr(agent_manager, "assistant_deactivation_finished", None),
                self.on_assistant_deactivation_finished,
            ),
            (
                getattr(agent_manager, "assistant_restart_progress", None),
                self._on_assistant_restart_progress,
            ),
            (
                getattr(agent_manager, "assistant_restart_finished", None),
                self._on_assistant_restart_finished,
            ),
            (
                getattr(assistant_runtime, "runtime_snapshot_changed", None),
                self._on_assistant_runtime_snapshot_changed,
            ),
            (
                getattr(assistant_runtime, "turn_finished", None),
                self.update_validation_state,
            ),
        ):
            if signal is not None:
                self._subscriptions.append(signal.connect(slot))
        current_runtime = getattr(assistant_runtime, "current", None)
        if isinstance(current_runtime, AssistantRuntimeSnapshot):
            self._assistant_runtime_snapshot = current_runtime
        self.load_state()
        self._schedule_fit()

    def init_ui(self):
        """Keep response and lifecycle controls common to both modes."""
        self.setObjectName("AssistantSettingsDialog")
        self.setStyleSheet(f"{self.styleSheet()}\n{_ASSISTANT_SETTINGS_STYLE}")
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.settings_body_scroll = QScrollArea(self)
        self.settings_body_scroll.setObjectName("AssistantSettingsBodyScroll")
        self.settings_body_scroll.setWidgetResizable(True)
        self.settings_body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.settings_body_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.settings_body_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.settings_body_scroll.setMinimumHeight(280)
        self.settings_body_scroll.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )

        self.settings_body = QWidget(self.settings_body_scroll)
        self.settings_body.setObjectName("AssistantSettingsBody")
        layout = QVBoxLayout(self.settings_body)
        layout.setContentsMargins(24, 18, 24, 16)
        layout.setSpacing(12)

        self.heading_label = QLabel("Assistant Settings")
        self.heading_label.setObjectName("AssistantSettingsHeading")
        layout.addWidget(self.heading_label)
        mode_label = self._section_label("Run model on")
        layout.addWidget(mode_label)
        self.mode_control = AssistantSegmentedControl(
            (("local", "Local"), ("workstation", "Workstation")),
            descriptions={
                "local": "Run the model on this device.",
                "workstation": "Send Assistant prompts to your workstation.",
            },
        )
        self.mode_control.setAccessibleName(mode_label.text())
        self.mode_control.selection_changed.connect(self._on_mode_changed)
        layout.addWidget(self.mode_control)

        self.local_controls = QWidget()
        local = QVBoxLayout(self.local_controls)
        local.setContentsMargins(0, 0, 0, 0)
        local.setSpacing(layout.spacing())
        self._add_model_controls(local)
        layout.addWidget(self.local_controls)
        self._add_workstation_controls(layout)
        self._add_response_controls(layout)
        self._add_advanced_controls(layout)
        layout.addStretch()
        self.settings_body_scroll.setWidget(self.settings_body)
        root_layout.addWidget(self.settings_body_scroll, 1)
        self._add_footer(root_layout)

    @staticmethod
    def _action_row() -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(2, 0, 0, 0)
        row.setSpacing(8)
        return row

    def _add_model_controls(self, layout: QVBoxLayout) -> None:
        self.model_section_label = self._section_label("Model")
        layout.addWidget(self.model_section_label)

        # Model Dropdown
        self.local_model_combo = QComboBox()
        self.local_model_combo.setObjectName("AssistantModelCombo")
        self.local_model_combo.setAccessibleName("Assistant model")
        self.local_model_combo.setAccessibleDescription(
            "Select the exact local model used by XBrainLab Assistant."
        )
        self.model_section_label.setBuddy(self.local_model_combo)
        for model_id in LLMConfig.allowed_local_model_ids():
            spec = local_model_spec(model_id)
            self.local_model_combo.addItem(
                spec.label if spec is not None else model_id,
                model_id,
            )
            index = self.local_model_combo.count() - 1
            if spec is not None:
                self.local_model_combo.setItemData(
                    index,
                    (
                        f"{spec.provider} · {spec.parameters} · {spec.license}\n"
                        f"{spec.repo_id}"
                    ),
                    Qt.ItemDataRole.ToolTipRole,
                )
        self.local_model_combo.currentIndexChanged.connect(
            self.check_local_model_status
        )
        self.local_model_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        layout.addWidget(self.local_model_combo)

        self.model_migration_label = QLabel("")
        self.model_migration_label.setObjectName("AssistantSettingsMuted")
        self.model_migration_label.setWordWrap(True)
        self.model_migration_label.setVisible(False)
        layout.addWidget(self.model_migration_label)

        # Status & Actions
        status_layout = self._action_row()
        self.model_status_dot = QFrame(self)
        self.model_status_dot.setObjectName("AssistantModelStatusDot")
        self.model_status_dot.setProperty("statusTone", "neutral")
        status_layout.addWidget(self.model_status_dot)
        self.local_status_label = QLabel("Checking...")
        self.local_status_label.setMinimumWidth(0)
        self.local_status_label.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        status_layout.addWidget(self.local_status_label, 1)

        self.local_action_btn = QPushButton("Checking...")
        self.local_action_btn.setEnabled(False)
        self.local_action_btn.setObjectName("AssistantModelAction")
        self.local_action_btn.setMinimumWidth(110)
        self.local_action_btn.clicked.connect(self.on_local_action_clicked)
        status_layout.addWidget(self.local_action_btn)
        layout.addLayout(status_layout)

        self.download_progress = QProgressBar(self)
        self.download_progress.setObjectName("AssistantDownloadProgress")
        self.download_progress.setRange(0, 100)
        self.download_progress.setValue(0)
        self.download_progress.setTextVisible(False)
        self.download_progress.setVisible(False)
        layout.addWidget(self.download_progress)

    def _add_workstation_controls(self, layout: QVBoxLayout) -> None:
        self.workstation_controls = QWidget()
        body = QVBoxLayout(self.workstation_controls)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)
        layout.addWidget(self.workstation_controls)

        self.workstation_url_input = QLineEdit()
        self.workstation_url_input.setObjectName("AssistantConnectionField")
        heading = QHBoxLayout()
        label = self._section_label("Server URL")
        label.setBuddy(self.workstation_url_input)
        heading.addWidget(label)
        heading.addStretch()
        self.workstation_status_dot = QFrame()
        self.workstation_status_dot.setObjectName("AssistantModelStatusDot")
        heading.addWidget(self.workstation_status_dot)
        self.workstation_status_label = QLabel()
        self.workstation_status_label.setObjectName("AssistantSettingsMuted")
        heading.addWidget(self.workstation_status_label)
        body.addLayout(heading)

        address = QHBoxLayout()
        address.setSpacing(10)
        address.addWidget(self.workstation_url_input, 1)
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setObjectName("AssistantModelAction")
        self.connect_btn.setMinimumWidth(110)
        self.connect_btn.clicked.connect(self._connect_workstation)
        address.addWidget(self.connect_btn)
        body.addLayout(address)

        self.workstation_model_combo = QComboBox()
        self.workstation_model_combo.setObjectName("AssistantModelCombo")
        self.workstation_model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        model = self._section_label("Model")
        model.setBuddy(self.workstation_model_combo)
        body.addWidget(model)
        body.addWidget(self.workstation_model_combo)
        self.workstation_url_input.textChanged.connect(self._forget_connection)
        self.workstation_model_combo.currentIndexChanged.connect(
            self._workstation_model_changed
        )

    def _workstation_model_changed(self) -> None:
        combo = self.workstation_model_combo
        combo.setToolTip(combo.currentData() or "")
        self.update_validation_state()

    def _add_response_controls(self, layout: QVBoxLayout) -> None:
        self.response_style_label = self._section_label("Response style")
        layout.addWidget(self.response_style_label)
        self.response_style_control = AssistantSegmentedControl(
            (
                ("precise", "Precise"),
                ("balanced", "Balanced"),
                ("exploratory", "Varied"),
            ),
            descriptions={
                "precise": "More consistent explanatory wording.",
                "balanced": "Balanced detail and variation.",
                "exploratory": "More varied explanatory wording.",
            },
            parent=self,
        )
        self.response_style_control.selection_changed.connect(
            self._apply_response_style_preset
        )
        layout.addWidget(self.response_style_control)

        self.response_length_label = self._section_label("Response length")
        layout.addWidget(self.response_length_label)
        self.response_length_control = AssistantSegmentedControl(
            (
                ("short", "Short"),
                ("standard", "Standard"),
                ("detailed", "Detailed"),
            ),
            descriptions={
                "short": "Prefer concise explanations.",
                "standard": "Use normal explanatory detail.",
                "detailed": "Allow longer explanations.",
            },
            parent=self,
        )
        self.response_length_control.selection_changed.connect(
            self._apply_response_length_preset
        )
        layout.addWidget(self.response_length_control)

        layout.addWidget(self._section_label("Action confirmation"))
        self.action_confirmation_control = AssistantSegmentedControl(
            tuple((mode.value, mode.value.title()) for mode in ActionConfirmation),
            descriptions={
                "always": "Ask before every action, including opening a dialog.",
                "standard": "Ask before training, saliency, resets and deletions.",
                "never": "Skip all approvals, including resets and resource warnings.",
            },
            parent=self,
        )
        self.action_confirmation_control.set_selected(
            self.config.action_confirmation.value
        )
        self.action_confirmation_control.setEnabled(not self._persisted_config_pending)
        layout.addWidget(self.action_confirmation_control)

    def _add_advanced_controls(self, layout: QVBoxLayout) -> None:
        self.advanced_toggle = QToolButton(self)
        self.advanced_toggle.setObjectName("AssistantAdvancedToggle")
        self.advanced_toggle.setText("Advanced")
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setChecked(False)
        self.advanced_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.advanced_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.advanced_toggle.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.advanced_toggle.toggled.connect(self._set_advanced_visible)
        layout.addWidget(self.advanced_toggle)

        self.advanced_content = QWidget(self.settings_body)
        self.advanced_content.setObjectName("AssistantAdvancedContent")
        advanced_layout = QVBoxLayout(self.advanced_content)
        advanced_layout.setContentsMargins(2, 8, 2, 4)
        advanced_layout.setSpacing(8)

        self.workstation_key_label = self._section_label("API Key (optional)")
        self.workstation_key_input = QLineEdit()
        self.workstation_key_input.setObjectName("AssistantConnectionField")
        self.workstation_key_input.setAccessibleName("API Key")
        self.workstation_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.workstation_key_input.setPlaceholderText("This session only")
        self.workstation_key_input.textChanged.connect(self._reset_connection)
        self.workstation_key_label.setBuddy(self.workstation_key_input)
        advanced_layout.addWidget(self.workstation_key_label)
        advanced_layout.addWidget(self.workstation_key_input)

        self.runtime_group_label = self._section_label("Runtime")
        advanced_layout.addWidget(self.runtime_group_label)

        runtime_layout = self._action_row()
        self.local_runtime_label = QLabel(
            "Environment check: Checking...",
            self.advanced_content,
        )
        self.local_runtime_label.setObjectName("AssistantSettingsMuted")
        self.local_runtime_label.setWordWrap(True)
        runtime_layout.addWidget(self.local_runtime_label, 1)
        self.check_runtime_btn = QPushButton("Check again", self.advanced_content)
        self.check_runtime_btn.setObjectName("AssistantSecondaryButton")
        self.check_runtime_btn.clicked.connect(self.check_local_model_status)
        runtime_layout.addWidget(self.check_runtime_btn)
        advanced_layout.addLayout(runtime_layout)

        self.local_resource_label = QLabel("", self.advanced_content)
        self.local_resource_label.setObjectName("AssistantSettingsMuted")
        self.local_resource_label.setWordWrap(True)
        advanced_layout.addWidget(self.local_resource_label)

        self._add_exact_values(advanced_layout)

        self.assistant_group_label = self._section_label("Assistant")
        advanced_layout.addWidget(self.assistant_group_label)
        assistant_state_layout = self._action_row()
        self.assistant_state_label = QLabel("", self.advanced_content)
        self.assistant_state_label.setObjectName("AssistantSettingsMuted")
        assistant_state_layout.addWidget(self.assistant_state_label, 1)
        self.disable_assistant_btn = QPushButton(
            "Disable",
            self.advanced_content,
        )
        self.disable_assistant_btn.setObjectName("AssistantDisableButton")
        self.disable_assistant_btn.clicked.connect(
            self.on_disable_assistant_clicked,
        )
        assistant_state_layout.addWidget(self.disable_assistant_btn)
        advanced_layout.addLayout(assistant_state_layout)
        self.advanced_content.setVisible(False)
        layout.addWidget(self.advanced_content)

        self._sync_response_presets_from_exact_values()

    def _add_exact_values(self, advanced_layout: QVBoxLayout) -> None:
        self.exact_values_group_label = self._section_label("Exact response values")
        advanced_layout.addWidget(self.exact_values_group_label)

        exact_form = QFormLayout()
        exact_form.setContentsMargins(0, 0, 0, 0)
        exact_form.setHorizontalSpacing(18)
        exact_form.setVerticalSpacing(6)
        exact_form.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        exact_form.setFormAlignment(Qt.AlignmentFlag.AlignLeft)

        self.temperature_spin = QDoubleSpinBox()
        self.temperature_spin.setRange(0.0, 2.0)
        self.temperature_spin.setSingleStep(0.1)
        self.temperature_spin.setDecimals(2)
        self.temperature_spin.setValue(self.config.temperature)
        self.temperature_spin.setToolTip(
            "Controls variety in explanatory answers. Workflow actions always "
            "use deterministic decoding."
        )
        exact_form.addRow("Temperature", self.temperature_spin)

        self.top_p_spin = QDoubleSpinBox()
        self.top_p_spin.setRange(0.0, 1.0)
        self.top_p_spin.setSingleStep(0.05)
        self.top_p_spin.setDecimals(2)
        self.top_p_spin.setValue(self.config.top_p)
        self.top_p_spin.setToolTip("Nucleus sampling cutoff for explanatory answers.")
        exact_form.addRow("Top-p", self.top_p_spin)

        self.max_tokens_spin = QSpinBox()
        self.max_tokens_spin.setRange(64, 8192)
        self.max_tokens_spin.setSingleStep(64)
        self.max_tokens_spin.setValue(self.config.max_new_tokens)
        self.max_tokens_spin.setToolTip(
            "Maximum length of explanatory answers. Workflow actions use a "
            "separate safety limit."
        )
        exact_form.addRow("Maximum tokens", self.max_tokens_spin)
        for spin in (self.temperature_spin, self.top_p_spin, self.max_tokens_spin):
            spin.setObjectName("AssistantExactValue")
            spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
            spin.setFixedWidth(160)
            spin.valueChanged.connect(self._sync_response_presets_from_exact_values)
        advanced_layout.addLayout(exact_form)

    def _footer_message(self, layout: QVBoxLayout, name: str) -> QLabel:
        label = QLabel(self.footer_widget)
        label.setObjectName(name)
        label.setWordWrap(True)
        label.hide()
        layout.addWidget(label)
        return label

    def _add_footer(self, root_layout: QVBoxLayout) -> None:
        self.footer_widget = QWidget(self)
        footer_layout = QVBoxLayout(self.footer_widget)
        footer_layout.setContentsMargins(24, 0, 24, 16)
        footer_layout.setSpacing(12)

        divider = QFrame(self.footer_widget)
        divider.setObjectName("AssistantSettingsDivider")
        divider.setFrameShape(QFrame.Shape.HLine)
        footer_layout.addWidget(divider)

        self.save_error_label = self._footer_message(
            footer_layout, "AssistantSettingsSaveError"
        )
        self.restart_status_label = self._footer_message(
            footer_layout, "AssistantSettingsMuted"
        )

        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(10)
        self.restart_assistant_btn = QPushButton()
        self.restart_assistant_btn.setObjectName("AssistantSecondaryButton")
        self.restart_assistant_btn.clicked.connect(self.on_restart_assistant_clicked)
        btn_layout.addWidget(self.restart_assistant_btn)
        btn_layout.addStretch()
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setObjectName("AssistantSecondaryButton")
        self.btn_cancel.setMinimumWidth(94)
        self.btn_cancel.clicked.connect(self.reject)

        self.btn_activate = QPushButton("Save Changes")
        self.btn_activate.setObjectName("AssistantPrimaryButton")
        self.btn_activate.setMinimumWidth(94)
        self.btn_activate.setEnabled(False)
        self.btn_activate.clicked.connect(self.on_activate_clicked)

        btn_layout.addWidget(self.btn_cancel)
        btn_layout.addWidget(self.btn_activate)
        footer_layout.addLayout(btn_layout)
        root_layout.addWidget(self.footer_widget)

    @staticmethod
    def _section_label(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("AssistantSettingsSection")
        return label

    def _selected_model_id(self) -> str:
        """Return the stable repository id behind the product-facing label."""
        value = self.local_model_combo.currentData()
        return str(value or "").strip()

    def _apply_response_style_preset(self, key: str) -> None:
        values = _RESPONSE_STYLE_PRESETS.get(key)
        if values is None:
            return
        with QSignalBlocker(self.temperature_spin), QSignalBlocker(self.top_p_spin):
            self.temperature_spin.setValue(values[0])
            self.top_p_spin.setValue(values[1])
        self._sync_response_presets_from_exact_values()

    def _apply_response_length_preset(self, key: str) -> None:
        value = _RESPONSE_LENGTH_PRESETS.get(key)
        if value is None:
            return
        with QSignalBlocker(self.max_tokens_spin):
            self.max_tokens_spin.setValue(value)
        self._sync_response_presets_from_exact_values()

    def _sync_response_presets_from_exact_values(self, *_args) -> None:
        # Both spin boxes expose hundredths, as do all the style presets.
        values = (self.temperature_spin.value(), self.top_p_spin.value())
        style_key = next(
            (
                key
                for key, preset in _RESPONSE_STYLE_PRESETS.items()
                if preset == values
            ),
            None,
        )
        length = self.max_tokens_spin.value()
        length_key = next(
            (
                key
                for key, preset in _RESPONSE_LENGTH_PRESETS.items()
                if preset == length
            ),
            None,
        )
        self.response_style_control.set_selected(style_key)
        self.response_length_control.set_selected(length_key)
        custom_values = style_key is None or length_key is None
        self.advanced_toggle.setText(
            "Advanced · Custom" if custom_values else "Advanced"
        )

    def _set_advanced_visible(self, visible: bool) -> None:
        self.advanced_content.setVisible(visible)
        self.advanced_toggle.setArrowType(
            Qt.ArrowType.DownArrow if visible else Qt.ArrowType.RightArrow
        )
        if not visible:
            scrollbar = self.settings_body_scroll.verticalScrollBar()
            if scrollbar is not None:
                scrollbar.setValue(scrollbar.minimum())
        self._schedule_fit()
        if visible and self._using_workstation():
            QTimer.singleShot(0, self._reveal_workstation_settings)

    def _reveal_workstation_settings(self) -> None:
        if self.workstation_key_input.isVisible():
            self.settings_body_scroll.ensureWidgetVisible(self.advanced_content, 0, 12)

    def _schedule_fit(self) -> None:
        """Coalesce content-fit requests in a timer owned by this dialog."""
        self._fit_timer.start(0)

    def _fit_initial_content(self) -> None:
        if not self.isVisible():
            return
        body_layout = self.settings_body.layout()
        if body_layout is not None:
            body_layout.activate()
        footer_layout = self.footer_widget.layout()
        if footer_layout is not None:
            footer_layout.activate()
        body_hint = self.settings_body.sizeHint()
        footer_hint = self.footer_widget.sizeHint()
        self.resize_preserving_center(
            QSize(
                self.width(),
                min(
                    max(
                        body_hint.height()
                        + footer_hint.height()
                        + (self.settings_body_scroll.frameWidth() * 2),
                        1,
                    ),
                    700,
                ),
            )
        )

    @staticmethod
    def _style_property(widget: QWidget, key: str, value: str | bool) -> None:
        widget.setProperty(key, value)
        style = widget.style()
        if style is not None:
            style.unpolish(widget)
            style.polish(widget)

    def _select_configured_model(self) -> None:
        with QSignalBlocker(self.local_model_combo):
            index = self.local_model_combo.findData(self.config.local_model_name)
            if index >= 0:
                self.local_model_combo.setCurrentIndex(index)
        self._update_model_migration_notice()
        self.mode_control.set_selected(self.config.inference_mode)
        with (
            QSignalBlocker(self.workstation_url_input),
            QSignalBlocker(self.workstation_key_input),
        ):
            self.workstation_url_input.setText(self.config.workstation_url)
            self.workstation_key_input.setText(self.config.workstation_api_key)
        self._on_mode_changed()

    def _using_workstation(self) -> bool:
        return self.mode_control.selected_key() == "workstation"

    def _on_mode_changed(self, selection: str | None = None) -> None:
        remote = self._using_workstation()
        # A second click on the active segment must preserve discovery results.
        if selection and self.local_controls.isHidden() == remote:
            return
        if selection:
            self.restart_status_label.hide()
        self.workstation_controls.setVisible(remote)
        self.workstation_key_label.setVisible(remote)
        self.workstation_key_input.setVisible(remote)
        for widget in (
            self.local_controls,
            self.runtime_group_label,
            self.local_runtime_label,
            self.check_runtime_btn,
            self.local_resource_label,
        ):
            widget.setVisible(not remote)
        self._reset_connection()
        if selection and not remote:
            self.check_local_model_status()

    def _forget_connection(self) -> None:
        # Reset edit history too. A key must never follow a URL edit.
        with QSignalBlocker(self.workstation_key_input):
            self.workstation_key_input.setText("")
        self._reset_connection()

    def _reset_connection(self) -> None:
        self._discovery_timer.stop()
        self._model_request = None
        self.workstation_model_combo.clear()
        saved = self.workstation_url_input.text() == self.config.workstation_url
        previous = self.config.workstation_model if saved else ""
        spec = local_model_spec(previous)
        self.workstation_model_combo.setPlaceholderText(
            spec.label if spec else previous or "Select a model"
        )
        self.workstation_model_combo.setToolTip(previous)
        self._connection_status("", Theme.TEXT_SECONDARY)

    def _connection_status(self, message: str, color: str) -> None:
        connected = self.workstation_model_combo.count() > 0
        self.connect_btn.setText("Refresh" if connected else "Connect")
        tone = (
            "error" if color == Theme.LOG_ERROR else "ready" if connected else "neutral"
        )
        self._style_property(self.workstation_status_dot, "statusTone", tone)
        self.workstation_status_dot.setVisible(bool(message))
        self.workstation_status_label.setVisible(bool(message))
        self.workstation_status_label.setText(message)
        self._set_status_text_color(self.workstation_status_label, color)
        self.update_validation_state()
        self._schedule_fit()

    def _connect_workstation(self) -> None:
        self._refresh_model_id = self.workstation_model_combo.currentData() or ""
        self._reset_connection()
        try:
            url = workstation.normalize_url(self.workstation_url_input.text())
        except ValueError:
            self._connection_status(
                "Check the server URL. Use HTTPS or a loopback HTTP address.",
                Theme.LOG_ERROR,
            )
            return
        self._model_request = object()
        self._connection_status("Connecting…", Theme.TEXT_SECONDARY)
        worker = PythonThreadWorker(
            _discover_models,
            self._model_request,
            url,
            self.workstation_key_input.text(),
            name="Workstation model discovery",
            daemon=True,
        )
        worker.signals.result.connect(self._on_models_received)
        try:
            self._discovery_timer.start(_DISCOVERY_TIMEOUT_MS)
            worker.start()
        except RuntimeError:
            self._on_models_received((self._model_request, []))

    def _connection_timed_out(self) -> None:
        # DNS can outlive the HTTP deadline. Retire this request before retry.
        self._model_request = None
        self._connection_status("Connection timed out. Try again.", Theme.LOG_ERROR)

    @pyqtSlot(object)
    def _on_models_received(self, result: tuple[object, list[str]]) -> None:
        request, models = result
        if request is not self._model_request:
            return
        self._discovery_timer.stop()
        self._model_request = None
        if not models:
            self._connection_status(
                "Could not list models. Check the server URL and API key.",
                Theme.LOG_ERROR,
            )
            return
        combo = self.workstation_model_combo
        combo.setPlaceholderText("Select a model")
        previous = self._refresh_model_id
        if (
            not previous
            and self.workstation_url_input.text() == self.config.workstation_url
        ):
            previous = self.config.workstation_model
        with QSignalBlocker(combo):
            for index, model_id in enumerate(models):
                spec = local_model_spec(model_id)
                combo.addItem(spec.label if spec else model_id, model_id)
                combo.setItemData(index, model_id, Qt.ItemDataRole.ToolTipRole)
            combo.setCurrentIndex(0 if len(models) == 1 else combo.findData(previous))
        combo.setToolTip(combo.currentData() or "")
        self._connection_status("Connected", Theme.LOG_INFO)

    def load_state(self):
        """Load lightweight config state and defer cache/runtime inspection."""
        self._select_configured_model()

        self._show_model_status_checking()
        self.update_validation_state()
        dialog_ref = weakref.ref(self)
        QTimer.singleShot(
            0,
            lambda ref=dialog_ref: ModelSettingsDialog._run_deferred_status_check(ref),
        )

    @staticmethod
    def _run_deferred_status_check(dialog_ref) -> None:
        """Start deferred inspection without retaining a closed dialog."""
        dialog = dialog_ref()
        if dialog is not None:
            dialog.check_local_model_status()

    @staticmethod
    def _set_status_text_color(label: QLabel, color: str) -> None:
        """Apply a semantic color without introducing a second dialog palette."""
        label.setStyleSheet(f"color: {color}; background: transparent; border: none;")

    def _show_model_status_checking(self) -> None:
        """Render a non-blocking placeholder while inspection runs."""
        self._current_local_model_state = None
        self.local_status_label.setText("Checking...")
        self._set_status_text_color(self.local_status_label, Theme.TEXT_SECONDARY)
        self._style_property(self.model_status_dot, "statusTone", "neutral")
        self.local_runtime_label.setText("Environment check: Checking...")
        self._set_status_text_color(self.local_runtime_label, Theme.TEXT_SECONDARY)
        self.local_resource_label.setText("")
        # The selected model may differ from the active install. Only the
        # operation that owns Cancel or Cancelling may replace it.
        if self.download_lifecycle.active_target is not None:
            return
        self.local_action_btn.setText("Checking...")
        self._style_property(self.local_action_btn, "destructive", False)
        self.local_action_btn.setEnabled(False)

    def _render_local_model_state(
        self,
        state: ModelStatusInspectionResult,
    ) -> None:
        """Render a coherent model state without re-querying the filesystem."""
        self._current_local_model_state = state
        self._render_local_model_action(state)

        if state.installed:
            self.local_resource_label.setText(
                f"Model cache: {format_bytes(state.current_cache_bytes)} used."
            )
        else:
            self.local_resource_label.setText(
                f"Download size: {format_bytes(state.estimated_download_bytes)}; "
                f"current model cache: {format_bytes(state.current_cache_bytes)}; "
                f"after install: {format_bytes(state.projected_cache_bytes)}."
            )

        if state.runtime_ready:
            status, color, tone = "Ready", Theme.LOG_INFO, "ready"
            detail = state.runtime_message.removeprefix("Local runtime ready.").strip()
            runtime = f"Ready with notes — {detail}" if detail else "Ready"
            runtime_color = Theme.LOG_WARNING if detail else Theme.LOG_INFO
        else:
            missing = "Missing optional packages" in state.runtime_message
            status = "Runtime unavailable" if state.installed else "Not installed"
            color = Theme.LOG_ERROR if state.installed else Theme.TEXT_SECONDARY
            tone = "error" if state.installed or missing else "neutral"
            detail = state.runtime_message.removeprefix("Local runtime unavailable. ")
            runtime = f"Not ready — {detail}"
            runtime_color = Theme.LOG_ERROR if missing else Theme.LOG_WARNING

        self.local_status_label.setText(status)
        self._set_status_text_color(self.local_status_label, color)
        self._style_property(self.model_status_dot, "statusTone", tone)
        self.local_runtime_label.setText(f"Environment check: {runtime}")
        self._set_status_text_color(self.local_runtime_label, runtime_color)

    def _render_local_model_action(
        self,
        state: ModelStatusInspectionResult,
    ) -> None:
        """Project download and runtime ownership onto the cache action."""
        if self.download_lifecycle.active_target is not None:
            return
        if state.installed and self._selected_model_is_loading():
            self.local_action_btn.setText("Loading…")
            self._style_property(self.local_action_btn, "destructive", False)
            self.local_action_btn.setEnabled(False)
            return
        self.local_action_btn.setText("Delete" if state.installed else "Install Model")
        self._style_property(self.local_action_btn, "destructive", state.installed)
        self.local_action_btn.setEnabled(
            not self.is_downloading
            and not self._assistant_is_restarting()
            and not state.diagnostic_message
        )

    def _selected_model_is_loading(self) -> bool:
        """Return whether the runtime is loading the selected local model."""
        snapshot = self._assistant_runtime_snapshot
        if snapshot is None or snapshot.phase is not AssistantRuntimePhase.LOADING:
            return False
        if snapshot.backend_mode not in {"", "local"}:
            return False
        loading_model = snapshot.requested_model_id or snapshot.model_id
        return not loading_model or loading_model == self._selected_model_id()

    def _on_assistant_runtime_snapshot_changed(self, snapshot: object) -> None:
        """Refresh the cache action from the existing runtime owner."""
        if not self._subscriptions:
            return
        if not isinstance(snapshot, AssistantRuntimeSnapshot):
            return
        self._assistant_runtime_snapshot = snapshot
        self.update_validation_state()
        state = self._current_local_model_state
        if state is not None and state.request.model_name == self._selected_model_id():
            self._render_local_model_action(state)

    # One inspection queue is shared by successive dialogs.
    _inspection_ids = count(1)

    def check_local_model_status(self, *_args):
        """Request one coherent status snapshot without blocking the GUI."""
        if not self._subscriptions or self._disabling:
            return
        if self._using_workstation():
            self.update_validation_state()
            return
        request = ModelStatusInspectionRequest(
            request_id=next(self._inspection_ids),
            model_name=self._selected_model_id(),
            cache_dir=self.config.cache_dir,
            device=str(self.config.device),
            load_in_4bit=bool(self.config.load_in_4bit),
            load_persisted_config=self._persisted_config_pending,
        )
        self._pending_inspection_request_id = request.request_id
        self._show_model_status_checking()
        self.update_validation_state()
        if self.download_lifecycle.request_model_inspection(request):
            return
        if self._pending_inspection_request_id != request.request_id:
            return
        self._on_model_inspection_finished(
            ModelStatusInspectionResult.unavailable(
                request,
                "Model status could not be checked. Try again.",
            )
        )

    def _on_model_inspection_finished(self, result: object) -> None:
        """Render only the latest selected-model inspection result."""
        if not self._subscriptions:
            return
        if not isinstance(result, ModelStatusInspectionResult):
            return
        if result.request.request_id != self._pending_inspection_request_id:
            return
        if self._persisted_config_pending and result.resolved_config is not None:
            self.config = result.resolved_config
            self.config.normalize_local_runtime()
            self._persisted_config_pending = False
            self._apply_config_to_controls()
        if result.request.model_name != self._selected_model_id():
            return
        self._pending_inspection_request_id = None
        self.is_downloading = self.download_lifecycle.active_target is not None
        self._render_local_model_state(result)
        self.update_validation_state()

    def _apply_config_to_controls(self) -> None:
        """Render a background-loaded config without emitting new inspections."""
        self._select_configured_model()
        with (
            QSignalBlocker(self.temperature_spin),
            QSignalBlocker(self.top_p_spin),
            QSignalBlocker(self.max_tokens_spin),
        ):
            self.temperature_spin.setValue(self.config.temperature)
            self.top_p_spin.setValue(self.config.top_p)
            self.max_tokens_spin.setValue(self.config.max_new_tokens)
            self.action_confirmation_control.set_selected(
                self.config.action_confirmation.value
            )
            self.action_confirmation_control.setEnabled(True)
        self._sync_response_presets_from_exact_values()

    def _update_model_migration_notice(self) -> None:
        """Present unsupported persisted choices without mutating settings."""
        message = self.config.configured_model_unavailable_message()
        self.model_migration_label.setText(message or "")
        self.model_migration_label.setVisible(bool(message))

    @property
    def local_downloaded(self) -> bool:
        state = self._current_local_model_state
        return state is not None and state.installed

    def on_local_action_clicked(self):
        """Handle local model install/delete/cancel button click."""
        if self.is_downloading:
            self.download_lifecycle.request_cancel()
            self.local_action_btn.setText("Cancelling...")
            self.local_action_btn.setEnabled(False)
            self.update_validation_state()
            return

        if self.local_downloaded:
            self._delete_model()
        else:
            self._start_download()

    def _start_download(self):
        """Begin downloading the selected local model."""
        model_name = self._selected_model_id()
        state = self._current_local_model_state
        if state is None or state.request.model_name != model_name:
            self.check_local_model_status()
            return
        if not state.preflight_ok:
            logger.warning(
                "Model download preflight blocked model=%s cache=%s reason=%s "
                "cleanup_candidates=%s",
                model_name,
                self.config.cache_dir,
                state.preflight_message,
                state.cleanup_candidates,
            )
            cleanup_hint = (
                "\n\nUnused or unsupported model files may need removal."
                if state.cleanup_candidates
                else ""
            )
            show_alert(
                self,
                severity=AlertSeverity.WARNING,
                title="Model Download Blocked",
                message=(
                    "The model download cannot start because the storage or "
                    "model policy check did not pass.\n\n"
                    f"Current cache: {format_bytes(state.current_cache_bytes)}\n"
                    f"Estimated download: "
                    f"{format_bytes(state.estimated_download_bytes)}\n"
                    f"Available disk: "
                    f"{format_bytes(state.available_disk_bytes)}\n"
                    f"Projected cache: "
                    f"{format_bytes(state.projected_cache_bytes)}"
                    f"{cleanup_hint}"
                ),
            )
            self.check_local_model_status()
            return

        started = self.download_lifecycle.start_download(
            model_name,
            self.config.cache_dir,
        )
        if not started:
            self.is_downloading = not self.download_lifecycle.is_idle()
            self.local_status_label.setText(
                "Another install is active"
                if self.is_downloading
                else "Install could not start"
            )
            self._set_status_text_color(self.local_status_label, Theme.LOG_ERROR)
            self._style_property(self.model_status_dot, "statusTone", "error")
            if not self.is_downloading:
                self.local_action_btn.setText("Retry")
            self.update_validation_state()
            return
        self.local_action_btn.setText("Cancel")
        self._show_cache_operation("Installing...")

    def _show_cache_operation(self, text: str) -> None:
        self.is_downloading = True
        self.local_status_label.setText(text)
        self._set_status_text_color(self.local_status_label, Theme.TEXT_SECONDARY)
        self._style_property(self.model_status_dot, "statusTone", "neutral")
        self.download_progress.setRange(0, 0)
        self.download_progress.setVisible(True)
        self._schedule_fit()
        self.update_validation_state()

    def _delete_model(self):
        """Delete the selected local model from cache after confirmation."""
        repo_id = self._selected_model_id()
        if not self._model_deletion_is_allowed(repo_id):
            return
        if not self._confirm_destructive_action(
            title="Delete Model",
            text=(
                f"Delete {repo_id} from this device?\n\nYou can install it again later."
            ),
            confirm_text="Delete Model",
        ):
            return
        if not self._model_deletion_is_allowed(repo_id):
            return

        started = self.download_lifecycle.request_cache_removal(
            repo_id,
            self.config.cache_dir,
            reason=ModelCacheCleanupReason.USER_DELETE,
        )
        if not started:
            show_alert(
                self,
                severity=AlertSeverity.WARNING,
                title="Model Cleanup Busy",
                message="Another model download or cleanup is still active.",
            )
            return
        self.local_action_btn.setEnabled(False)
        self._show_cache_operation("Removing...")

    def _confirm_destructive_action(
        self,
        *,
        title: str,
        text: str,
        confirm_text: str,
    ) -> bool:
        """Return true only when the explicit dangerous action was clicked."""
        return ask_confirmation(
            self,
            severity=AlertSeverity.WARNING,
            title=title,
            message=text,
            confirm_text=confirm_text,
            destructive=True,
        )

    def _model_deletion_is_allowed(self, repo_id: str) -> bool:
        """Keep deletion warnings inside this dialog's modal hierarchy."""
        blocked = self._selected_model_is_loading()
        if self.agent_manager is not None:
            blocked = blocked or not self.agent_manager.prepare_model_deletion(repo_id)
        if not blocked:
            return True
        show_alert(
            self,
            severity=AlertSeverity.WARNING,
            title="Assistant Model In Use",
            message=(
                "The Assistant is using this model. Open Advanced, choose Disable, "
                "and wait for unloading to finish before deleting it."
            ),
        )
        return False

    def on_download_progress(self, percent, msg):
        """Handle download progress updates.

        Args:
            percent: Download completion percentage.
            msg: Reviewed backend progress detail for the compact UI.

        """
        target = self.download_lifecycle.active_target
        if target is None or target.repo_id == self._selected_model_id():
            value = int(percent)
            if value >= 99:
                self.local_status_label.setText("Finalizing and verifying model…")
                self.download_progress.setRange(0, 0)
            elif 0 < value < 99:
                detail = str(msg)
                self.local_status_label.setText(
                    detail
                    if detail.startswith("Downloaded ")
                    else f"Downloading model files… about {value}%"
                )
                self.download_progress.setRange(0, 100)
                self.download_progress.setValue(value)
            else:
                self.local_status_label.setText("Preparing download…")
                self.download_progress.setRange(0, 0)
            self._set_status_text_color(self.local_status_label, Theme.TEXT_SECONDARY)
            self._style_property(self.model_status_dot, "statusTone", "neutral")
            self.download_progress.setVisible(True)

    def on_download_finished(self, outcome: object):
        """Handle successful download completion."""
        if not isinstance(outcome, ModelDownloadOutcome):
            return
        self.is_downloading = not self.download_lifecycle.is_idle()
        self.download_progress.setVisible(False)
        self.check_local_model_status()
        show_alert(
            self,
            severity=AlertSeverity.INFORMATION,
            title="Success",
            message="Model downloaded successfully!",
        )

    def on_download_failed(self, outcome: object):
        """Handle download failure."""
        if not isinstance(outcome, ModelDownloadOutcome):
            return
        self.is_downloading = not self.download_lifecycle.is_idle()
        self.download_progress.setVisible(False)
        self._schedule_fit()
        selected_target = outcome.target.repo_id == self._selected_model_id()
        if outcome.cancelled:
            self.check_local_model_status()
            return
        logger.error(
            "Model download failed model=%s diagnostic=%s",
            outcome.target.repo_id,
            outcome.diagnostic_message or outcome.message,
        )
        if selected_target:
            # A check during installation may have seen a partial snapshot.
            # Retry must inspect the cache again before offering an action.
            self._pending_inspection_request_id = None
            self._current_local_model_state = None
            self.is_downloading = self.download_lifecycle.active_target is not None
            self.local_action_btn.setEnabled(
                not self.is_downloading and not self._assistant_is_restarting()
            )
            self.local_status_label.setText(
                "Install timed out"
                if outcome.failure_code is ModelDownloadFailureCode.TIMEOUT
                else "Install failed"
            )
            self._set_status_text_color(self.local_status_label, Theme.LOG_ERROR)
            self._style_property(self.model_status_dot, "statusTone", "error")
            self.local_action_btn.setText("Retry")
            self.download_progress.setVisible(False)
            self.update_validation_state()
            self._schedule_fit()
        else:
            self.check_local_model_status()
        show_alert(
            self,
            severity=AlertSeverity.CRITICAL,
            title="Download Failed",
            message=model_download_public_failure_message(outcome),
        )

    def on_cache_cleanup_finished(self, result: object) -> None:
        """Render explicit deletion after app-owned recursive cleanup terminal."""
        if not isinstance(result, ModelCacheCleanupResult):
            return
        if result.reason is not ModelCacheCleanupReason.USER_DELETE:
            return
        self.is_downloading = not self.download_lifecycle.is_idle()
        self.download_progress.setVisible(False)
        self._schedule_fit()
        self.check_local_model_status()
        if not result.ok:
            logger.error(
                "Model cleanup failed model=%s diagnostics=%s",
                result.target.repo_id,
                result.diagnostic_errors,
            )
            show_alert(
                self,
                severity=AlertSeverity.WARNING,
                title="Model Cleanup Failed",
                message=result.public_message,
            )

    def _runtime_busy(self) -> bool:
        """Recheck the owner even when a turn began after the last render."""
        runtime = getattr(self.agent_manager, "assistant_runtime", None)
        state = getattr(runtime, "state", AssistantRuntimeLifecycleState.OPEN)
        snapshot = getattr(runtime, "current", None)
        return (
            self._assistant_is_restarting()
            or state is not AssistantRuntimeLifecycleState.OPEN
            or getattr(runtime, "turn_in_flight", False) is True
            # A timed-out load retains ownership until a terminal worker reply.
            or getattr(runtime, "expected_activation_id", None) is not None
            or getattr(snapshot, "phase", None) is AssistantRuntimePhase.LOADING
        )

    def update_validation_state(self):
        """Require readiness for the selected mode before Save or Enable."""
        if not self._subscriptions:
            return
        model_name = self._selected_model_id()
        state = self._current_local_model_state
        runtime_ready = (
            state is not None
            and state.request.model_name == model_name
            and state.installed
            and state.runtime_ready
        )
        self.btn_activate.setText(
            "Save Changes" if self.config.local_model_enabled else "Enable Assistant"
        )
        self.assistant_state_label.setText(
            "Assistant is enabled"
            if self.config.local_model_enabled
            else "Assistant is disabled"
        )
        restarting = self._assistant_is_restarting()
        available = not (
            self.is_downloading
            or restarting
            or self._disabling
            or self._persisted_config_pending
        )
        enabled = available and bool(self.config.local_model_enabled)
        self.mode_control.setEnabled(available)
        self.workstation_controls.setEnabled(available)
        self.workstation_key_input.setEnabled(available)
        self.connect_btn.setEnabled(self._model_request is None)
        self.workstation_model_combo.setEnabled(
            self.workstation_model_combo.count() > 0
        )
        remote = self._using_workstation()
        if remote:
            runtime_ready = self.workstation_model_combo.currentIndex() >= 0
        self.btn_activate.setEnabled(
            available and runtime_ready and not self._runtime_busy()
        )
        self.disable_assistant_btn.setEnabled(enabled)
        self.disable_assistant_btn.setText(
            "Disabling…" if self._disabling else "Disable"
        )
        # Restart always uses persisted settings, never the unsaved mode.
        saved_mode = self.mode_control.selected_key() == self.config.inference_mode
        self.restart_assistant_btn.setEnabled(
            enabled
            and saved_mode
            and callable(getattr(self.agent_manager, "request_assistant_restart", None))
        )
        action = "Reconnect" if remote else "Restart Assistant"
        pending = "Reconnecting…" if remote else "Restarting…"
        self.restart_assistant_btn.setText(pending if restarting else action)
        if not saved_mode:
            tooltip = "Save the new mode first."
        elif remote:
            tooltip = "Reconnect to the saved workstation and clear this conversation."
        else:
            tooltip = (
                "Reload the saved Assistant settings and clear this conversation. "
                "EEG data and running analysis are kept."
            )
        self.restart_assistant_btn.setToolTip(tooltip)
        self.local_model_combo.setEnabled(not restarting)
        if restarting:
            self.local_action_btn.setEnabled(False)

    def _assistant_is_restarting(self) -> bool:
        """Read ownership from the manager, never infer it from visible copy."""
        return (
            getattr(self.agent_manager, "assistant_restart_in_progress", False) is True
        )

    def on_restart_assistant_clicked(self) -> None:
        """Confirm conversation loss, then delegate to the existing runtime owner."""
        if self.agent_manager is None or not self.restart_assistant_btn.isEnabled():
            return
        remote = self._using_workstation()
        if not ask_confirmation(
            self,
            severity=AlertSeverity.WARNING,
            title="Reconnect to workstation?" if remote else "Restart Assistant?",
            message=(
                "Your current conversation will be cleared.\n"
                "Running analyses will continue."
            ),
            confirm_text="Reconnect" if remote else "Restart",
            confirm_on_right=True,
            compact_confirmation=True,
        ):
            return
        result = self.agent_manager.request_assistant_restart()
        if not isinstance(result, RuntimeCommandAdmissionResult):
            self._on_assistant_restart_finished(
                False, "Assistant returned an invalid restart result."
            )
        elif not result.accepted:
            self._on_assistant_restart_finished(
                False, result.message or "Assistant could not restart."
            )
        else:
            self.update_validation_state()

    def _on_assistant_restart_progress(self, message: str) -> None:
        if not self._subscriptions:
            return
        if self.config.inference_mode == "workstation":
            message = "Reconnecting to the saved workstation…"
        self.restart_status_label.setText(message)
        self._set_status_text_color(self.restart_status_label, Theme.TEXT_SECONDARY)
        self.restart_status_label.setVisible(True)
        self.update_validation_state()
        self._schedule_fit()

    def _on_assistant_restart_finished(self, ok: bool, message: str) -> None:
        if not self._subscriptions:
            return
        if ok and self.config.inference_mode == "workstation":
            message = "Reconnected."
        self.restart_status_label.setText(message)
        self._set_status_text_color(
            self.restart_status_label, Theme.LOG_INFO if ok else Theme.LOG_ERROR
        )
        self.restart_status_label.setVisible(True)
        self.update_validation_state()
        if self._current_local_model_state is not None:
            self._render_local_model_action(self._current_local_model_state)
        self._schedule_fit()

    def _local_candidate(self) -> LLMConfig | None:
        model_id = self._selected_model_id()
        state = self._current_local_model_state
        if state is None or state.request.model_name != model_id:
            show_alert(
                self,
                severity=AlertSeverity.WARNING,
                title="Model Status Pending",
                message=(
                    "Wait for the selected model status check to finish, then "
                    "try again."
                ),
            )
            self.check_local_model_status()
            return None

        if not state.installed or not state.runtime_ready:
            show_alert(
                self,
                severity=AlertSeverity.CRITICAL,
                title="Local Runtime Unavailable",
                message=state.runtime_message,
            )
            return None

        candidate = self.config.for_local_model(model_id)
        candidate.local_runtime_notice_acknowledged = True
        return candidate

    def on_activate_clicked(self):
        """Save settings, persist configuration, and accept the dialog."""
        if not self._subscriptions or self._disabling or self._persisted_config_pending:
            return
        if self._runtime_busy() or self.is_downloading:
            self.update_validation_state()
            return
        candidate: LLMConfig | None
        if self._using_workstation():
            if not self.btn_activate.isEnabled():
                return
            candidate = self.config.for_workstation(
                self.workstation_url_input.text(),
                self.workstation_model_combo.currentData(),
                self.workstation_key_input.text(),
            )
        else:
            candidate = self._local_candidate()
            if candidate is None:
                return
        candidate.local_model_enabled = True
        candidate.action_confirmation = ActionConfirmation(
            self.action_confirmation_control.selected_key()
            or ActionConfirmation.STANDARD
        )
        candidate.temperature = self.temperature_spin.value()
        candidate.top_p = self.top_p_spin.value()
        candidate.max_new_tokens = self.max_tokens_spin.value()
        if not candidate.save_to_file():
            logger.error("Assistant settings could not be persisted")
            self.save_error_label.setText(
                "Settings could not be saved. Check that your XBrainLab settings "
                "folder is writable, then try again."
            )
            self.save_error_label.setVisible(True)
            self._schedule_fit()
            return

        self.config = candidate
        self.save_error_label.clear()
        self.save_error_label.setVisible(False)
        self.accept()

    def on_disable_assistant_clicked(self) -> None:
        """Confirm and request true runtime deactivation from the existing owner."""
        if not self.disable_assistant_btn.isEnabled():
            return
        if not self._confirm_destructive_action(
            title="Disable Assistant",
            text=(
                "Disable Assistant and unload the local model?\n\n"
                if self.config.inference_mode == "local"
                else "Disable Assistant and disconnect from the workstation?\n\n"
            )
            + (
                "The model cache, response settings, and EEG workflow will be kept. "
                "The current Assistant conversation will be cleared."
            ),
            confirm_text="Disable Assistant",
        ):
            return
        request = getattr(
            self.agent_manager,
            "request_assistant_deactivation",
            None,
        )
        if not callable(request):
            show_alert(
                self,
                severity=AlertSeverity.WARNING,
                title="Assistant Unavailable",
                message="Assistant cannot be disabled safely from this dialog.",
            )
            return
        # The owner can publish the terminal result inside the request.
        self._disabling = True
        self.update_validation_state()
        result = request(self.config)
        if isinstance(result, RuntimeCommandAdmissionResult) and result.accepted:
            return
        self._disabling = False
        self.update_validation_state()
        if (
            isinstance(result, RuntimeCommandAdmissionResult)
            and result.status is RuntimeCommandAdmissionStatus.BUSY
        ):
            show_alert(
                self,
                severity=AlertSeverity.INFORMATION,
                title="Assistant Is Busy",
                message=result.message,
            )
            return
        message = (
            result.message or "Assistant could not be disabled safely."
            if isinstance(result, RuntimeCommandAdmissionResult)
            else "Assistant returned an invalid disable result."
        )
        show_alert(
            self,
            severity=AlertSeverity.WARNING,
            title="Assistant Could Not Be Disabled",
            message=message,
        )

    def on_assistant_deactivation_finished(self, ok: bool, message: str) -> None:
        """Render only the terminal result published by the runtime owner."""
        if not self._subscriptions:
            return
        self._disabling = False
        if ok:
            self.config.local_model_enabled = False
            self.config.workstation_api_key = ""
            self._forget_connection()
            self.save_error_label.clear()
            self.save_error_label.setVisible(False)
        else:
            self.save_error_label.setText(
                message or "Assistant could not be disabled safely."
            )
            self.save_error_label.setVisible(True)
            self._schedule_fit()
        if self._persisted_config_pending or self._current_local_model_state is None:
            self.check_local_model_status()
        else:
            self.update_validation_state()

    def done(self, result: int) -> None:
        """Release dialog connections on both accept and reject."""
        self._detach_download_observers()
        super().done(result)

    def closeEvent(self, event):  # noqa: N802
        self._detach_download_observers()
        super().closeEvent(event)

    def showEvent(self, event):  # noqa: N802
        """Fit the collapsed product form after Qt resolves visible size hints."""
        super().showEvent(event)
        self._schedule_fit()

    def _detach_download_observers(self) -> None:
        """Disconnect exactly the signals this dialog subscribed to."""
        if not self._subscriptions:
            return
        self._discovery_timer.stop()
        self._model_request = None
        with QSignalBlocker(self.workstation_key_input):
            self.workstation_key_input.setText("")
        for connection in self._subscriptions:
            QObject.disconnect(connection)
        self._subscriptions.clear()
        self._pending_inspection_request_id = None
        if self.is_downloading:
            self.download_lifecycle.request_cancel()

    def get_result(self):
        """Return the configured Assistant settings."""
        return self.config
