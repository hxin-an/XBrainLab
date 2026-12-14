from pathlib import Path
from unittest.mock import patch

from tests.model_cache import create_hf_cache
from XBrainLab.llm.agent.runtime_state import AssistantRuntimePhase
from XBrainLab.llm.core.config import LLMConfig


def test_reselecting_current_model_in_settings_is_idempotent(
    test_app, qtbot, tmp_path, monkeypatch
):
    """
    Verify that accepting the current model in Settings does not reload the runtime.

    Mocks the owned local process to avoid real model initialization.
    """
    primary_model = LLMConfig.default_local_model_id()
    monkeypatch.setenv("XBRAINLAB_CONFIG_DIR", str(tmp_path / "configuration"))
    monkeypatch.setenv("XBRAINLAB_MODEL_CACHE_DIR", str(tmp_path / "models"))
    config = LLMConfig(local_runtime_notice_acknowledged=True)
    create_hf_cache(Path(config.cache_dir), primary_model, monkeypatch)
    assert config.save_to_file()
    assert config.has_local_model_cache()
    with (
        patch("XBrainLab.llm.agent.worker.LocalRuntimeProcessOwner") as MockEngine,
        patch.object(LLMConfig, "missing_local_runtime_packages", return_value=[]),
    ):
        mock_engine_instance = MockEngine.return_value
        agent_mgr = None
        try:
            test_app.init_agent()
            agent_mgr = test_app.agent_manager
            agent_mgr.toggle()

            assert agent_mgr.agent_controller is not None
            qtbot.waitUntil(
                lambda: agent_mgr.assistant_runtime.current.phase
                is AssistantRuntimePhase.READY,
                timeout=2_000,
            )
            assert agent_mgr.assistant_runtime.current.model_id == primary_model

            with (
                qtbot.assertNotEmitted(agent_mgr.agent_controller.sig_reinit),
                patch(
                    "XBrainLab.ui.components.agent_manager.ModelSettingsDialog"
                ) as dialog,
            ):
                dialog.return_value.exec.return_value = True
                agent_mgr.open_settings_dialog()

            MockEngine.assert_called_once()
            mock_engine_instance.close.assert_not_called()
            assert (
                agent_mgr.assistant_runtime.current.phase is AssistantRuntimePhase.READY
            )
            assert agent_mgr.assistant_runtime.current.model_id == primary_model
        finally:
            if agent_mgr is not None:
                agent_mgr.close()
                qtbot.waitUntil(
                    lambda: agent_mgr.assistant_runtime.state.value == "closed",
                    timeout=5_000,
                )
                assert agent_mgr.close() is True
