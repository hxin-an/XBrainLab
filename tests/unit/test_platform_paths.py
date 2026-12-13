from __future__ import annotations

import pytest

from XBrainLab.platform_paths import UserPaths


@pytest.mark.parametrize(
    ("system", "config", "data", "cache", "logs"),
    [
        (
            "Windows",
            "AppData/Roaming/XBrainLab",
            "AppData/Local/XBrainLab",
            "AppData/Local/XBrainLab/cache",
            "AppData/Local/XBrainLab/logs",
        ),
        (
            "Darwin",
            "Library/Application Support/XBrainLab",
            "Library/Application Support/XBrainLab",
            "Library/Caches/XBrainLab",
            "Library/Logs/XBrainLab",
        ),
        (
            "Linux",
            ".config/xbrainlab",
            ".local/share/xbrainlab",
            ".cache/xbrainlab",
            ".local/state/xbrainlab/logs",
        ),
    ],
)
def test_os_defaults(tmp_path, system, config, data, cache, logs):
    paths = UserPaths(environ={}, system_name=system, home=tmp_path)
    assert paths.settings == tmp_path / config / "settings.json"
    assert paths.data == tmp_path / data
    assert paths.cache == tmp_path / cache
    assert paths.logs == tmp_path / logs
    assert paths.models == paths.data / "models"
    assert paths.rag == (paths.cache / "rag").resolve()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("system", "variable", "folder"),
    [("Windows", "APPDATA", "XBrainLab"), ("Linux", "XDG_CONFIG_HOME", "xbrainlab")],
)
def test_explicit_settings_take_priority_over_os_location(
    tmp_path, system, variable, folder
):
    env = {variable: str(tmp_path / "os")}
    paths = UserPaths(environ=env, system_name=system, home=tmp_path)
    assert paths.settings == tmp_path / "os" / folder / "settings.json"
    for value in (str(tmp_path / "override"), "override"):
        env["XBRAINLAB_CONFIG_DIR"] = value
        assert paths.settings == tmp_path / "override/settings.json"


@pytest.mark.parametrize(
    "env", [{"WSL_DISTRO_NAME": "Ubuntu"}, {"XDG_CONFIG_HOME": "relative"}]
)
def test_linux_config_fallback(tmp_path, env):
    paths = UserPaths(environ=env, system_name="Linux", home=tmp_path)
    assert paths.settings == tmp_path / ".config/xbrainlab/settings.json"


@pytest.mark.parametrize("system", ["Windows", "Linux", "Darwin"])
def test_data_override_preserves_dataset_and_rag_boundaries(tmp_path, system):
    env = {"XBRAINLAB_DATA_DIR": "data"}
    defaults = UserPaths(environ={}, system_name=system, home=tmp_path)
    paths = UserPaths(environ=env, system_name=system, home=tmp_path)
    assert paths.datasets == tmp_path / "data" / "datasets"
    assert paths.public_fixtures == paths.datasets / "public-fixtures"
    assert paths.models == tmp_path / "data" / "models"
    assert paths.rag == defaults.rag
    assert paths.cache == (
        paths.data / "cache" if system == "Windows" else defaults.cache
    )
    assert paths.logs == (paths.data / "logs" if system == "Windows" else defaults.logs)
