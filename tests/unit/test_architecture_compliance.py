from pathlib import Path

import pytest

from tests.architecture_compliance import _check_file, check_architecture


@pytest.mark.parametrize(
    ("file", "source", "reason"),
    [
        ("backend/dataset/new.py", "from ... import llm as model", "headless code"),
        ("ui/main_window.py", "getattr(worker, 'engine', None)", "Assistant runtime"),
        (
            "ui/main_window.py",
            "getattr(controller, '_rag_lifecycle', None)",
            "Assistant runtime",
        ),
        ("backend/new.py", "import_module('XBrainLab.ui.dialogs')", "headless code"),
        ("backend/new.py", "from unittest import mock", "test code"),
        (
            "backend/study.py",
            "from .application import get_application_service",
            "lifecycle owner",
        ),
        (
            "ui/panels/new.py",
            "from XBrainLab.backend.application import get_application_service as svc",
            "injected application port",
        ),
        (
            "llm/tools/new.py",
            "from ...backend.application import get_application_service",
            "injected application port",
        ),
        (
            "llm/agent/new.py",
            "from ...backend import application\nsvc = application.get_application_service(study)",
            "injected application port",
        ),
        (
            "llm/agent/new.py",
            "svc = getattr(study, '_application_service')",
            "service cache",
        ),
        ("session.py", "ApplicationService(study)", "shared service"),
        ("session.py", "from .ui.session_window import show_study", "headless code"),
        (
            "session.py",
            "class Session:\n    from PyQt6.QtCore import QObject",
            "headless code",
        ),
        ("ui/panels/new.py", "state = self.study.epoch_data", "access epoch_data"),
        ("session.py", "return_data = self._study.datasets", "access datasets"),
        (
            "llm/tools/new.py",
            'raw = getattr(study, "loaded_data_list")',
            "access loaded_data_list",
        ),
        ("ui/dialogs/new.py", 'setattr(self.study, "trainer", None)', "access trainer"),
        ("llm/tools/new.py", "labels = load_label_file(path)", "admitted reader"),
        (
            "ui/panels/new.py",
            "from ...backend.load_data import label_resource_reader as reader",
            "label materialization",
        ),
        ("ui/panels/new.py", "self.study.train()", "access train"),
        (
            "session.py",
            "self.study.set_loaded_data_list([])",
            "access set_loaded_data_list",
        ),
        ("llm/new.py", 'getattr(study, "stop_training")()', "access stop_training"),
        ("ui/panels/new.py", "data = reply.get('local_payload')", "detached data"),
        (
            "ui/panels/new.py",
            "record = result.get_eval_record()",
            "detached application query",
        ),
        (
            "ui/panels/visualization/new.py",
            "from XBrainLab.backend.training.record import EvalRecord",
            "detached application publications",
        ),
        (
            "ui/panels/new.py",
            "self.controller.set_training_option(option)",
            "application ports",
        ),
        (
            "ui/dialogs/dataset/labels.py",
            "values = Path(path).read_bytes()",
            "admitted backend reader",
        ),
        (
            "ui/panels/new.py",
            "self._service.execute(command)",
            "injected application port",
        ),
        ("ui/chat/new.py", "engine = self.worker.engine", "runtime snapshot"),
        (
            "backend/application/new.py",
            "controller = study.get_controller('dataset')",
            "application commands",
        ),
        (
            "ui/panels/new.py",
            "from ...backend.saliency import artifact_integrity",
            "artifact manifests",
        ),
        ("llm/core/new.py", "import openai as provider", "local model"),
        ("llm/core/new.py", "key = os.getenv('OPENAI_API_KEY')", "local-only runtime"),
        (
            "backend/utils/diagnostic_text.py",
            "pattern = '(?:HF_TOKEN|OPENAI_API_KEY)'\nkey = os.getenv('OPENAI_API_KEY')",
            "local-only runtime",
        ),
        (
            "backend/utils/public_diagnostics.py",
            "key = os.environ['OPENAI_API_KEY']",
            "local-only runtime",
        ),
        ("ui/panels/new.py", "def broken(:", "invalid syntax"),
    ],
)
def test_product_boundary_violation(tmp_path, file, source, reason):
    path = tmp_path / "XBrainLab" / file
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    assert any(reason in message for message in _check_file(tmp_path, path))


def test_missing_product_or_default_remote_sdk_fails_gate(tmp_path, capsys):
    assert check_architecture(tmp_path) == 1
    assert "Missing architecture gate input" in capsys.readouterr().out
    for relative in ("backend/study.py", "ui/main_window.py"):
        path = tmp_path / "XBrainLab" / relative
        path.parent.mkdir(parents=True)
        path.write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["Google_GenAI>=1"]\n', encoding="utf-8"
    )
    assert check_architecture(tmp_path) == 1
    assert "remote SDK Google_GenAI" in capsys.readouterr().out


def test_repository_architecture_compliance():
    assert check_architecture(Path(__file__).resolve().parents[2]) == 0
