"""Import-boundary guards for the Application Service public package."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap


def _run_import_probe(code: str) -> str:
    env = {
        **os.environ,
        "MNE_DONTWRITE_HOME": "true",
        "QT_QPA_PLATFORM": "offscreen",
    }
    result = subprocess.run(  # noqa: S603 - subprocess isolates import side effects.
        [sys.executable, "-c", textwrap.dedent(code)],
        check=True,
        capture_output=True,
        env=env,
        text=True,
    )
    return result.stdout


def test_public_session_import_is_headless() -> None:
    _run_import_probe(
        """
        import sys
        from XBrainLab import Session

        desktop = {"PyQt6", "PySide6", "XBrainLab.ui", "XBrainLab.llm"}
        assert desktop.isdisjoint(sys.modules), desktop.intersection(sys.modules)
        """
    )


def test_application_package_root_is_contract_light() -> None:
    """Importing command contracts must not load runtime/training stacks."""
    output = _run_import_probe(
        """
        import sys

        bad_roots = (
            "torch",
            "sklearn",
            "mne",
            "matplotlib",
            "pyvista",
            "pyvistaqt",
            "XBrainLab.backend.application.service",
            "XBrainLab.backend.application.runtime",
            "XBrainLab.backend.application.training_service",
            "XBrainLab.backend.application.dataset_generation_service",
            "XBrainLab.backend.training",
            "XBrainLab.backend.model_base",
        )

        import XBrainLab.backend.application as application

        assert application.__all__ == sorted(set(application.__all__))
        assert "CommandName" in application.__all__
        assert "ApplicationService" in application.__all__
        assert "ApplicationService" not in vars(application)
        try:
            application.not_an_application_export
        except AttributeError:
            pass
        else:
            raise AssertionError("Unknown application exports must raise AttributeError")

        from XBrainLab.backend.application import CommandName, QueryStateCommand

        assert vars(application)["CommandName"] is CommandName

        assert CommandName.QUERY_STATE.value == "query_state"
        assert QueryStateCommand().name == CommandName.QUERY_STATE
        loaded = sorted(
            module
            for module in sys.modules
            if module not in {
                "XBrainLab.backend.training",
                "XBrainLab.backend.training.input_contract",
                "XBrainLab.backend.training.state",
            }
            and any(module == root or module.startswith(root + ".") for root in bad_roots)
        )
        assert not loaded, loaded
        print("PASS")
        """,
    )
    assert "PASS" in output


def test_state_and_capability_queries_do_not_load_training_stack() -> None:
    """Read-only ApplicationService paths must stay light for Dataset startup."""
    output = _run_import_probe(
        """
        import sys

        from XBrainLab.backend.application.commands import QueryStateCommand
        from XBrainLab.backend.application.runtime import get_application_service
        from XBrainLab.backend.study import Study

        bad_roots = (
            "torch",
            "sklearn",
            "matplotlib",
            "XBrainLab.backend.application.training_service",
            "XBrainLab.backend.application.analysis_service",
            "XBrainLab.backend.application.dataset_generation_service",
            "XBrainLab.backend.application.data_interpretation_service",
            "XBrainLab.backend.training",
            "XBrainLab.backend.model_base",
        )

        def bad_new_modules(baseline):
            return sorted(
                module
                for module in set(sys.modules) - baseline
                if any(
                    module == root or module.startswith(root + ".")
                    for root in bad_roots
                )
            )

        study = Study()
        baseline = set(sys.modules)
        service = get_application_service(study)
        service.get_state()
        service.get_capabilities()
        service.execute(QueryStateCommand(query="state"))
        loaded = bad_new_modules(baseline)
        assert not loaded, loaded
        print("PASS")
        """,
    )
    assert "PASS" in output


def test_session_reset_does_not_materialize_training_stack() -> None:
    """Lightweight lifecycle reset must not import torch or command training code."""
    output = _run_import_probe(
        """
        import sys

        from XBrainLab.backend.application.commands import ResetSessionCommand
        from XBrainLab.backend.application.runtime import get_application_service
        from XBrainLab.backend.study import Study

        bad_roots = (
            "torch",
            "sklearn",
            "matplotlib",
            "XBrainLab.backend.application.training_service",
            "XBrainLab.backend.training",
            "XBrainLab.backend.model_base",
        )

        study = Study()
        baseline = set(sys.modules)
        service = get_application_service(study)
        result = service.execute(ResetSessionCommand(confirmed=True))
        loaded = sorted(
            module
            for module in set(sys.modules) - baseline
            if any(
                module == root or module.startswith(root + ".")
                for root in bad_roots
            )
        )
        assert result.ok, result.message
        assert "training_commands" not in vars(service)
        assert not loaded, loaded
        print("PASS")
        """,
    )
    assert "PASS" in output


def test_dataset_state_import_does_not_load_io_or_preprocessor_stack() -> None:
    """The dataset owner defers EEG IO until import/preprocess actions."""
    output = _run_import_probe(
        """
        import sys

        bad_roots = (
            "mne",
            "numpy",
            "scipy",
            "XBrainLab.backend.load_data",
            "XBrainLab.backend.preprocessor",
        )

        import XBrainLab.backend.dataset.state

        loaded = sorted(
            module
            for module in sys.modules
            if any(module == root or module.startswith(root + ".") for root in bad_roots)
        )
        assert not loaded, loaded
        print("PASS")
        """,
    )
    assert "PASS" in output


def test_public_domain_packages_are_light_until_their_exports_are_requested() -> None:
    _run_import_probe(
        """
        import sys
        from XBrainLab.backend import dataset, load_data, preprocessor, training

        assert {"mne", "numpy", "torch"}.isdisjoint(sys.modules)
        from XBrainLab.backend.dataset import DatasetGenerator, Epochs
        from XBrainLab.backend.load_data import Raw
        from XBrainLab.backend.preprocessor import Filtering
        from XBrainLab.backend.training import Trainer
        from XBrainLab.backend.dataset.recording import Raw as Recording
        from XBrainLab.backend.splitting.allocation import DatasetGenerator as Generator

        assert Raw is Recording
        assert DatasetGenerator is Generator
        for package in (dataset, load_data, preprocessor, training):
            for name in package.__all__:
                assert getattr(package, name).__name__ == name
        """
    )
