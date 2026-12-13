"""Unit tests for the local-only assistant settings dialog."""

from __future__ import annotations

from itertools import pairwise
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import QPushButton

from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
    AssistantRuntimeSnapshot,
)
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.downloader import (
    MODEL_DOWNLOAD_TIMEOUT_PUBLIC_MESSAGE,
    ModelDownloadFailureCode,
    ModelDownloadOutcome,
    ModelDownloadStatus,
    ModelDownloadTarget,
)
from XBrainLab.llm.core.model_catalog import local_model_spec
from XBrainLab.llm.core.model_download_lifecycle import (
    ModelCacheCleanupReason,
    ModelCacheCleanupRequest,
    ModelCacheCleanupResult,
    ModelStatusInspectionRequest,
    ModelStatusInspectionResult,
)
from XBrainLab.ui.components.assistant_runtime_lifecycle import (
    AssistantRuntimeLifecycleState,
    RuntimeCommandAdmissionResult,
    RuntimeCommandAdmissionStatus,
)


class _FakeDownloadLifecycle(QObject):
    progress = pyqtSignal(int, str)
    finished = pyqtSignal(object)
    failed = pyqtSignal(object)
    terminal = pyqtSignal(bool, str)
    cache_cleanup_finished = pyqtSignal(object)
    inspection_finished = pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        self.idle = True
        self.cancel_requests = 0
        self.start_requests: list[tuple[str, str]] = []
        self.removal_requests: list[tuple[str, str, ModelCacheCleanupReason]] = []
        self.inspection_requests: list[ModelStatusInspectionRequest] = []
        self.active_target: ModelDownloadTarget | None = None

    def start_download(self, repo_id: str, cache_dir: str) -> bool:
        if not self.idle:
            return False
        self.idle = False
        self.start_requests.append((repo_id, cache_dir))
        self.active_target = ModelDownloadTarget.create(repo_id, cache_dir)
        return True

    def request_cancel(self) -> bool:
        self.cancel_requests += 1
        return self.idle

    def request_shutdown(self) -> bool:
        return self.request_cancel()

    def request_cache_removal(
        self,
        repo_id: str,
        cache_dir: str,
        *,
        reason: ModelCacheCleanupReason,
    ) -> bool:
        if not self.idle:
            return False
        self.idle = False
        self.removal_requests.append((repo_id, cache_dir, reason))
        return True

    def is_idle(self) -> bool:
        return self.idle

    def request_model_inspection(
        self,
        request: ModelStatusInspectionRequest,
    ) -> bool:
        self.inspection_requests.append(request)
        return True

    def complete_inspection(
        self,
        *,
        installed: bool = True,
        runtime_ready: bool = True,
        runtime_message: str = "Local runtime ready.",
        current_cache_bytes: int = 0,
        estimated_download_bytes: int = 8_000_000_000,
        projected_cache_bytes: int = 8_000_000_000,
        available_disk_bytes: int = 100_000_000_000,
        preflight_ok: bool = True,
        preflight_message: str = "Ready",
        cleanup_candidates: tuple[str, ...] = (),
        resolved_config: LLMConfig | None = None,
    ) -> ModelStatusInspectionResult:
        request = self.inspection_requests[-1]
        result = ModelStatusInspectionResult(
            request=request,
            installed=installed,
            runtime_ready=runtime_ready,
            runtime_message=runtime_message,
            estimated_download_bytes=estimated_download_bytes,
            current_cache_bytes=current_cache_bytes,
            projected_cache_bytes=projected_cache_bytes,
            available_disk_bytes=available_disk_bytes,
            preflight_ok=preflight_ok,
            preflight_message=preflight_message,
            cleanup_candidates=cleanup_candidates,
            resolved_config=resolved_config,
        )
        self.inspection_finished.emit(result)
        return result


class _FakeAgentManager(QObject):
    assistant_deactivation_finished = pyqtSignal(bool, str)
    assistant_restart_progress = pyqtSignal(str)
    assistant_restart_finished = pyqtSignal(bool, str)

    def __init__(
        self,
        result: RuntimeCommandAdmissionResult,
        *,
        runtime=None,
    ) -> None:
        super().__init__()
        self.result = result
        self.deactivation_configs: list[LLMConfig] = []
        self.assistant_runtime = runtime
        self.deletion_checks = 0
        self.assistant_restart_in_progress = False
        self.restart_requests = 0

    def request_assistant_restart(self) -> RuntimeCommandAdmissionResult:
        self.restart_requests += 1
        if self.result.accepted:
            self.assistant_restart_in_progress = True
            self.assistant_restart_progress.emit("Stopping Assistant…")
        return self.result

    def finish_restart(self, ok: bool, message: str) -> None:
        self.assistant_restart_in_progress = False
        self.assistant_restart_finished.emit(ok, message)

    def request_assistant_deactivation(
        self,
        config: LLMConfig,
    ) -> RuntimeCommandAdmissionResult:
        self.deactivation_configs.append(config)
        return self.result

    def prepare_model_deletion(self, _model_name: str) -> bool:
        self.deletion_checks += 1
        runtime = self.assistant_runtime
        return bool(
            runtime is None or not runtime.active_local_runtime_blocks_model_deletion()
        )


class _FakeRuntimeLifecycle(QObject):
    runtime_snapshot_changed = pyqtSignal(object)
    state = AssistantRuntimeLifecycleState.OPEN

    def __init__(self, snapshot: AssistantRuntimeSnapshot) -> None:
        super().__init__()
        self.current = snapshot

    def publish(self, snapshot: AssistantRuntimeSnapshot) -> None:
        self.current = snapshot
        self.runtime_snapshot_changed.emit(snapshot)

    def active_local_runtime_blocks_model_deletion(self) -> bool:
        return self.current.phase in {
            AssistantRuntimePhase.LOADING,
            AssistantRuntimePhase.READY,
        }


@pytest.fixture
def config():
    cfg = LLMConfig()
    cfg.inference_mode = "local"
    cfg.active_mode = "local"
    cfg.model_name = LLMConfig.default_local_model_id()
    cfg.device = "cpu"
    cfg.local_model_enabled = True
    return cfg


def _ready_snapshot(config):
    return AssistantRuntimeSnapshot(
        phase=AssistantRuntimePhase.READY,
        initialized=True,
        backend_mode="local",
        model_id=config.model_name,
    )


def _loading_snapshot(config):
    return AssistantRuntimeSnapshot(
        phase=AssistantRuntimePhase.LOADING,
        initialized=False,
        backend_mode="local",
        requested_model_id=config.model_name,
    )


def _settings(qtbot, config=None, *, manager=None, lifecycle=None):
    from XBrainLab.ui.dialogs.model_settings_dialog import ModelSettingsDialog

    created = ModelSettingsDialog(
        config=config,
        agent_manager=manager,
        download_lifecycle=lifecycle or _FakeDownloadLifecycle(),
    )
    qtbot.addWidget(created)
    return created


def _manager(command, runtime=None):
    return _FakeAgentManager(
        RuntimeCommandAdmissionResult(
            command_name=command, status=RuntimeCommandAdmissionStatus.ACCEPTED
        ),
        runtime=runtime,
    )


def _runtime_dialog(qtbot, config, snapshot: AssistantRuntimeSnapshot):
    runtime = _FakeRuntimeLifecycle(snapshot)
    created = _settings(qtbot, config, manager=_manager("deactivate", runtime))
    return created, created.download_lifecycle, runtime


@pytest.fixture
def dialog(qtbot, config):
    return _settings(qtbot, config, manager=_manager("restart"))


@pytest.fixture
def download_target(dialog):
    return ModelDownloadTarget.create(
        dialog.local_model_combo.currentData(),
        dialog.config.cache_dir,
    )


class TestAssistantRestartSettings:
    @pytest.fixture
    def restart_dialog(self, qtbot, dialog):
        lifecycle = dialog.download_lifecycle
        dialog.show()
        qtbot.waitUntil(lambda: bool(lifecycle.inspection_requests))
        lifecycle.complete_inspection()
        return dialog, dialog.agent_manager, lifecycle

    def test_cancel_restart_preserves_settings_and_makes_no_request(
        self, restart_dialog
    ):
        dialog, manager, _ = restart_dialog
        assert dialog.restart_assistant_btn.isEnabled()
        assert not dialog.advanced_content.isVisible()
        with patch(
            "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation",
            return_value=False,
        ):
            dialog.restart_assistant_btn.click()
        assert manager.restart_requests == 0
        assert dialog.config.local_model_enabled
        assert dialog.btn_activate.isEnabled()

    @pytest.mark.parametrize("ok", [True, False])
    def test_pending_restart_blocks_duplicate_and_settings_actions(
        self, restart_dialog, ok
    ):
        dialog, manager, lifecycle = restart_dialog
        with patch(
            "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation",
            return_value=True,
        ):
            dialog.restart_assistant_btn.click()
            dialog.restart_assistant_btn.click()
        assert manager.restart_requests == 1
        assert not dialog.restart_assistant_btn.isEnabled()
        assert not dialog.btn_activate.isEnabled()
        assert not dialog.disable_assistant_btn.isEnabled()
        assert not dialog.local_action_btn.isEnabled()
        assert dialog.btn_cancel.isEnabled()
        manager.assistant_restart_progress.emit("Loading saved model…")
        lifecycle.complete_inspection()
        assert not dialog.btn_activate.isEnabled()
        assert not dialog.local_action_btn.isEnabled()
        assert dialog.restart_status_label.text() == "Loading saved model…"
        message = (
            "Assistant restarted." if ok else "Assistant could not restart. Try again."
        )
        manager.finish_restart(ok, message)
        assert dialog.restart_status_label.text() == message
        assert dialog.restart_assistant_btn.isEnabled()
        assert dialog.btn_activate.isEnabled()
        assert dialog.config.local_model_enabled

    def test_rejected_restart_does_not_claim_progress(self, restart_dialog):
        dialog, manager, _ = restart_dialog
        manager.result = RuntimeCommandAdmissionResult(
            command_name="restart",
            status=RuntimeCommandAdmissionStatus.REJECTED,
            message="Assistant cleanup is still pending.",
        )
        with patch(
            "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation",
            return_value=True,
        ):
            dialog.restart_assistant_btn.click()
        assert dialog.restart_status_label.text() == manager.result.message
        assert dialog.restart_assistant_btn.isEnabled()

    def test_closed_dialog_detaches_restart_observers(self, restart_dialog):
        dialog, manager, _ = restart_dialog
        dialog.reject()
        before = dialog.restart_status_label.text()
        manager.assistant_restart_progress.emit("Stopping Assistant…")
        manager.finish_restart(False, "A late result")
        assert dialog.restart_status_label.text() == before

    def test_queued_restart_update_cannot_mutate_closed_dialog(
        self, restart_dialog, qtbot
    ):
        dialog, manager, _ = restart_dialog
        manager.assistant_restart_progress.disconnect(
            dialog._on_assistant_restart_progress
        )
        manager.assistant_restart_progress.connect(
            dialog._on_assistant_restart_progress,
            Qt.ConnectionType.QueuedConnection,
        )
        manager.assistant_restart_progress.emit("Stopping Assistant…")
        dialog.reject()
        delivered = []
        QTimer.singleShot(0, lambda: delivered.append(True))
        qtbot.waitUntil(lambda: bool(delivered))
        assert dialog.restart_status_label.text() == ""

    def test_footer_buttons_fit_at_minimum_width(self, restart_dialog, qtbot):
        dialog, _, _ = restart_dialog
        dialog.resize(dialog.minimumWidth(), dialog.height())
        qtbot.waitUntil(lambda: dialog.restart_assistant_btn.isVisible())
        buttons = (dialog.restart_assistant_btn, dialog.btn_cancel, dialog.btn_activate)
        for button in buttons:
            assert dialog.footer_widget.rect().contains(button.geometry())
            assert button.width() >= button.sizeHint().width()
        for left, right in pairwise(buttons):
            assert left.geometry().right() < right.geometry().left()


class TestModelSettingsInit:
    def test_creates_dialog(self, dialog):
        assert dialog.windowTitle() == "Assistant Settings"
        assert dialog.isVisible() is False

    def test_constructor_defers_cache_scan_and_runtime_probe(
        self,
        qtbot,
        config,
    ):
        lifecycle = _FakeDownloadLifecycle()
        with (
            patch(
                "XBrainLab.llm.core.model_download_lifecycle.plan_model_download",
                side_effect=AssertionError("cache scan ran in constructor"),
            ),
            patch.object(
                config,
                "has_local_model_cache",
                side_effect=AssertionError("cache probe ran in constructor"),
            ),
            patch.object(
                config,
                "inspect_local_backend",
                side_effect=AssertionError("runtime probe ran in constructor"),
            ),
        ):
            created = _settings(qtbot, config, lifecycle=lifecycle)

        assert lifecycle.inspection_requests == []
        assert created.local_status_label.text() == "Checking..."
        qtbot.waitUntil(lambda: len(lifecycle.inspection_requests) == 1, timeout=1000)

    def test_constructor_defers_persisted_config_and_torch_defaults(self, qtbot):
        lifecycle = _FakeDownloadLifecycle()
        with patch.object(
            LLMConfig,
            "load_from_file",
            side_effect=AssertionError("persisted config loaded in constructor"),
        ):
            created = _settings(qtbot, lifecycle=lifecycle)
        assert lifecycle.inspection_requests == []
        qtbot.waitUntil(lambda: len(lifecycle.inspection_requests) == 1, timeout=1000)
        assert lifecycle.inspection_requests[0].load_persisted_config is True
        assert not created.disable_assistant_btn.isEnabled()
        created.reject()
        reopened = _settings(qtbot, lifecycle=lifecycle)
        qtbot.waitUntil(lambda: len(lifecycle.inspection_requests) == 2)
        old, new = lifecycle.inspection_requests
        lifecycle.inspection_finished.emit(
            ModelStatusInspectionResult.unavailable(old, "stale")
        )
        assert reopened.local_status_label.text() == "Checking..."
        lifecycle.inspection_finished.emit(
            ModelStatusInspectionResult.unavailable(new, "failed")
        )
        assert not reopened.disable_assistant_btn.isEnabled()
        reopened.check_local_model_status()
        assert lifecycle.inspection_requests[-1].load_persisted_config
        lifecycle.complete_inspection(
            resolved_config=LLMConfig(device="cpu", temperature=0.6)
        )
        assert reopened.config.temperature == 0.6
        assert reopened.disable_assistant_btn.isEnabled()

    def test_immediate_disable_failure_does_not_leave_dialog_busy(
        self, dialog, monkeypatch
    ):
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection()
        assert dialog.btn_activate.isEnabled()

        def fail(_config):
            dialog.agent_manager.assistant_deactivation_finished.emit(
                False, "save failed"
            )
            return RuntimeCommandAdmissionResult(
                command_name="deactivate", status=RuntimeCommandAdmissionStatus.ACCEPTED
            )

        monkeypatch.setattr(
            dialog.agent_manager, "request_assistant_deactivation", fail
        )
        with patch(
            "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation",
            return_value=True,
        ):
            dialog.on_disable_assistant_clicked()
        assert dialog.save_error_label.text() == "save failed"
        assert dialog.disable_assistant_btn.isEnabled()
        assert dialog.btn_activate.isEnabled()

    def test_combo_has_only_approved_local_models(self, dialog):
        model_labels = [
            dialog.local_model_combo.itemText(i)
            for i in range(dialog.local_model_combo.count())
        ]
        model_ids = [
            dialog.local_model_combo.itemData(i)
            for i in range(dialog.local_model_combo.count())
        ]

        assert model_ids == LLMConfig.allowed_local_model_ids()
        assert model_ids == [
            "ibm-granite/granite-4.0-micro",
            "ibm-granite/granite-3.3-2b-instruct",
        ]
        expected_labels: list[str] = []
        for model_id in model_ids:
            spec = local_model_spec(model_id)
            assert spec is not None
            expected_labels.append(spec.label)
        assert model_labels == expected_labels
        assert all("/" not in label for label in model_labels)
        assert all("Qwen" not in str(model_id) for model_id in model_ids)
        assert model_labels == [
            "Granite 4.0 Micro 3B (Recommended)",
            "Granite 3.3 2B (Lower memory)",
        ]
        assert dialog.model_section_label.buddy() is dialog.local_model_combo
        assert dialog.local_model_combo.accessibleName() == "Assistant model"

    def test_retired_phi_config_shows_migration_notice_without_mutating_config(
        self,
        qtbot,
    ):
        legacy_model = "microsoft/Phi-4-mini-instruct"
        config = LLMConfig(model_name=legacy_model, device="cpu")
        created = _settings(qtbot, config)

        assert config.model_name == legacy_model
        assert created.local_model_combo.currentData() == (
            "ibm-granite/granite-4.0-micro"
        )
        assert created.model_migration_label.isHidden() is False
        assert "no longer available" in created.model_migration_label.text()
        assert "not changed" in created.model_migration_label.text()

    def test_supported_lower_memory_selection_is_preserved_in_settings(self, qtbot):
        lower_memory = "ibm-granite/granite-3.3-2b-instruct"
        config = LLMConfig(model_name=lower_memory, device="cpu")
        created = _settings(qtbot, config)

        assert config.model_name == lower_memory
        assert created.local_model_combo.currentData() == lower_memory
        assert created.model_migration_label.isHidden() is True

    def test_no_remote_runtime_widgets_are_exposed(self, dialog):
        assert not hasattr(dialog, "api_key_input")
        assert not hasattr(dialog, "test_conn_btn")
        assert not hasattr(dialog, "gemini_group")
        assert not hasattr(dialog, "gemini_model_combo")

    def test_local_only_runtime_uses_a_dynamic_primary_action(self, dialog):
        assert not hasattr(dialog, "local_enable_chk")
        assert dialog.btn_activate.text() == "Save Changes"
        assert not any(
            button.text() == "Activate" for button in dialog.findChildren(QPushButton)
        )

    def test_presents_response_presets_without_hiding_exact_controls(self, dialog):
        assert dialog.response_style_control.selected_key() == "balanced"
        assert dialog.response_length_control.selected_key() == "standard"
        assert dialog.advanced_content.isHidden()

        dialog.response_style_control.set_selected("precise", emit=True)
        dialog.response_length_control.set_selected("detailed", emit=True)

        assert dialog.temperature_spin.value() == pytest.approx(0.2)
        assert dialog.top_p_spin.value() == pytest.approx(0.8)
        assert dialog.max_tokens_spin.value() == 1024
        assert "Exploratory" not in {
            button.text()
            for button in dialog.response_style_control.findChildren(QPushButton)
        }

        dialog.advanced_toggle.setChecked(True)
        assert not dialog.advanced_content.isHidden()
        assert dialog.temperature_spin.isVisibleTo(dialog)
        assert dialog.top_p_spin.isVisibleTo(dialog)
        assert dialog.max_tokens_spin.isVisibleTo(dialog)

    def test_custom_exact_values_are_named_in_collapsed_preset_summary(
        self,
        dialog,
    ):
        dialog.temperature_spin.setValue(0.31)

        assert dialog.response_style_control.selected_key() is None
        assert dialog.advanced_toggle.text() == "Advanced · Custom"

    def test_settings_sections_and_footer_follow_product_hierarchy(self, dialog):
        assert dialog.heading_label.text() == "Assistant Settings"
        assert dialog.model_section_label.text() == "Model"
        assert dialog.response_style_label.text() == "Response style"
        assert dialog.response_length_label.text() == "Response length"
        assert dialog.btn_cancel.text() == "Cancel"
        assert dialog.advanced_toggle.text() == "Advanced"
        assert dialog.runtime_group_label.text() == "Runtime"
        assert dialog.exact_values_group_label.text() == "Exact response values"
        assert dialog.assistant_group_label.text() == "Assistant"
        assert dialog.assistant_state_label.text() == "Assistant is enabled"
        assert dialog.disable_assistant_btn.text() == "Disable"
        assert dialog.btn_activate.text() == "Save Changes"
        assert dialog.btn_cancel.icon().isNull()
        assert dialog.btn_activate.icon().isNull()

    def test_collapsed_settings_fit_all_primary_controls_before_scrolling(
        self,
        dialog,
        qtbot,
    ):
        dialog.show()
        qtbot.wait(20)

        body_viewport = dialog.settings_body_scroll.viewport()
        assert dialog.settings_body_scroll.verticalScrollBar().value() == 0
        assert body_viewport.rect().contains(
            dialog.advanced_toggle.mapTo(
                body_viewport,
                dialog.advanced_toggle.rect().center(),
            )
        )
        assert dialog.rect().contains(
            dialog.btn_activate.mapTo(dialog, dialog.btn_activate.rect().center())
        )
        assert dialog.rect().contains(
            dialog.btn_cancel.mapTo(dialog, dialog.btn_cancel.rect().center())
        )

    def test_dialog_supports_reasonable_resize_without_fixed_geometry(
        self,
        dialog,
        qtbot,
    ):
        dialog.show()
        qtbot.wait(0)
        minimum = dialog.minimumSize()

        dialog.resize(minimum.width() + 180, minimum.height() + 120)
        qtbot.wait(0)

        assert dialog.width() >= minimum.width() + 180
        assert dialog.height() >= minimum.height() + 120
        assert dialog.maximumWidth() > dialog.minimumWidth()
        assert dialog.maximumHeight() > dialog.minimumHeight()
        for widget in (
            dialog.local_status_label,
            dialog.local_runtime_label,
            dialog.local_resource_label,
            dialog.btn_activate,
            dialog.btn_cancel,
        ):
            assert dialog.rect().contains(widget.geometry().center())

    def test_long_install_progress_preserves_narrow_dialog_geometry(
        self,
        dialog,
        qtbot,
    ):
        dialog.show()
        dialog.resize(520, 560)
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            installed=False,
            runtime_ready=False,
            runtime_message="Local runtime unavailable. Model cache not found.",
        )

        dialog._start_download()
        dialog.on_download_progress(
            42,
            "Download allowed for ibm-granite/granite-3.3-2b-instruct: "
            "estimated 5.08 GB; projected cache 5.08 GB.",
        )
        qtbot.wait(20)

        assert dialog.width() == 520
        assert dialog.local_status_label.text() == "Downloading model files… about 42%"
        assert "ibm-granite" not in dialog.local_status_label.text()
        assert dialog.settings_body_scroll.horizontalScrollBar().maximum() == 0
        assert dialog.rect().contains(
            dialog.local_action_btn.mapTo(
                dialog,
                dialog.local_action_btn.rect().center(),
            )
        )

    def test_expanded_advanced_settings_keep_footer_on_constrained_screen(
        self,
        dialog,
        qtbot,
    ):
        dialog.show()
        dialog.advanced_toggle.setChecked(True)
        qtbot.wait(20)
        dialog.resize(520, 552)
        qtbot.wait(20)

        assert dialog.height() <= 552
        assert dialog.minimumSizeHint().height() <= 552
        assert dialog.btn_activate.isVisibleTo(dialog)
        assert dialog.btn_cancel.isVisibleTo(dialog)
        body_viewport = dialog.settings_body_scroll.viewport()
        dialog.settings_body_scroll.ensureWidgetVisible(dialog.max_tokens_spin)
        qtbot.wait(20)
        for field in (
            dialog.temperature_spin,
            dialog.top_p_spin,
            dialog.max_tokens_spin,
        ):
            assert field.isVisibleTo(dialog)
        assert body_viewport.rect().contains(
            dialog.max_tokens_spin.mapTo(
                body_viewport,
                dialog.max_tokens_spin.rect().center(),
            )
        )
        assert dialog.rect().contains(
            dialog.btn_activate.mapTo(dialog, dialog.btn_activate.rect().center())
        )
        assert dialog.rect().contains(
            dialog.btn_cancel.mapTo(dialog, dialog.btn_cancel.rect().center())
        )

    def test_collapsing_advanced_restores_primary_content_to_viewport(
        self,
        dialog,
        qtbot,
    ):
        dialog.show()
        dialog.resize(520, 552)
        dialog.advanced_toggle.setChecked(True)
        qtbot.wait(20)
        scrollbar = dialog.settings_body_scroll.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())
        assert scrollbar.value() > 0

        dialog.advanced_toggle.setChecked(False)
        qtbot.wait(20)

        assert scrollbar.value() == 0
        assert dialog.heading_label.isVisibleTo(dialog)

    def test_legacy_remote_config_loads_as_local_only(self, qtbot, config):
        config.inference_mode = "gemini"
        config.active_mode = "gemini"
        config.gemini_enabled = True

        dlg = _settings(qtbot, config)

        assert dlg.config.active_mode == "local"
        assert dlg.config.inference_mode == "local"


class TestLocalModelSection:
    def test_check_local_model_status_not_downloaded(self, dialog):
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            installed=False,
            runtime_ready=False,
            runtime_message="Local runtime unavailable. Model cache not found.",
        )

        assert dialog.local_status_label.text() == "Not installed"
        assert dialog.local_action_btn.text() == "Install Model"

    def test_check_local_model_status_downloaded(self, dialog):
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection()

        assert dialog.local_downloaded is True
        assert dialog.local_status_label.text() == "Ready"
        assert dialog.local_action_btn.text() == "Delete"
        assert dialog.local_action_btn.property("destructive") is True

    def test_status_runtime_and_cache_are_rendered_from_one_snapshot(self, dialog):
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            estimated_download_bytes=7_690_000_000,
            current_cache_bytes=3_250_000_000,
            projected_cache_bytes=10_940_000_000,
        )

        assert dialog.local_status_label.text() == "Ready"
        assert dialog.local_runtime_label.text() == "Environment check: Ready"
        assert "3.25 GB" in dialog.local_resource_label.text()
        assert "[+]" not in dialog.local_status_label.text()

    def test_status_summary_never_exposes_the_local_cache_path(self, dialog):
        sensitive_cache = dialog.config.cache_dir
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            installed=False,
            runtime_ready=False,
            runtime_message="Local runtime unavailable. Model cache not found.",
            current_cache_bytes=3_000_000_000,
            projected_cache_bytes=10_000_000_000,
        )

        visible = " ".join(
            (
                dialog.local_status_label.text(),
                dialog.local_runtime_label.text(),
                dialog.local_resource_label.text(),
            )
        )
        assert sensitive_cache not in visible

    def test_settings_omit_unbound_last_start_failure(self, qtbot, dialog):
        lifecycle = dialog.download_lifecycle
        qtbot.waitUntil(lambda: len(lifecycle.inspection_requests) == 1, timeout=1000)
        lifecycle.complete_inspection()

        assert dialog.local_runtime_label.text() == "Environment check: Ready"
        assert not hasattr(dialog, "last_runtime_attempt_label")

    def test_runtime_details_are_available_only_in_advanced_settings(
        self,
        dialog,
        qtbot,
    ):
        dialog.show()
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            installed=False,
            runtime_ready=False,
            runtime_message="Local runtime unavailable. Model cache not found.",
        )

        assert not dialog.local_runtime_label.isVisibleTo(dialog)
        assert not dialog.check_runtime_btn.isVisibleTo(dialog)

        dialog.advanced_toggle.setChecked(True)
        qtbot.wait(20)

        assert dialog.local_runtime_label.isVisibleTo(dialog)
        assert dialog.check_runtime_btn.isVisibleTo(dialog)

    def test_start_download(self, dialog):
        dialog.is_downloading = False
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            installed=False,
            runtime_ready=False,
            runtime_message="Local runtime unavailable. Model cache not found.",
            preflight_ok=True,
            preflight_message="Download allowed",
        )

        dialog._start_download()

        assert dialog.is_downloading is True
        assert "cancel" in dialog.local_action_btn.text().lower()
        assert not dialog.download_progress.isHidden()
        assert dialog.download_progress.minimum() == 0
        assert dialog.download_progress.maximum() == 0

        dialog.on_download_progress(
            42,
            "Downloaded 2.13 GB of about 5.08 GB.",
        )

        assert dialog.download_progress.maximum() == 100
        assert dialog.download_progress.value() == 42
        assert (
            dialog.local_status_label.text() == "Downloaded 2.13 GB of about 5.08 GB."
        )
        assert dialog.model_status_dot.property("statusTone") == "neutral"

        dialog.on_download_progress(99, "Downloading model files...")

        assert dialog.download_progress.minimum() == 0
        assert dialog.download_progress.maximum() == 0
        assert dialog.local_status_label.text() == "Finalizing and verifying model…"

    def test_start_failure_is_not_misreported_as_an_active_download(self, dialog):
        dialog.is_downloading = False
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            installed=False,
            runtime_ready=False,
            runtime_message="Local runtime unavailable. Model cache not found.",
        )
        with patch.object(
            dialog.download_lifecycle,
            "start_download",
            return_value=False,
        ):
            dialog.download_lifecycle.idle = True
            dialog._start_download()

        assert dialog.is_downloading is False
        assert dialog.local_status_label.text() == "Install could not start"
        assert "another" not in dialog.local_status_label.text().lower()

    def test_start_download_blocks_failed_preflight(self, dialog):
        dialog.is_downloading = False
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            installed=False,
            runtime_ready=False,
            runtime_message="Local runtime unavailable. Model cache not found.",
            preflight_ok=False,
            preflight_message="cache too large",
            current_cache_bytes=15_000_000_000,
            estimated_download_bytes=8_000_000_000,
            available_disk_bytes=100_000_000_000,
            projected_cache_bytes=23_000_000_000,
            cleanup_candidates=("/models/blocked",),
        )
        with patch(
            "XBrainLab.ui.dialogs.model_settings_dialog.show_alert"
        ) as mock_warning:
            dialog._start_download()

        assert dialog.is_downloading is False
        mock_warning.assert_called_once()
        rendered = str(mock_warning.call_args.kwargs["message"])
        assert "/models" not in rendered
        assert "/models/blocked" not in rendered

    @pytest.mark.parametrize(
        "sensitive",
        (
            "/home/alice/.cache/huggingface/private-model",
            r"C:\Users\alice\.cache\huggingface\private-model",
            r"\\server\private\model-cache",
            "PermissionError: token=hf_super_secret",
        ),
    )
    def test_download_failure_dialog_never_exposes_diagnostics(
        self,
        dialog,
        download_target,
        sensitive,
    ):
        outcome = ModelDownloadOutcome(
            target=download_target,
            status=ModelDownloadStatus.FAILED,
            message=sensitive,
        )

        with patch("XBrainLab.ui.dialogs.model_settings_dialog.show_alert") as critical:
            dialog.on_download_failed(outcome)

        rendered = str(critical.call_args.kwargs["message"])
        assert sensitive not in rendered
        assert "Check the application log" in rendered

    def test_download_timeout_explains_retry_without_exposing_diagnostics(
        self,
        dialog,
        download_target,
    ):
        outcome = ModelDownloadOutcome(
            target=download_target,
            status=ModelDownloadStatus.FAILED,
            message=MODEL_DOWNLOAD_TIMEOUT_PUBLIC_MESSAGE,
            failure_code=ModelDownloadFailureCode.TIMEOUT,
            diagnostic_message="/private/cache token=hf_super_secret deadline exceeded",
        )

        with patch("XBrainLab.ui.dialogs.model_settings_dialog.show_alert") as critical:
            dialog.on_download_failed(outcome)

        rendered = str(critical.call_args.kwargs["message"])
        assert MODEL_DOWNLOAD_TIMEOUT_PUBLIC_MESSAGE in rendered
        assert "/private/cache" not in rendered
        assert "hf_super_secret" not in rendered
        assert dialog.local_status_label.text() == "Install timed out"
        assert dialog.local_action_btn.text() == "Retry"

    @pytest.mark.parametrize(
        "sensitive",
        (
            "/home/alice/.cache/huggingface/private-model",
            r"C:\Users\alice\.cache\huggingface\private-model",
            r"\\server\private\model-cache",
            "RuntimeError: token=hf_super_secret",
        ),
    )
    def test_cache_cleanup_dialog_uses_public_message_only(
        self,
        dialog,
        download_target,
        sensitive,
    ):
        result = ModelCacheCleanupResult(
            request=ModelCacheCleanupRequest(
                target=download_target,
                reason=ModelCacheCleanupReason.USER_DELETE,
            ),
            errors=(sensitive,),
        )

        with patch("XBrainLab.ui.dialogs.model_settings_dialog.show_alert") as warning:
            dialog.on_cache_cleanup_finished(result)

        rendered = str(warning.call_args.kwargs["message"])
        assert sensitive not in rendered
        assert result.public_message in rendered

    def test_successful_cache_cleanup_is_inline_and_first_install_click_works(
        self,
        dialog,
        download_target,
    ):
        result = ModelCacheCleanupResult(
            request=ModelCacheCleanupRequest(
                target=download_target,
                reason=ModelCacheCleanupReason.USER_DELETE,
            ),
        )
        dialog.download_lifecycle.idle = True

        with patch(
            "XBrainLab.ui.dialogs.model_settings_dialog.show_alert"
        ) as information:
            dialog.on_cache_cleanup_finished(result)

        information.assert_not_called()
        dialog.download_lifecycle.complete_inspection(
            installed=False,
            runtime_ready=False,
            runtime_message="Local runtime unavailable. Model cache not found.",
        )
        assert dialog.local_status_label.text() == "Not installed"
        assert dialog.local_action_btn.text() == "Install Model"
        assert dialog.local_action_btn.isEnabled()

        dialog.local_action_btn.click()

        assert dialog.download_lifecycle.start_requests == [
            (download_target.repo_id, download_target.cache_dir)
        ]

    def test_on_download_finished(self, dialog, download_target):
        dialog.is_downloading = True
        outcome = ModelDownloadOutcome(
            target=download_target,
            status=ModelDownloadStatus.SUCCEEDED,
            message="/path/to/model",
            model_path="/path/to/model",
        )
        with patch("XBrainLab.ui.dialogs.model_settings_dialog.show_alert"):
            dialog.on_download_finished(outcome)

        assert dialog.is_downloading is False

    def test_cancel_outcome_uses_original_target_with_exact_model_choice(
        self,
        dialog,
    ):
        original_repo = dialog.local_model_combo.itemData(0)
        target = ModelDownloadTarget.create(original_repo, dialog.config.cache_dir)
        outcome = ModelDownloadOutcome(
            target=target,
            status=ModelDownloadStatus.CANCELLED,
            message="Cancelled by user",
        )
        dialog.is_downloading = True
        dialog.download_lifecycle.idle = True

        dialog.on_download_failed(outcome)

        assert outcome.target.repo_id == original_repo
        assert dialog.local_model_combo.currentData() == original_repo
        assert dialog.is_downloading is False
        assert not hasattr(dialog, "_cleanup_partial_files")

    def test_delete_model_aborts_when_agent_manager_blocks(self, qtbot, config):
        dialog, _, _ = _runtime_dialog(qtbot, config, _ready_snapshot(config))
        dialog.local_downloaded = True
        with (
            patch("XBrainLab.ui.dialogs.model_settings_dialog.show_alert") as warning,
            patch(
                "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation"
            ) as confirm,
            patch("shutil.rmtree") as mock_rmtree,
        ):
            dialog._delete_model()

        assert warning.call_args.kwargs["title"] == "Assistant Model In Use"
        confirm.assert_not_called()
        mock_rmtree.assert_not_called()
        assert dialog.download_lifecycle.removal_requests == []
        assert not dialog.is_downloading

    def test_destructive_confirmations_use_shared_danger_and_cancel_hierarchy(
        self,
        qtbot,
    ):
        from XBrainLab.ui.components.modal_presentation import (
            AlertSeverity,
            ModalAlertDialog,
        )

        delete_box = ModalAlertDialog(
            severity=AlertSeverity.WARNING,
            title="Delete Model",
            message="Delete the selected model?",
            confirm_text="Delete Model",
            destructive=True,
        )
        disable_box = ModalAlertDialog(
            severity=AlertSeverity.WARNING,
            title="Disable Assistant",
            message="Disable Assistant?",
            confirm_text="Disable Assistant",
            destructive=True,
        )

        for box, expected_text in (
            (delete_box, "Delete Model"),
            (disable_box, "Disable Assistant"),
        ):
            qtbot.addWidget(box)
            confirm_button = box.confirm_button
            cancel_button = box.cancel_button
            assert confirm_button is not None
            assert cancel_button is not None
            assert confirm_button.text() == expected_text
            assert confirm_button.objectName() == "ModalDestructiveConfirmButton"
            assert cancel_button.objectName() == "AssistantSecondaryButton"
            assert box.objectName() == "XBrainLabModalAlert"
            assert cancel_button.isDefault()

    def test_runtime_loading_disables_delete_until_loading_finishes(
        self,
        qtbot,
        config,
    ):
        created, lifecycle, runtime = _runtime_dialog(
            qtbot, config, _loading_snapshot(config)
        )
        created.check_local_model_status()
        lifecycle.complete_inspection()

        assert created.local_action_btn.text() == "Loading…"
        assert not created.local_action_btn.isEnabled()

        runtime.publish(_ready_snapshot(config))

        assert created.local_action_btn.text() == "Delete"
        assert created.local_action_btn.isEnabled()

    def test_active_runtime_warning_is_owned_by_settings_dialog(
        self,
        qtbot,
        config,
    ):
        created, lifecycle, _runtime = _runtime_dialog(
            qtbot,
            config,
            _ready_snapshot(config),
        )
        created.local_downloaded = True

        with patch("XBrainLab.ui.dialogs.model_settings_dialog.show_alert") as warning:
            created._delete_model()

        warning.assert_called_once()
        assert warning.call_args.kwargs["title"] == "Assistant Model In Use"
        assert "using this model" in warning.call_args.kwargs["message"]
        assert lifecycle.removal_requests == []

    def test_delete_rechecks_runtime_after_user_confirmation(self, qtbot, config):
        dialog, _, runtime = _runtime_dialog(
            qtbot,
            config,
            AssistantRuntimeSnapshot(
                phase=AssistantRuntimePhase.IDLE, initialized=False
            ),
        )
        dialog.local_downloaded = True

        def confirm_while_starting(*args, **kwargs):
            runtime.publish(_loading_snapshot(config))
            runtime.publish(_ready_snapshot(config))
            return True

        with (
            patch(
                "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation",
                side_effect=confirm_while_starting,
            ),
            patch("XBrainLab.ui.dialogs.model_settings_dialog.show_alert") as warning,
        ):
            dialog._delete_model()

        assert dialog.agent_manager.deletion_checks == 2
        assert warning.call_args_list[-1].args[0] is dialog
        assert dialog.download_lifecycle.removal_requests == []

    def test_delete_model_delegates_recursive_cleanup_to_app_lifecycle(
        self,
        dialog,
    ):
        repo_id = dialog.local_model_combo.currentData()
        dialog.local_downloaded = True
        with (
            patch(
                "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation",
                return_value=True,
            ),
            patch("shutil.rmtree") as mock_rmtree,
        ):
            dialog._delete_model()

        assert dialog.download_lifecycle.removal_requests == [
            (
                repo_id,
                dialog.config.cache_dir,
                ModelCacheCleanupReason.USER_DELETE,
            )
        ]
        assert dialog.is_downloading is True
        mock_rmtree.assert_not_called()

    def test_disable_action_is_kept_inside_advanced_settings(self, dialog, qtbot):
        dialog.show()
        qtbot.wait(0)
        assert not dialog.disable_assistant_btn.isVisibleTo(dialog)

        dialog.advanced_toggle.setChecked(True)
        qtbot.wait(0)

        assert dialog.disable_assistant_btn.isVisibleTo(dialog)


def _assert_failed_save_stays_open(dialog):
    accepted = QSignalSpy(dialog.accepted)
    previous = vars(dialog.config).copy()
    dialog.show()
    with patch.object(LLMConfig, "save_to_file", return_value=False) as save:
        dialog.on_activate_clicked()

    save.assert_called_once_with()
    assert vars(dialog.config) == previous
    assert len(accepted) == 0
    assert dialog.isVisible()
    assert dialog.save_error_label.isVisible()
    assert "could not be saved" in dialog.save_error_label.text().lower()


class TestActivateAndSave:
    @pytest.mark.parametrize("enabled", [False, True])
    @pytest.mark.parametrize("ready", [False, True])
    def test_save_and_enable_wait_for_runtime(self, dialog, enabled, ready):
        dialog.config.local_model_enabled = enabled
        dialog.check_local_model_status()
        assert dialog.btn_activate.text() == (
            "Save Changes" if enabled else "Enable Assistant"
        )
        assert not dialog.btn_activate.isEnabled()
        dialog.download_lifecycle.complete_inspection(runtime_ready=ready)
        assert dialog.btn_activate.isEnabled() == ready

    def test_model_status_shows_cpu_fallback(self, dialog):
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            installed=True,
            runtime_ready=True,
            runtime_message=(
                "Local runtime ready. GPU execution is unavailable in this "
                "environment, so startup will fall back to CPU and disable "
                "4-bit loading."
            ),
        )

        assert "fall back to CPU" in dialog.local_runtime_label.text()

    def test_on_activate_clicked(self, dialog, tmp_path, monkeypatch):
        target = tmp_path / "assistant-settings.json"
        monkeypatch.setattr(
            LLMConfig, "_default_settings_path", staticmethod(lambda: str(target))
        )
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection()
        dialog.temperature_spin.setValue(0.4)
        dialog.on_activate_clicked()

        persisted = LLMConfig.load_from_file(str(target))
        assert persisted is not None
        assert persisted.model_name == dialog.config.model_name
        assert persisted.temperature == dialog.config.temperature == 0.4
        assert persisted.local_runtime_notice_acknowledged
        assert persisted.local_model_enabled
        assert not hasattr(dialog.config, "gemini_enabled")

    def test_disable_confirmation_waits_for_runtime_terminal(self, dialog, config):
        manager = dialog.agent_manager
        manager.result = RuntimeCommandAdmissionResult(
            command_name="deactivate",
            status=RuntimeCommandAdmissionStatus.ACCEPTED,
        )
        with patch(
            "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation",
            return_value=True,
        ):
            dialog.on_disable_assistant_clicked()

        assert manager.deactivation_configs == [config]
        assert config.local_model_enabled is True
        assert dialog.assistant_state_label.text() == "Assistant is enabled"
        assert dialog.disable_assistant_btn.text() == "Disabling…"
        assert not dialog.disable_assistant_btn.isEnabled()

        config.local_model_enabled = False
        manager.assistant_deactivation_finished.emit(True, "Assistant disabled.")

        assert dialog.btn_activate.text() == "Enable Assistant"
        assert dialog.assistant_state_label.text() == "Assistant is disabled"
        assert dialog.disable_assistant_btn.text() == "Disable"
        assert not dialog.disable_assistant_btn.isEnabled()

    def test_disable_busy_requires_stop_without_mutating_config(self, dialog, config):
        dialog.agent_manager.result = RuntimeCommandAdmissionResult(
            command_name="deactivate",
            status=RuntimeCommandAdmissionStatus.BUSY,
            message="Press Stop before disabling Assistant.",
        )
        with (
            patch(
                "XBrainLab.ui.dialogs.model_settings_dialog.ask_confirmation",
                return_value=True,
            ),
            patch(
                "XBrainLab.ui.dialogs.model_settings_dialog.show_alert"
            ) as information,
        ):
            dialog.on_disable_assistant_clicked()

        assert config.local_model_enabled is True
        assert dialog.assistant_state_label.text() == "Assistant is enabled"
        assert dialog.disable_assistant_btn.text() == "Disable"
        information.assert_called_once()
        assert "Stop" in str(information.call_args.kwargs["message"])

    def test_save_failure_stays_open_and_shows_actionable_inline_error(self, dialog):
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection()
        _assert_failed_save_stays_open(dialog)
        assert "writable" in dialog.save_error_label.text().lower()

    def test_first_run_save_failure_uses_same_non_accepting_error_boundary(
        self,
        qtbot,
    ):
        lifecycle = _FakeDownloadLifecycle()
        first_run_config = LLMConfig(device="cpu", local_model_enabled=False)
        created = _settings(qtbot, lifecycle=lifecycle)
        qtbot.waitUntil(lambda: len(lifecycle.inspection_requests) == 1, timeout=1000)
        lifecycle.complete_inspection(
            resolved_config=first_run_config,
        )
        _assert_failed_save_stays_open(created)
        assert created.config is first_run_config

    def test_on_activate_clicked_blocks_local_runtime_gap(self, dialog):
        previous = vars(dialog.config).copy()
        dialog.show()
        dialog.check_local_model_status()
        dialog.download_lifecycle.complete_inspection(
            installed=True,
            runtime_ready=False,
            runtime_message="Missing accelerate",
        )
        with (
            patch.object(LLMConfig, "save_to_file") as mock_save,
            patch(
                "XBrainLab.ui.dialogs.model_settings_dialog.show_alert"
            ) as mock_critical,
        ):
            dialog.on_activate_clicked()

        mock_critical.assert_called_once()
        assert mock_critical.call_args.kwargs["title"] == "Local Runtime Unavailable"
        assert mock_critical.call_args.kwargs["message"] == "Missing accelerate"
        mock_save.assert_not_called()
        assert vars(dialog.config) == previous
        assert dialog.isVisible()


class TestRejectAndClose:
    @pytest.mark.parametrize("finish", ["accept", "reject", "close"])
    def test_closing_disconnects_and_cancels_once(self, dialog, finish):
        dialog.show()
        dialog.is_downloading = active = finish != "accept"
        dialog.local_status_label.setText("Before close")
        if finish == "close":
            assert dialog.close()
        else:
            getattr(dialog, finish)()
        dialog.download_lifecycle.progress.emit(10, "Hidden callback")
        assert dialog.download_lifecycle.cancel_requests == int(active)
        assert dialog.is_downloading == active
        assert dialog.local_status_label.text() == "Before close"

    def test_reopen_waits_for_disable_before_reading_settings(self, qtbot, config):
        runtime = _FakeRuntimeLifecycle(_ready_snapshot(config))
        runtime.state = AssistantRuntimeLifecycleState.DEACTIVATING
        manager = _manager("deactivate", runtime)
        created = _settings(qtbot, manager=manager)
        created.check_local_model_status()
        assert not created.download_lifecycle.inspection_requests
        assert not created.disable_assistant_btn.isEnabled()
        runtime.state = AssistantRuntimeLifecycleState.OPEN
        manager.assistant_deactivation_finished.emit(True, "Disabled")
        config.local_model_enabled = False
        created.download_lifecycle.complete_inspection(resolved_config=config)
        assert created.btn_activate.text() == "Enable Assistant"
        assert not created.disable_assistant_btn.isEnabled()

    def test_reject_detaches_runtime_snapshot_observer(self, qtbot, config):
        created, lifecycle, runtime = _runtime_dialog(
            qtbot,
            config,
            _ready_snapshot(config),
        )
        created.check_local_model_status()
        lifecycle.complete_inspection()
        assert created.local_action_btn.text() == "Delete"

        created.reject()
        runtime.publish(_loading_snapshot(config))

        assert created.local_action_btn.text() == "Delete"
        assert not runtime.receivers(runtime.runtime_snapshot_changed)

    def test_get_result(self, dialog):
        cfg = dialog.get_result()
        assert cfg is dialog.config
