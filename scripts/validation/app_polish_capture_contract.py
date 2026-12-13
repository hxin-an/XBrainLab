"""Fail-closed evidence contract for app-polish UI captures."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from scripts.validation.capture_artifacts import ROOT, collect_source_identity
from scripts.validation.capture_manifest import DEFAULT_MAX_AGE, SurfaceManifest

MANIFEST_NAME = "app-polish-evidence.json"
POLISH_MANIFEST = SurfaceManifest(
    name="App-polish",
    filename=MANIFEST_NAME,
    artifact_type="xbrainlab.app_polish_ui_surfaces",
    generator="scripts/validation/capture_ui_polish_surfaces.py",
    environment={
        "capture_kind": "deterministic_qt_widget",
        "qt_style": "Fusion",
        "application_stylesheet": "Stylesheets.MAIN_WINDOW",
    },
    claim="Automated Qt capture evidence",
)
FILTERING_SURFACES = (
    "preprocess-filtering-default.png",
    "preprocess-filtering-notch-only.png",
)
INTERNAL_EPOCH_SCREENSHOT = "preprocess-epoching-internal-events-dialog.png"
BIDS_EPOCH_SCREENSHOT = "preprocess-epoching-bids-interval-duration-dialog.png"
EPOCH_REQUIRED_CONTROLS = {
    INTERNAL_EPOCH_SCREENSHOT: (
        "Create EEG Epochs",
        "Confirm",
        "Imported event setup",
        "labels inside EEG files",
        "Events inside EEG files",
        "Events",
        "Time Window",
        "Baseline Correction",
        "Cancel",
    ),
    BIDS_EPOCH_SCREENSHOT: (
        "Create EEG Epochs",
        "Confirm",
        "BIDS events from import",
        "trial_type",
        "Window mode",
        "Fixed to largest duration",
        "Use one fixed window.",
        "Events",
        "Time Window",
        "Baseline Correction",
        "Cancel",
    ),
}
EPOCH_SCENARIOS = {
    INTERNAL_EPOCH_SCREENSHOT: "internal_events",
    BIDS_EPOCH_SCREENSHOT: "bids_interval_duration",
}
EPOCH_BASELINE_STATE = {
    INTERNAL_EPOCH_SCREENSHOT: "On",
    BIDS_EPOCH_SCREENSHOT: "Off",
}
TRAINING_HISTORY_SCENARIOS = {
    "training-history-few-rows.png": (2, False),
    "training-history-many-rows.png": (9, True),
}
ASSISTANT_SCENARIOS = {
    "assistant-setup-required-narrow.png": (320, "Assistant setup required"),
    "assistant-active-turn-narrow.png": (420, None),
    "assistant-loading.png": (420, "Loading local assistant"),
    "assistant-failed.png": (420, "Assistant unavailable"),
    "assistant-recovery-loading.png": (420, "Retrying local assistant"),
}
APP_POLISH_SURFACES = (
    "model-selection-dialog.png",
    "training-setting-dialog.png",
    "preprocess-rereference-dialog.png",
    *FILTERING_SURFACES,
    INTERNAL_EPOCH_SCREENSHOT,
    BIDS_EPOCH_SCREENSHOT,
    "data-splitting-dialog.png",
    "data-splitting-dialog-narrow.png",
    "data-splitting-preview-dialog.png",
    *ASSISTANT_SCENARIOS,
    "saliency-setting-dialog.png",
    "saliency-setting-single-method.png",
    "saliency-setting-empty-state.png",
    "set-montage-dialog.png",
    "electrode-layout-bids-summary.png",
    "electrode-layout-bids-picker.png",
    "evaluation-controls-panel.png",
    "evaluation-metrics-table.png",
    *TRAINING_HISTORY_SCENARIOS,
)


def build_app_polish_evidence(
    output_dir: Path,
    *,
    expected_surfaces: Sequence[str],
    selected_surfaces: Sequence[str],
    surface_contracts: Mapping[str, Mapping[str, Any]],
    generated_at: datetime | None = None,
    capture_started_at: datetime | None = None,
    source_identity: Mapping[str, Any] | None = None,
    source_identity_at_start: Mapping[str, Any] | None = None,
    qt_platform: str,
    platform_system: str = "",
    requested_scale_factor: float = 1.0,
    observed_device_pixel_ratio: float = 1.0,
) -> dict[str, Any]:
    """Build a content-addressed manifest after every capture has settled."""
    completed = generated_at or datetime.now(UTC)
    evidence = POLISH_MANIFEST.build(
        output_dir,
        expected_surfaces=expected_surfaces,
        selected_surfaces=selected_surfaces,
        source_identity=source_identity
        if source_identity is not None
        else collect_source_identity(ROOT, refresh=True),
        source_identity_at_start=source_identity_at_start,
        capture_started_at=capture_started_at or completed,
        generated_at=completed,
        qt_platform=qt_platform,
    )
    evidence["capture_environment"].update(
        platform_system=platform_system,
        requested_scale_factor=float(requested_scale_factor),
        observed_device_pixel_ratio=float(observed_device_pixel_ratio),
    )
    evidence["surface_contracts"] = {
        name: dict(contract)
        for name, contract in surface_contracts.items()
        if name in evidence["screenshots"]
    }
    return evidence


def validate_app_polish_evidence(
    payload: Mapping[str, Any],
    *,
    output_dir: Path,
    require_complete: bool = True,
    max_age: timedelta | None = DEFAULT_MAX_AGE,
    now: datetime | None = None,
    refresh_source_identity: bool = True,
    current_source_identity: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Reject missing, stale, tampered, or semantically inconsistent evidence."""
    ok, reason = POLISH_MANIFEST.validate(
        payload,
        output_dir=output_dir,
        expected_surfaces=APP_POLISH_SURFACES,
        require_complete=require_complete,
        max_age=max_age,
        now=now,
        refresh_source_identity=refresh_source_identity,
        current_source_identity=current_source_identity,
    )
    if not ok:
        return False, reason
    contracts = _mapping(payload.get("surface_contracts"))
    if contracts.keys() != payload["screenshots"].keys():
        return False, "App-polish surface contracts do not match selected surfaces."
    for filename in payload["capture_scope"]["selected_surfaces"]:
        ok, reason = _validate_surface_contract(filename, contracts[filename])
        if not ok:
            return False, reason
    return _validate_training_history_visual_pair(contracts)


def _validated_frame_regions(
    filename: str, frame: Mapping[str, Any]
) -> tuple[set[str], str]:
    required = _string_list(frame.get("required_regions"))
    if (
        _positive_int(frame.get("consecutive_complete_frames")) != 2
        or frame.get("stable") is not True
        or not required
        or frame.get("reference_validated") is not True
        or frame.get("capture_method") != "QWidget.grab"
    ):
        return set(), f"App-polish frame readiness contract is incomplete: {filename}."
    try:
        changed = float(frame["max_changed_pixel_ratio"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return set(), f"App-polish frame readiness ratio is invalid: {filename}."
    if not 0.0 <= changed <= 0.12:
        return set(), f"App-polish frame readiness did not settle: {filename}."

    count = _positive_int(frame.get("reference_comparison_count"))
    try:
        expected_minimum = float(frame["minimum_reference_edge_recall"])
        expected_maximum = float(frame["maximum_reference_changed_pixel_ratio"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return set(), f"App-polish reference render metrics are invalid: {filename}."
    if (
        count < len(required)
        or not 0.42 <= expected_minimum <= 1.0
        or not 0.0 <= expected_maximum <= 1.0
    ):
        return set(), f"App-polish reference render contract failed: {filename}."
    regions = _mapping_list(frame.get("reference_regions"))
    if len(regions) != count:
        return set(), f"App-polish reference region evidence is incomplete: {filename}."
    names = {str(region.get("surface_name") or "") for region in regions}
    if len(names) != count or not set(required) <= names:
        return set(), f"App-polish reference region names are inconsistent: {filename}."

    minimum, maximum = 1.0, 0.0
    for region in regions:
        ok, reason = _validate_reference_region(filename, region)
        if not ok:
            return set(), reason
        minimum = min(minimum, float(region["edge_recall"]))
        maximum = max(maximum, float(region["changed_pixel_ratio"]))
    if round(minimum, 6) != round(expected_minimum, 6) or round(maximum, 6) != round(
        expected_maximum, 6
    ):
        return (
            set(),
            f"App-polish reference region summary is inconsistent: {filename}.",
        )
    return names, ""


def _validate_surface_contract(filename: str, value: object) -> tuple[bool, str]:
    contract = _mapping(value)
    if contract.get("contract_version") != 1 or contract.get("passed") is not True:
        return False, f"App-polish surface contract did not pass: {filename}."
    verified_controls = _string_list(contract.get("verified_controls"))
    if not verified_controls:
        return False, f"App-polish visible-control contract is missing: {filename}."
    region_names, reason = _validated_frame_regions(
        filename, _mapping(contract.get("frame_readiness"))
    )
    if reason:
        return False, reason

    if filename == "data-splitting-preview-dialog.png":
        if contract.get("kind") != "data_splitting_preview":
            return False, "Data splitting semantic contract kind is invalid."
        reason = data_split_state_error(contract)
        return not reason, reason

    if filename in EPOCH_SCENARIOS:
        return _validate_epoch_surface(filename, contract, verified_controls)
    if filename in TRAINING_HISTORY_SCENARIOS:
        return _validate_history_surface(filename, contract, region_names)
    return True, ""


def _validate_epoch_surface(
    filename: str, contract: Mapping[str, Any], verified_controls: list[str]
) -> tuple[bool, str]:
    if contract.get("kind") != "epoching_dialog":
        return False, f"Epoch surface contract kind is invalid: {filename}."
    if contract.get("scenario") != EPOCH_SCENARIOS[filename]:
        return False, f"Epoch scenario identity is invalid: {filename}."
    if contract.get("primary_action") != "Confirm":
        return False, f"Epoch primary action is missing: {filename}."
    if contract.get("cancel_action") != "Cancel":
        return False, f"Epoch cancel action is missing: {filename}."
    if _positive_int(contract.get("selected_event_count")) <= 0:
        return False, f"Epoch event selection is empty: {filename}."
    if contract.get("window_mode_valid") is not True:
        return False, f"Epoch window mode is invalid: {filename}."
    if contract.get("primary_action_enabled") is not True:
        return False, f"Epoch primary action is disabled: {filename}."
    missing_controls = [
        item
        for item in EPOCH_REQUIRED_CONTROLS[filename]
        if not any(item in observed for observed in verified_controls)
    ]
    if missing_controls:
        return False, f"Epoch visible-control contract is incomplete: {filename}."
    if contract.get("baseline_toggle_state") != EPOCH_BASELINE_STATE[filename]:
        return False, f"Epoch baseline toggle state is invalid: {filename}."
    if filename == INTERNAL_EPOCH_SCREENSHOT and (
        contract.get("source") != "labels inside EEG files"
        or contract.get("placement_method") != "internal_events"
        or contract.get("placement_label") != "Events inside EEG files"
        or contract.get("window_mode") != "event_locked"
    ):
        return False, "Internal-event Epoch contract is inconsistent."
    if filename == BIDS_EPOCH_SCREENSHOT and (
        contract.get("source") != "BIDS events"
        or contract.get("placement_method") != "interval"
        or contract.get("placement_label") != "Label interval"
        or contract.get("label_field") != "trial_type"
        or contract.get("window_mode") != "duration"
        or contract.get("time_field") != "onset"
        or contract.get("duration_field") != "duration"
    ):
        return False, "BIDS interval/duration Epoch contract is inconsistent."
    return True, ""


def _validate_history_surface(
    filename: str, contract: Mapping[str, Any], region_names: set[str]
) -> tuple[bool, str]:
    if contract.get("kind") != "training_history":
        return False, f"Training History contract kind is invalid: {filename}."
    reason = training_history_state_error(filename, contract)
    if reason:
        return False, reason
    _, expected_running = TRAINING_HISTORY_SCENARIOS[filename]
    horizontal_scroll = contract.get("horizontal_scroll_maximum")
    if (
        _button_visual_signature(contract.get("start_visual")) is None
        or _button_visual_signature(contract.get("stop_visual")) is None
    ):
        return False, f"Training History button evidence is incomplete: {filename}."
    required_chrome = {
        "Training History chrome title: TRAINING PLOTS",
        "Training History chrome title: TRAINING HISTORY",
        "Training History chrome tab: Accuracy",
        "Training History chrome tab: Loss",
        "Training History chrome tab: Log",
    }
    if not required_chrome <= region_names:
        return False, f"Training History chrome evidence is incomplete: {filename}."
    rows = (1, 2, 3) if expected_running else (1, 2)
    columns = ["Group", "Run", "Model", "Status"]
    if horizontal_scroll == 0:
        columns.append("Test Acc")
    required_cell_names = {
        f"Training History cell row {row}: {column}"
        for row in rows
        for column in columns
    }
    if expected_running and horizontal_scroll == 0:
        required_cell_names.update(
            f"Training History cell row {row}: {column}"
            for row in (1, 2)
            for column in ("Training epochs", "Train Loss", "Train Acc", "Val Loss")
        )
    if not required_cell_names <= region_names:
        return False, f"Training History cell evidence is incomplete: {filename}."
    return True, ""


def data_split_state_error(state: Mapping[str, Any]) -> str:
    """Check the observed K-fold rows both at capture and after serialization."""
    fold_count = _positive_int(state.get("k_fold_count"))
    if state.get("split_unit") != "K Fold" or fold_count < 2:
        return "Data splitting K-fold control is invalid."
    rows = state.get("dataset_rows")
    if not isinstance(rows, list) or len(rows) != fold_count:
        return "Data splitting K-fold count and result rows disagree."
    trial_count = _positive_int(state.get("trial_count"))
    if trial_count == 0:
        return "Data splitting trial count is invalid."
    testing_trials = 0
    for index, row in enumerate(rows, 1):
        if not isinstance(row, Mapping) or row.get("name") != f"Fold {index}":
            return "Data splitting result row names disagree with the controls."
        allocated = 0
        for field in ("train", "validation", "test"):
            count = row.get(field)
            if type(count) is not int or count < 0:
                return "Data splitting trial allocations must be nonnegative integers."
            if count == 0 and field != "validation":
                return (
                    "Data splitting train and test trial allocations must be nonempty."
                )
            allocated += count
        if _positive_int(row.get("total")) != trial_count or allocated != trial_count:
            return "Data splitting trial allocations, total and trial count disagree."
        testing_trials += row["test"]
    if testing_trials != trial_count:
        return (
            "Data splitting test trial counts across folds must sum to the trial count."
        )
    return ""


def training_history_state_error(filename: str, state: Mapping[str, Any]) -> str:
    """Check the Training History observation at capture and on published readback."""
    expected_rows, running = TRAINING_HISTORY_SCENARIOS[filename]
    if _positive_int(state.get("row_count")) != expected_rows:
        return f"Training History row count is invalid: {filename}."
    if state.get("running") is not running:
        return f"Training History running state is invalid: {filename}."
    if state.get("summary_has_data") is not True:
        return f"{filename} has a contradictory empty Data Summary."
    vertical = state.get("vertical_scroll_maximum")
    if type(vertical) is not int or vertical < 0 or (vertical > 0) != running:
        return f"{filename} has the wrong row scrolling behavior."
    expected_statuses = ["Completed"] * expected_rows
    if running:
        expected_statuses[0] = "Running"
    if (
        state.get("statuses") != expected_statuses
        or state.get("start_enabled") is not (not running)
        or state.get("stop_enabled") is not running
        or state.get("key_columns_fit") is not True
        or state.get("all_visible_text_fits") is not True
        or not _training_history_horizontal_scroll_valid(state)
    ):
        return f"Training History state contract is inconsistent: {filename}."
    capacity = _positive_int(state.get("visible_row_capacity"))
    if capacity <= 0:
        return f"Training History visible capacity is missing: {filename}."
    visible = state.get("fully_visible_rows")
    if (
        not isinstance(visible, list)
        or visible != list(range(min(expected_rows, capacity)))
        or any(type(index) is not int for index in visible)
    ):
        return f"Training History visible rows are incomplete: {filename}."
    if state.get("partially_visible_rows") != []:
        return f"Training History clips a partial row: {filename}."
    return ""


def _training_history_horizontal_scroll_valid(state: Mapping[str, Any]) -> bool:
    maximum = state.get("horizontal_scroll_maximum")
    if type(maximum) is not int or maximum < 0:
        return False
    if maximum == 0:
        return state.get("all_columns_visible_without_scroll") is True
    return (
        state.get("horizontal_scroll_visible") is True
        and state.get("all_columns_visible_without_scroll") is False
    )


def _validate_training_history_visual_pair(
    contracts: Mapping[str, Any],
) -> tuple[bool, str]:
    few = _mapping(contracts.get("training-history-few-rows.png"))
    many = _mapping(contracts.get("training-history-many-rows.png"))
    if not few or not many:
        return True, ""
    few_start = _button_visual_signature(few.get("start_visual"))
    many_start = _button_visual_signature(many.get("start_visual"))
    few_stop = _button_visual_signature(few.get("stop_visual"))
    many_stop = _button_visual_signature(many.get("stop_visual"))
    signatures = [
        signature
        for signature in (few_start, many_start, few_stop, many_stop)
        if signature is not None
    ]
    if len(signatures) != 4:
        return False, "Training History button visual evidence is incomplete."
    few_start, many_start, few_stop, many_stop = signatures
    if _rgb_distance(few_start, many_start) < 35.0:
        return False, "Training History disabled Start is not visually distinct."
    if _rgb_distance(few_stop, many_stop) < 35.0:
        return False, "Training History disabled Stop is not visually distinct."
    if many_start["color_span"] >= few_start["color_span"] - 8.0:
        return False, "Training History disabled Start still reads as primary."
    return True, ""


def _button_visual_signature(value: object) -> dict[str, float] | None:
    signature = _mapping(value)
    rgb = signature.get("mean_rgb")
    if (
        not isinstance(rgb, list)
        or len(rgb) != 3
        or not all(isinstance(channel, (int, float)) for channel in rgb)
    ):
        return None
    try:
        parsed = {
            "red": float(rgb[0]),
            "green": float(rgb[1]),
            "blue": float(rgb[2]),
            "luminance": float(signature["luminance"]),
            "color_span": float(signature["color_span"]),
        }
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return parsed if all(0.0 <= value <= 255.0 for value in parsed.values()) else None


def _rgb_distance(
    first: Mapping[str, float],
    second: Mapping[str, float],
) -> float:
    return (
        sum(
            (first[channel] - second[channel]) ** 2
            for channel in ("red", "green", "blue")
        )
        ** 0.5
    )


def _validate_reference_region(
    filename: str,
    region: Mapping[str, Any],
) -> tuple[bool, str]:
    name = str(region.get("surface_name") or "")
    bounds = region.get("bounds")
    if (
        not name
        or not isinstance(bounds, list)
        or len(bounds) != 4
        or not all(isinstance(value, int) for value in bounds)
        or bounds[0] >= bounds[2]
        or bounds[1] >= bounds[3]
    ):
        return False, f"App-polish reference region geometry is invalid: {filename}."
    try:
        edge_recall = float(region["edge_recall"])
        changed_ratio = float(region["changed_pixel_ratio"])
        missing_tile_ratio = float(region["missing_detail_tile_ratio"])
        minimum_edge_recall = float(region["minimum_required_edge_recall"])
        maximum_changed_ratio = float(region["maximum_allowed_changed_pixel_ratio"])
        maximum_missing_tile_ratio = float(
            region["maximum_allowed_missing_detail_tile_ratio"]
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False, f"App-polish reference region metrics are invalid: {filename}."
    minimum_edge_pixels = _positive_int(region.get("minimum_reference_edge_pixels"))
    if (
        minimum_edge_pixels < 4
        or _positive_int(region.get("reference_edge_pixels")) < minimum_edge_pixels
        or _positive_int(region.get("detail_tile_count")) < 1
        or not 0.0 <= minimum_edge_recall <= edge_recall <= 1.0
        or not 0.0 <= changed_ratio <= maximum_changed_ratio <= 1.0
        or not 0.0 <= missing_tile_ratio <= maximum_missing_tile_ratio <= 1.0
    ):
        return False, f"App-polish reference region failed: {filename} ({name})."
    return True, ""


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _string_list(value: object) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [str(item) for item in value]


def _mapping_list(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _positive_int(value: object) -> int:
    return value if type(value) is int and value > 0 else 0
