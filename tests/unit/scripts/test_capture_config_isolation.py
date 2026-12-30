"""Capture entrypoints must not inherit writable host preferences."""

import importlib
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from PyQt6.QtCore import QByteArray, QSettings

from scripts.validation import capture_config
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.ui.qt_settings import application_settings


class _BeforeGui(RuntimeError):
    pass


@pytest.fixture
def capture_tmp(monkeypatch, tmp_path):
    created = []

    def owned_directory(**kwargs):
        directory = TemporaryDirectory(dir=tmp_path, **kwargs)
        created.append(Path(directory.name))
        return directory

    monkeypatch.setattr(capture_config, "TemporaryDirectory", owned_directory)
    return created


@pytest.mark.parametrize(
    "module_name",
    [
        "capture_ui_baseline",
        "capture_visualization_render_walkthrough",
        "capture_human_like_product_walkthrough",
        "capture_chatpanel_ui_ux_walkthrough",
        "capture_ui_reviewer_fixes",
        "capture_ui_polish_surfaces",
        "moabb_ui_evidence.cli",
    ],
)
@pytest.mark.usefixtures("moabb_disk")
def test_main_isolates_preferences_before_gui_and_restores_host_on_failure(
    monkeypatch, tmp_path, capture_tmp, module_name
):
    module = importlib.import_module(f"scripts.validation.{module_name}")
    host = tmp_path / "host config"
    monkeypatch.setenv("XBRAINLAB_CONFIG_DIR", str(host))
    monkeypatch.setenv(
        "XBRAINLAB_MODEL_CACHE_DIR", str(tmp_path / "existing model cache")
    )
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    config = LLMConfig(
        model_name="ibm-granite/granite-3.3-2b-instruct",
        device="cpu",
        cache_dir=str(tmp_path / "existing model cache"),
    )
    assert config.save_to_file(str(host / "settings.json"))
    host_bytes = (host / "settings.json").read_bytes()
    roots = []
    cache_checked = []

    if module_name == "moabb_ui_evidence.cli":
        from scripts.validation.moabb_user_journeys.storage import build_plan

        plan = build_plan(module.load_registry(module.DEFAULT_REGISTRY_PATH))
        (tmp_path / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

        def validate_cache(_plan):
            assert _plan["files"] == plan["files"]
            assert os.environ["XBRAINLAB_CONFIG_DIR"] == str(host)
            cache_checked.append(True)
            return {}

        monkeypatch.setattr(module, "validate_plan_cache", validate_cache)
        require_output = module.require_build_output_path
        monkeypatch.setattr(
            module,
            "require_build_output_path",
            lambda path: require_output(path, repo_root=tmp_path),
        )

    def before_gui(_argv):
        if module_name == "moabb_ui_evidence.cli":
            assert cache_checked == [True]
        isolated = Path(os.environ["XBRAINLAB_CONFIG_DIR"])
        assert isolated != host
        assert isolated.is_dir()
        roots.append(isolated)
        settings = application_settings()
        assert settings.format() == QSettings.Format.IniFormat
        assert Path(settings.fileName()).is_relative_to(isolated)
        settings.setValue("capture-probe", QByteArray(b"isolated"))
        settings.sync()
        assert application_settings().value("capture-probe") == QByteArray(b"isolated")
        assert not (isolated / "settings.json").exists()
        raise _BeforeGui

    class BeforeGuiApplication:
        @staticmethod
        def instance():
            return None

        def __init__(self, argv):
            before_gui(argv)

    argv = ["--output-dir", str(tmp_path / "outputs")]
    if module_name == "capture_ui_reviewer_fixes":
        fixture = tmp_path / "selected.gdf"
        fixture.write_bytes(b"pre-GUI identity probe")
        argv.extend(["--fixture", str(fixture)])
    if module_name == "moabb_ui_evidence.cli":
        argv = [
            "--output-dir",
            str(tmp_path / "build" / "outputs"),
            "--run-id",
            "config-isolation",
            "--plan",
            str(tmp_path / "plan.json"),
        ]
    from PyQt6 import QtWidgets

    # The visual baseline owns a standalone process with a dedicated style probe.
    gui_owner = module if module_name == "capture_ui_baseline" else QtWidgets
    monkeypatch.setattr(gui_owner, "QApplication", BeforeGuiApplication)
    if module_name == "capture_visualization_render_walkthrough":
        argv.extend(["--training-output-dir", str(tmp_path / "training")])
    with pytest.raises(_BeforeGui):
        module.main(argv)

    assert os.environ["XBRAINLAB_CONFIG_DIR"] == str(host)
    assert (host / "settings.json").read_bytes() == host_bytes
    assert not (host / "qt-settings").exists()
    assert roots and all(not root.exists() for root in roots)


@pytest.mark.parametrize("previous", [None, ""])
@pytest.mark.parametrize("fail", [False, True])
def test_capture_config_lifetime_restores_missing_or_empty_override(
    monkeypatch, capture_tmp, previous, fail
):
    if previous is None:
        monkeypatch.delenv("XBRAINLAB_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("XBRAINLAB_CONFIG_DIR", previous)
    expected = pytest.raises(_BeforeGui) if fail else nullcontext()

    with expected, capture_config.isolated_capture_config() as root:
        assert root.is_dir()
        assert os.environ["XBRAINLAB_CONFIG_DIR"] == str(root)
        settings = application_settings("SmartParser")
        assert Path(settings.fileName()).is_relative_to(root)
        settings.setValue("mode", 3)
        settings.sync()
        assert application_settings("SmartParser").value("mode", type=int) == 3
        if fail:
            raise _BeforeGui

    assert os.environ.get("XBRAINLAB_CONFIG_DIR") == previous
    assert capture_tmp and all(not path.exists() for path in capture_tmp)


@pytest.mark.parametrize("previous", [None, "", "custom"])
def test_offscreen_capture_uses_windows_fonts_without_leaking_overrides(
    monkeypatch, tmp_path, previous
):
    fonts = tmp_path / "Fonts"
    fonts.mkdir()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    if previous is None:
        monkeypatch.delenv("QT_QPA_FONTDIR", raising=False)
    else:
        monkeypatch.setenv("QT_QPA_FONTDIR", previous)
    with pytest.raises(_BeforeGui), capture_config.isolated_capture_config():
        assert os.environ.get("QT_QPA_FONTDIR") == (
            str(fonts) if previous is None else previous
        )
        raise _BeforeGui
    assert os.environ.get("QT_QPA_FONTDIR") == previous
