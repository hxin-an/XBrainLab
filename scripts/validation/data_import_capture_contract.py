"""Independent wizard labels and capture metadata."""

from scripts.validation.capture_manifest import SurfaceManifest

MANIFEST_NAME = "data-import-wizard-steps-evidence.json"
WIZARD_MANIFEST = SurfaceManifest(
    name="Data Import capture",
    filename=MANIFEST_NAME,
    artifact_type="xbrainlab.data_import_wizard_steps",
    generator="scripts/validation/capture_data_import_wizard_steps.py",
    environment={"capture_kind": "xcb_native_window", "qt_style": "Fusion"},
    claim="Automated xcb Data Import capture evidence",
)

# Independent of the live wizard so a changed label fails both capture paths.
DATA_IMPORT_STEP_TITLES = (
    "Choose EEG Data",
    "Load Labels",
    "Review Metadata",
    "Match Labels",
    "Review and Import",
)
REVIEW_ITEMS = (
    "EEG data",
    "Metadata",
    "Label source",
    "Label placement",
    "Resource check",
    "Recipe",
)
_COMPACT_STEP_TITLES = (
    "EEG",
    "Labels",
    "Details",
    "Match",
    "Review",
)
WIZARD_STEP_TEXT = tuple(
    f"{index}. {title}" for index, title in enumerate(DATA_IMPORT_STEP_TITLES, 1)
)
WIZARD_COMPACT_STEP_TEXT = tuple(
    f"{index}. {title}" for index, title in enumerate(_COMPACT_STEP_TITLES, 1)
)


def next_step_action(step_title: str) -> str | None:
    """Return the expected Next label, or None on the final review page."""
    next_index = DATA_IMPORT_STEP_TITLES.index(step_title) + 1
    if next_index == len(DATA_IMPORT_STEP_TITLES):
        return None
    return f"Next: {DATA_IMPORT_STEP_TITLES[next_index]}"
