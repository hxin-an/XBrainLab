"""Workstation settings and launch boundaries."""

import json
from dataclasses import replace
from secrets import token_hex

from tests.model_cache import isolated_settings_paths
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.runtime_selection import AssistantRuntimeLaunchResolver


def test_workstation_save_reload_and_return_to_local(tmp_path, monkeypatch):
    user, _ = isolated_settings_paths(tmp_path, monkeypatch)
    local = LLMConfig(model_name=LLMConfig.allowed_local_model_ids()[-1])
    token = token_hex(12)
    remote = local.for_workstation("http://localhost:8999/v1", "lab/example", token)
    assert remote.save_to_file()
    assert token not in user.read_text()
    assert token not in repr(remote)
    config = LLMConfig.load_from_file()
    assert config.inference_mode == config.active_mode == "workstation"
    assert config.workstation_api_key == token
    assert config.local_model_name == local.model_name
    assert config.model_name == "lab/example"
    restored = config.for_local_model(config.local_model_name)
    assert restored.inference_mode == "local"
    assert restored.model_name == local.model_name
    assert not restored.workstation_api_key
    assert restored.save_to_file()
    assert LLMConfig.load_from_file().workstation_model == "lab/example"


def test_workspace_credentials_never_follow_other_servers_or_legacy_files(
    tmp_path, monkeypatch
):
    user, legacy = isolated_settings_paths(tmp_path, monkeypatch)
    config = LLMConfig().for_workstation(
        "http://localhost:8000/v1", "sample", "session-only"
    )
    assert config.save_to_file()
    user.write_text(user.read_text().replace("localhost", "127.0.0.1"))
    assert not LLMConfig.load_from_file().workstation_api_key
    legacy.parent.mkdir(exist_ok=True)
    user.rename(legacy)
    assert LLMConfig.load_from_file().inference_mode == "local"


def test_workstation_no_local_model_or_fallback(tmp_path, monkeypatch):
    user, _ = isolated_settings_paths(tmp_path, monkeypatch)
    token = token_hex(12)
    remote = LLMConfig(cache_dir=str(tmp_path)).for_workstation(
        "http://localhost:8000/v1", "sample", token
    )
    resolver = AssistantRuntimeLaunchResolver()
    launch = resolver.resolve(remote).launch_spec
    assert launch.backend_mode == "workstation"
    assert launch.execution_device == "workstation"
    assert token not in repr(launch)
    assert launch.build_config().workstation_api_key == token
    assert launch.build_config().model_name == "sample"
    assert not resolver.resolve(replace(remote, local_model_enabled=False)).available
    assert remote.save_to_file()
    saved = json.loads(user.read_text())
    saved["workstation"]["url"] = "http://not-loopback.invalid/v1"
    user.write_text(json.dumps(saved))
    loaded = LLMConfig.load_from_file()
    assert loaded.inference_mode == "workstation"
    assert not resolver.resolve(loaded).available


def test_disabled_server_clears_session_secret(tmp_path, monkeypatch):
    isolated_settings_paths(tmp_path, monkeypatch)
    remote = LLMConfig().for_workstation(
        "http://localhost:8000/v1", "example", "volatile"
    )
    assert remote.save_to_file()
    assert replace(remote, local_model_enabled=False).save_to_file()
    assert not LLMConfig.load_from_file().workstation_api_key
