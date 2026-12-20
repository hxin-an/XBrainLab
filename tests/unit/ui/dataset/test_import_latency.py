"""Import-boundary guards for the Dataset panel first-open path."""

from __future__ import annotations

import pytest

from tests.import_probe import run_import_probe


def test_dataset_panel_import_and_empty_creation_do_not_load_heavy_stacks() -> None:
    """The Dataset page shell must not import dialogs/training/data IO stacks."""
    run_import_probe(
        """
        from tests.import_probe import loaded_bad_modules

        import XBrainLab.ui.panels.dataset.panel
        assert not loaded_bad_modules(standalone_panel=True), ("after import", loaded_bad_modules(standalone_panel=True))

        from PyQt6.QtWidgets import QApplication
        from XBrainLab.ui.panels.dataset.panel import DatasetPanel

        app = QApplication.instance() or QApplication([])
        panel = DatasetPanel(parent=None)
        panel.show()
        app.processEvents()
        assert not loaded_bad_modules(standalone_panel=True), ("after creation", loaded_bad_modules(standalone_panel=True))
        """,
    )


@pytest.mark.parametrize(
    "module",
    [
        pytest.param("XBrainLab.ui.dialogs.dataset", id="dialog-package"),
        pytest.param("XBrainLab.ui.panels.dataset.actions", id="action-handlers"),
    ],
)
def test_dataset_import_defers_dialog_modules(module: str) -> None:
    """Neither entry point should import concrete dialogs before first use."""
    run_import_probe(
        f"""
        import sys
        import {module}

        loaded_dialogs = sorted(
            module
            for module in sys.modules
            if module.startswith("XBrainLab.ui.dialogs.dataset.")
        )
        assert not loaded_dialogs, loaded_dialogs
        """,
    )


def test_application_errors_import_does_not_load_label_data_stack() -> None:
    """Exception mapping must stay lightweight on Dataset first open."""
    run_import_probe(
        """
        import sys

        import XBrainLab.backend.application.errors

        forbidden_roots = (
            "numpy",
            "mne",
            "XBrainLab.backend.load_data",
            "XBrainLab.backend.load_data.label_import",
        )
        assert_light(sys.modules,forbidden_roots)
        """,
    )


@pytest.mark.parametrize(
    "automatic", [False, True], ids=["first-open", "default-startup"]
)
def test_dataset_startup_defers_training_and_dialog_imports(automatic):
    run_import_probe(
        f"""
        from PyQt6.QtWidgets import QApplication
        from tests.import_probe import loaded_bad_modules
        def check(stage):
            imported=loaded_bad_modules()
            assert not imported,(stage,imported)

        check("QApplication import")
        from XBrainLab.backend.study import Study
        check("Study import")

        from XBrainLab.ui.main_window import MainWindow
        check("MainWindow import")

        MainWindow._schedule_startup_prewarm = lambda self: None
        if not {automatic}:
            MainWindow._schedule_initial_panel_load = lambda self: None
        app = QApplication.instance() or QApplication([])
        check("QApplication creation")

        study = Study()
        check("Study construction")

        window = MainWindow(study)
        check("MainWindow construction")

        if {automatic}:
            assert window._loaded_panel_indices == {{0}}
        window.show()
        app.processEvents()
        if {automatic}:
            assert window._loaded_panel_indices == {{0}}
        check("MainWindow show")

        window.switch_page(0)
        app.processEvents()
        check("Dataset first open")
        window.close()
        app.processEvents()
        """,
    )
