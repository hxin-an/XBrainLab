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
        loaded = sorted(
            module
            for module in sys.modules
            if any(
                module == root or module.startswith(root + ".")
                for root in forbidden_roots
            )
        )
        assert not loaded, loaded
        """,
    )


def test_main_window_dataset_first_open_does_not_load_training_or_dialog_stack() -> (
    None
):
    """MainWindow construction and first Dataset open must stay lightweight."""
    run_import_probe(
        """
        import sys

        from PyQt6.QtWidgets import QApplication

        from tests.import_probe import loaded_bad_modules

        assert not loaded_bad_modules(), ("after QApplication import", loaded_bad_modules())

        from XBrainLab.backend.study import Study
        assert not loaded_bad_modules(), ("after Study import", loaded_bad_modules())

        from XBrainLab.ui.main_window import MainWindow
        assert not loaded_bad_modules(), ("after MainWindow import", loaded_bad_modules())

        MainWindow._schedule_startup_prewarm = lambda self: None
        MainWindow._schedule_initial_panel_load = lambda self: None
        app = QApplication.instance() or QApplication([])
        assert not loaded_bad_modules(), ("after QApplication creation", loaded_bad_modules())

        study = Study()
        assert not loaded_bad_modules(), ("after Study construction", loaded_bad_modules())

        window = MainWindow(study)
        assert not loaded_bad_modules(), ("after MainWindow construction", loaded_bad_modules())

        window.show()
        app.processEvents()
        assert not loaded_bad_modules(), ("after MainWindow show", loaded_bad_modules())

        window.switch_page(0)
        app.processEvents()
        assert not loaded_bad_modules(), ("after Dataset first open", loaded_bad_modules())
        window.close()
        app.processEvents()
        """,
    )


def test_main_window_default_startup_prepares_dataset_without_heavy_stacks() -> None:
    """Default startup should prepare Dataset before show without broad imports."""
    run_import_probe(
        """
        import sys

        from PyQt6.QtWidgets import QApplication

        from tests.import_probe import loaded_bad_modules

        from XBrainLab.backend.study import Study
        from XBrainLab.ui.main_window import MainWindow

        MainWindow._schedule_startup_prewarm = lambda self: None
        app = QApplication.instance() or QApplication([])
        window = MainWindow(Study())
        assert window._loaded_panel_indices == {0}
        assert not loaded_bad_modules(), ("after MainWindow construction", loaded_bad_modules())

        window.show()
        app.processEvents()
        assert window._loaded_panel_indices == {0}
        assert not loaded_bad_modules(), ("after MainWindow show", loaded_bad_modules())
        window.close()
        app.processEvents()
        """,
    )
