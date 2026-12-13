"""Dedicated local-bootstrap validation for BUG-AGENT-001."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from PyQt6.QtTest import QSignalSpy

from tests.model_cache import create_hf_cache
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.runtime_selection import AssistantRuntimeLaunchResolver


def _write_settings(path: Path, repo_id: str) -> None:
    path.write_text(
        json.dumps(
            {
                "local": {"model_name": repo_id, "enabled": True},
                "gemini": {"model_name": "gemini-2.0-flash", "enabled": False},
                "active_mode": "local",
                "generation": {
                    "temperature": 0.7,
                    "top_p": 0.9,
                    "max_new_tokens": 512,
                },
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture
def cached_model(tmp_path, monkeypatch):
    cache_dir = tmp_path / "models"
    create_hf_cache(cache_dir, LLMConfig.default_local_model_id(), monkeypatch)
    monkeypatch.setattr(
        "XBrainLab.llm.core.config.user_model_cache_dir", lambda: cache_dir
    )
    return cache_dir


def _saved_config(tmp_path, repo_id):
    path = tmp_path / "settings.json"
    _write_settings(path, repo_id)
    config = LLMConfig.load_from_file(str(path))
    assert config is not None
    config.cache_dir = str(tmp_path / "models")
    config.load_in_4bit = False
    return config


def _inspect(qtbot, config=None):
    from XBrainLab.ui.dialogs.model_settings_dialog import ModelSettingsDialog

    dialog = ModelSettingsDialog(config=config)
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog.local_status_label.text() != "Checking...", timeout=3000
    )
    return dialog


class TestLocalBootstrapValidation:
    @pytest.fixture(autouse=True)
    def _installed_dependencies(self, monkeypatch):
        monkeypatch.setattr(
            LLMConfig, "missing_local_runtime_packages", lambda self: []
        )

    def test_first_settings_load_repairs_retired_legacy_model_without_stalling(
        self, qtbot, tmp_path, monkeypatch, cached_model
    ):
        retired_repo = "microsoft/Phi-4-mini-instruct"
        product_repo = LLMConfig.default_local_model_id()
        user_settings_path = tmp_path / "user" / "settings.json"
        legacy_settings_path = tmp_path / "repo" / "settings.json"
        legacy_settings_path.parent.mkdir()
        _write_settings(legacy_settings_path, retired_repo)
        original_legacy_settings = legacy_settings_path.read_bytes()
        monkeypatch.setattr(
            LLMConfig,
            "_default_settings_path",
            staticmethod(lambda: str(user_settings_path)),
        )
        monkeypatch.setattr(
            LLMConfig,
            "_legacy_settings_path",
            staticmethod(lambda: str(legacy_settings_path)),
        )
        dialog = _inspect(qtbot)
        persisted = json.loads(user_settings_path.read_text(encoding="utf-8"))
        assert persisted["local"]["model_name"] == product_repo
        assert legacy_settings_path.read_bytes() == original_legacy_settings
        assert dialog.config.model_name == product_repo
        assert dialog.local_model_combo.currentData() == product_repo
        assert dialog.local_status_label.text() == "Ready"
        assert dialog.local_action_btn.text() == "Delete"
        assert dialog.model_migration_label.isHidden() is True

    def test_saved_local_config_and_hf_cache_keep_ui_truth_consistent(
        self, qtbot, tmp_path, cached_model
    ):
        config = _saved_config(tmp_path, LLMConfig.default_local_model_id())
        config.device = "cpu"
        dialog = _inspect(qtbot, config)
        assert config.active_mode == "local"
        assert config.inference_mode == "local"
        status = config.inspect_local_backend()
        assert status.ready
        assert status.message == "Local runtime ready."
        assert dialog.local_downloaded is True
        assert dialog.local_status_label.text() == "Ready"
        assert dialog.local_runtime_label.text() == "Environment check: Ready"
        assert dialog.btn_activate.isEnabled() is True

    def test_saved_local_config_without_cache_fails_closed_before_engine_load(
        self, tmp_path
    ):
        config = _saved_config(tmp_path, LLMConfig.default_local_model_id())
        resolution = AssistantRuntimeLaunchResolver().resolve(config)
        assert not resolution.available
        assert resolution.launch_spec is None
        assert resolution.failure is not None
        assert "Model cache not found" in resolution.failure.message

    def test_dialog_uses_selected_model_for_local_runtime_truth(
        self, qtbot, tmp_path, cached_model
    ):
        saved_repo = "microsoft/Phi-4-mini-instruct"
        config = _saved_config(tmp_path, saved_repo)
        product_repo = LLMConfig.default_local_model_id()
        settings_path = tmp_path / "settings.json"
        original_settings = settings_path.read_bytes()
        dialog = _inspect(qtbot, config)
        assert config.model_name == saved_repo
        assert settings_path.read_bytes() == original_settings
        assert dialog.local_model_combo.currentData() == product_repo
        assert dialog.local_downloaded is True
        assert dialog.model_migration_label.isHidden() is False
        assert "no longer available" in dialog.model_migration_label.text()

    def test_cpu_fallback_note_stays_consistent_across_ui_and_worker(
        self, qtbot, tmp_path, cached_model, monkeypatch
    ):
        from XBrainLab.llm.agent.worker import AgentWorker

        config = _saved_config(tmp_path, LLMConfig.default_local_model_id())
        config.device = "cuda"
        config.load_in_4bit = True
        monkeypatch.setattr(
            LLMConfig,
            "local_backend_cpu_fallback_reason",
            lambda self: "no kernel image",
        )
        worker = AgentWorker()
        logged = QSignalSpy(worker.log)
        errors = QSignalSpy(worker.error)
        with patch("XBrainLab.llm.agent.worker.LocalRuntimeProcessOwner") as MockEngine:
            dialog = _inspect(qtbot, config)
            resolution = AssistantRuntimeLaunchResolver().resolve(config)
            assert resolution.launch_spec is not None
            try:
                worker.initialize_agent(resolution.launch_spec)
                qtbot.waitUntil(
                    lambda: worker.runtime_load_thread is None, timeout=3000
                )
                assert worker.engine is MockEngine.return_value
                assert worker.engine.active_backend is not None
            finally:
                if not worker.shutdown():
                    qtbot.waitUntil(
                        lambda: worker.runtime_load_thread is None, timeout=3000
                    )
                    assert worker.shutdown() is True

        engine_config = MockEngine.call_args.args[0]
        assert engine_config.model_name == config.model_name
        assert resolution.launch_spec is not None
        assert engine_config.device == resolution.launch_spec.execution_device == "cpu"
        assert engine_config.load_in_4bit is False
        assert config.device == "cuda"
        assert config.load_in_4bit is True
        assert "fall back to CPU" in dialog.local_runtime_label.text()
        assert not errors
        assert any("fall back to CPU" in entry[0] for entry in logged)
