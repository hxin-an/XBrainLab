"""Fresh-interpreter checks without importing Qt, MNE or pytest in the child."""

import os
import subprocess
import sys
import textwrap

_BAD_DATASET_IMPORT_ROOTS = (
    "torch",
    "sklearn",
    "mne",
    "matplotlib",
    "numpy",
    "pandas",
    "pyvista",
    "pyvistaqt",
    "vtk",
    "scipy",
    "XBrainLab.backend.application.service",
    "XBrainLab.backend.application.runtime",
    "XBrainLab.backend.application.training_service",
    "XBrainLab.backend.application.analysis_service",
    "XBrainLab.backend.application.dataset_generation_service",
    "XBrainLab.backend.application.preprocess_service",
    "XBrainLab.backend.application.data_interpretation_service",
    "XBrainLab.backend.training",
    "XBrainLab.backend.model_base",
    "XBrainLab.backend.visualization",
    "XBrainLab.backend.controller",
    "XBrainLab.backend.load_data",
    "XBrainLab.backend.preprocessor",
    "XBrainLab.backend.dataset",
    "XBrainLab.ui.dialogs.dataset",
)


def run_import_probe(code: str) -> None:
    """Run one isolated startup check with a deadline and a completion marker."""
    check = """
def assert_light(modules, roots):
    loaded = sorted(
        name for name in modules
        if any(name == root or name.startswith(root + ".") for root in roots)
    )
    assert not loaded, loaded
"""
    env = {
        **os.environ,
        "MNE_DONTWRITE_HOME": "true",
        "QT_QPA_PLATFORM": "offscreen",
    }
    result = subprocess.run(  # noqa: S603 - subprocess isolates import side effects.
        [sys.executable, "-c", check + textwrap.dedent(code) + '\nprint("PASS")'],
        check=False,
        capture_output=True,
        env=env,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert "PASS" in result.stdout


def loaded_bad_modules(*, standalone_panel: bool = False) -> list[str]:
    """Allow the relocated state owners, while rejecting their heavy siblings."""
    allowed = {
        "XBrainLab.backend.dataset",
        "XBrainLab.backend.dataset.state",
        "XBrainLab.backend.preprocessor",
        "XBrainLab.backend.preprocessor.state",
        "XBrainLab.backend.training",
        "XBrainLab.backend.training.input_contract",
        "XBrainLab.backend.training.state",
        "XBrainLab.backend.training.manager",
        "XBrainLab.backend.training.lifecycle",
    }
    roots = set(_BAD_DATASET_IMPORT_ROOTS)
    if not standalone_panel:
        roots.difference_update(
            {
                "XBrainLab.backend.application.service",
                "XBrainLab.backend.application.runtime",
                "XBrainLab.backend.application.preprocess_service",
                "XBrainLab.backend.controller",
            }
        )
    return sorted(
        module
        for module in sys.modules
        if module not in allowed
        and any(module == root or module.startswith(root + ".") for root in roots)
    )
