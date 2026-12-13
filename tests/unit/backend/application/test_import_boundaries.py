"""Import-boundary guards for the Application Service public package."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest


def _run_import_probe(code: str) -> None:
    env = {
        **os.environ,
        "MNE_DONTWRITE_HOME": "true",
        "QT_QPA_PLATFORM": "offscreen",
    }
    check = """
def assert_light(modules, roots):
    loaded = sorted(
        name for name in modules
        if any(name == root or name.startswith(root + ".") for root in roots)
    )
    assert not loaded, loaded
"""
    result = subprocess.run(  # noqa: S603 - subprocess isolates import side effects.
        [sys.executable, "-c", check + textwrap.dedent(code) + '\nprint("PASS")'],
        check=True,
        capture_output=True,
        env=env,
        text=True,
    )
    assert "PASS" in result.stdout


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
    _run_import_probe(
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
        assert_light(set(sys.modules) - {
            "XBrainLab.backend.training",
            "XBrainLab.backend.training.input_contract",
            "XBrainLab.backend.training.state",
        }, bad_roots)
        """
    )


@pytest.mark.parametrize("action", ["reset", "read"])
def test_application_service_stays_light_after_study_startup(action):
    command = "ResetSessionCommand" if action == "reset" else "QueryStateCommand"
    _run_import_probe(
        f"""
        import sys
        from XBrainLab.backend.application.commands import {command}
        from XBrainLab.backend.application.runtime import get_application_service
        from XBrainLab.backend.study import Study

        bad_roots = (
            "torch", "sklearn", "matplotlib",
            "XBrainLab.backend.application.training_service",
            "XBrainLab.backend.training", "XBrainLab.backend.model_base",
        )
        study = Study()
        baseline = set(sys.modules)
        service = get_application_service(study)
        if {action!r} == "reset":
            result = service.execute(ResetSessionCommand(confirmed=True))
            assert result.ok, result.message
            assert "training_commands" not in vars(service)
        else:
            bad_roots += (
                "XBrainLab.backend.application.analysis_service",
                "XBrainLab.backend.application.dataset_generation_service",
                "XBrainLab.backend.application.data_interpretation_service",
            )
            service.get_state()
            service.get_capabilities()
            service.execute(QueryStateCommand(query="state"))
        assert_light(set(sys.modules) - baseline, bad_roots)
        """
    )


def test_dataset_state_import_does_not_load_io_or_preprocessor_stack():
    _run_import_probe(
        """
        import sys
        import XBrainLab.backend.dataset.state

        assert_light(sys.modules, (
            "mne", "numpy", "scipy", "XBrainLab.backend.load_data",
            "XBrainLab.backend.preprocessor",
        ))
        """
    )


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
