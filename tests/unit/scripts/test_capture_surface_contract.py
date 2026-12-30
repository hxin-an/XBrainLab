"""Exercise both SurfaceManifest readers against the same independent faults."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import partial

import pytest
from PIL import Image

from scripts.validation import capture_artifacts, capture_ui_polish_surfaces
from scripts.validation.app_polish_capture_contract import (
    APP_POLISH_SURFACES,
    INTERNAL_EPOCH_SCREENSHOT,
    POLISH_MANIFEST,
    validate_app_polish_evidence,
)
from scripts.validation.capture_artifacts import (
    collect_source_identity,
    source_identity_digest,
    write_capture_manifest,
)
from scripts.validation.capture_manifest import SCHEMA_VERSION
from scripts.validation.data_import_capture_contract import (
    MANIFEST_NAME,
    WIZARD_MANIFEST,
)
from scripts.validation.human_like_walkthrough.readiness import frame_readiness_payload


@pytest.fixture
def wizard_manifest(tmp_path):
    filenames = ("01-choose-eeg-data.png", "05-review-and-import.png")
    for index, filename in enumerate(filenames):
        Image.new("RGB", (80 + index, 60), (35, 70, 105)).save(tmp_path / filename)
    identity = collect_source_identity()
    # Exercise the original named-branch contract even in detached CI checkouts.
    identity["branch"] = "test/data-import-capture-contract"
    identity["source_digest"] = source_identity_digest(identity)
    build = partial(
        WIZARD_MANIFEST.build,
        tmp_path,
        expected_surfaces=filenames,
        selected_surfaces=filenames,
        source_identity=identity,
        source_identity_at_start=identity,
        capture_started_at=datetime(2026, 7, 18, 4, 0, tzinfo=UTC),
        generated_at=datetime(2026, 7, 18, 4, 1, tzinfo=UTC),
        qt_platform="xcb",
        session_id="test-session",
    )
    return build, partial(WIZARD_MANIFEST.validate, expected_surfaces=filenames)


def test_wizard_atomic_publication_and_source_drift(tmp_path, wizard_manifest):
    build, _ = wizard_manifest
    payload = build()
    assert payload["source_identity"]["branch"] == "test/data-import-capture-contract"
    assert payload["capture_environment"]["qt_platform"] == "xcb"
    assert payload["capture_session"]["session_id"] == "test-session"
    path = tmp_path / MANIFEST_NAME
    write_capture_manifest(path, payload)
    assert path.is_file()
    with pytest.raises(TypeError):
        write_capture_manifest(path, {"bad": object()})
    assert not list(tmp_path.glob(f".{MANIFEST_NAME}.*"))
    assert WIZARD_MANIFEST.load(tmp_path) == payload
    changed = {**payload["source_identity"], "source_digest": "0" * 64}
    with pytest.raises(RuntimeError, match="source changed"):
        build(source_identity_at_start=changed)


@pytest.fixture(scope="module")
def polish_capture(offscreen_capture):
    directory = offscreen_capture(capture_ui_polish_surfaces)
    for name in ("training-history-few-rows.png", "training-history-many-rows.png"):
        with Image.open(directory / name) as captured:
            assert captured.mode == "RGB"
            assert "dpi" not in captured.info
    return directory


def _evidence(payload, directory, reader):
    # Each case owns its JSON. Original screenshots remain read-only.
    identity = deepcopy(payload["source_identity"])
    completed = datetime.fromisoformat(payload["generated_at_utc"])

    def validate(*, current=identity, now=completed, output=directory):
        return reader(
            payload,
            output_dir=output,
            now=now,
            refresh_source_identity=False,
            current_source_identity=current,
        )

    return payload, identity, validate


@pytest.fixture
def polish_evidence(polish_capture):
    return _evidence(
        POLISH_MANIFEST.load(polish_capture),
        polish_capture,
        validate_app_polish_evidence,
    )


@pytest.fixture(params=["wizard", "polish"])
def surface_evidence(request, tmp_path):
    if request.param == "polish":
        return request.getfixturevalue("polish_evidence")
    build, reader = request.getfixturevalue("wizard_manifest")
    return _evidence(build(), tmp_path, reader)


def test_replay_requires_same_source_content_and_complete_inventory(surface_evidence):
    payload, identity, validate = surface_evidence
    assert validate() == (True, "")
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["capture_scope"]["complete"] is True
    assert identity["commit_sha"] and identity["dirty_digest"]
    assert identity["head_tree_sha"]
    session = payload["capture_session"]
    assert session["source_identity_stable"] is True
    assert session["source_digest_at_completion"] == identity["source_digest"]
    assert len(payload["screenshots"]) == (25 if "surface_contracts" in payload else 2)
    for metadata in payload["screenshots"].values():
        assert metadata["dimensions"]
        assert metadata["byte_size"] > 0
        assert len(metadata["sha256"]) == 64

    current = dict(
        identity,
        branch=f"{identity['branch']}-different",
        commit_sha="a" * 40,
        head_tree_sha="b" * 40,
        dirty=not identity["dirty"],
        dirty_digest="c" * 64,
        source_digest="d" * 64,
    )
    assert validate(current=current) == (True, "")
    stale = {**identity, "source_content_digest": "0" * 64}
    ok, reason = validate(current=stale)
    assert not ok and "stale (source_content_digest)" in reason.lower()


@pytest.mark.parametrize("days,reason", [(-1, "future"), (2, "timestamp is stale")])
def test_surface_evidence_requires_fresh_utc_time(surface_evidence, days, reason):
    payload, _, validate = surface_evidence
    completed = datetime.fromisoformat(payload["generated_at_utc"])
    assert completed.utcoffset() == timedelta(0)
    ok, issue = validate(now=completed + timedelta(days=days))
    assert not ok and reason in issue.lower()


@pytest.mark.parametrize(
    ("narrow_inventory", "expected"),
    [(False, "partial capture"), (True, "canonical surface inventory")],
)
def test_manifest_rejects_missing_surface(surface_evidence, narrow_inventory, expected):
    payload, _, validate = surface_evidence
    scope = payload["capture_scope"]
    missing = scope["selected_surfaces"].pop()
    scope["complete"] = narrow_inventory
    if narrow_inventory:
        scope["expected_surfaces"].pop()
    payload["screenshots"].pop(missing)
    if "surface_contracts" in payload:
        payload["surface_contracts"].pop(missing)

    ok, reason = validate()
    assert ok is False
    assert expected in reason.lower()


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        ("missing-schema", "schema version"),
        ("truthy-complete", "completeness"),
        ("float-dimensions", "dimensions"),
        ("changed-digest", "capture completion"),
        ("missing-sha256", "incomplete"),
        ("missing-tree", "missing fields"),
    ],
)
def test_manifest_rejects_inconsistent_contract(surface_evidence, damage, expected):
    payload, _, validate = surface_evidence
    screenshot = payload["screenshots"][next(iter(payload["screenshots"]))]
    match damage:
        case "truthy-complete":
            payload["capture_scope"]["complete"] = "false"
        case "missing-schema":
            del payload["schema_version"]
        case "float-dimensions":
            screenshot["dimensions"] = list(map(float, screenshot["dimensions"]))
        case "changed-digest":
            payload["capture_session"]["source_digest_at_completion"] = "0" * 64
        case "missing-sha256":
            del screenshot["sha256"]
        case "missing-tree":
            del payload["source_identity"]["head_tree_sha"]

    ok, reason = validate()
    assert ok is False
    assert expected in reason.lower()


@pytest.mark.parametrize(
    ("image_format", "color", "expected"),
    [
        ("JPEG", (40, 80, 120), "PNG"),
        ("PNG", (255, 0, 0), "metadata/hash mismatch"),
    ],
    ids=["non-png-matching-hash", "tampered-png"],
)
def test_manifest_rejects_invalid_screenshot(
    tmp_path, surface_evidence, image_format, color, expected
):
    payload, _, validate = surface_evidence
    filename = next(iter(payload["screenshots"]))
    path = tmp_path / filename
    Image.new("RGB", (20, 12), color).save(path, format=image_format)
    if image_format == "JPEG":
        payload["screenshots"][filename] = {
            **capture_artifacts.inspect_screenshot_artifact(path),
            "path": filename,
        }
    ok, reason = validate(output=tmp_path)
    assert ok is False
    assert expected in (reason if image_format == "JPEG" else reason.lower())


def _remove_matching_regions(contract, remove):
    frame = contract["frame_readiness"]
    frame.update(
        frame_readiness_payload(
            changed_pixel_ratio=frame["max_changed_pixel_ratio"],
            required_regions=[
                name for name in frame["required_regions"] if not remove(name)
            ],
            reference_matches=[
                item
                for item in frame["reference_regions"]
                if not remove(item["surface_name"])
            ],
        )
    )


def test_app_polish_validator_requires_many_row_cell_pixel_evidence(polish_evidence):
    payload, _, validate = polish_evidence
    contract = payload["surface_contracts"]["training-history-many-rows.png"]
    for field, invalid, expected in (
        ("row_count", 9.9, "row count"),
        ("visible_row_capacity", 1.5, "capacity"),
        ("statuses", ["Running", *["unknown"] * 8], "state contract"),
        (
            "fully_visible_rows",
            [False, *contract["fully_visible_rows"][1:]],
            "visible rows",
        ),
        ("summary_has_data", False, "empty Data Summary"),
        ("vertical_scroll_maximum", 0, "row scrolling"),
    ):
        original = contract[field]
        contract[field] = invalid
        ok, reason = validate()
        assert not ok and expected in reason
        contract[field] = original

    _remove_matching_regions(
        contract,
        lambda name: name.startswith(
            ("Training History cell row 1:", "Training History cell row 2:")
        ),
    )
    ok, reason = validate()
    assert not ok
    assert "cell evidence is incomplete" in reason


def test_app_polish_validator_accepts_cells_hidden_by_horizontal_scroll(
    polish_evidence,
):
    payload, _, validate = polish_evidence
    contract = payload["surface_contracts"]["training-history-few-rows.png"]
    contract["horizontal_scroll_maximum"] = 120
    contract["horizontal_scroll_visible"] = True
    contract["all_columns_visible_without_scroll"] = False
    _remove_matching_regions(contract, lambda name: name.endswith(": Test Acc"))
    ok, reason = validate()
    assert ok, reason


@pytest.mark.parametrize("field", ["luminance", "color_span"])
def test_training_button_summary_must_follow_its_rgb_measurements(
    polish_evidence, field
):
    payload, _, validate = polish_evidence
    visual = payload["surface_contracts"]["training-history-many-rows.png"][
        "stop_visual"
    ]
    visual[field] = (visual[field] + 1) % 255
    ok, reason = validate()
    assert not ok and "button evidence" in reason


def test_training_history_disabled_start_must_differ_from_active(polish_evidence):
    payload, _, validate = polish_evidence
    contracts = payload["surface_contracts"]
    few = contracts["training-history-few-rows.png"]
    many = contracts["training-history-many-rows.png"]
    ok, reason = validate()
    assert ok, reason
    assert few["start_visual"] != many["start_visual"]
    many["start_visual"] = few["start_visual"]
    ok, reason = validate()
    assert not ok and "disabled Start is not visually distinct" in reason


@pytest.mark.parametrize(
    "fault", ["boolean_ratio", "non_string_region", "duplicate_region", "boolean_limit"]
)
def test_recheck_frame_measurements_even_when_marked_stable(polish_evidence, fault):
    payload, _, validate = polish_evidence
    frame = payload["surface_contracts"][APP_POLISH_SURFACES[0]]["frame_readiness"]
    assert frame["stable"] is True
    if fault == "boolean_ratio":
        frame["max_changed_pixel_ratio"] = False
    elif fault == "boolean_limit":
        frame["reference_regions"][0]["maximum_allowed_changed_pixel_ratio"] = True
    elif fault == "non_string_region":
        frame["required_regions"].append(None)
    else:
        frame["required_regions"] = [frame["required_regions"][0]] * 2
    ok, reason = validate()
    expected = (
        "reference region metrics" if fault == "boolean_limit" else "frame readiness"
    )
    assert not ok and expected in reason


def test_extreme_pixel_counts_reject_evidence_without_aborting(polish_evidence):
    payload, _, validate = polish_evidence
    frame = payload["surface_contracts"][APP_POLISH_SURFACES[0]]["frame_readiness"]
    frame["reference_regions"][0]["edge_recall"] = 10**400
    ok, reason = validate()
    assert not ok and "region metrics" in reason


def test_app_polish_validator_rejects_machine_pass_without_stable_frames(
    polish_evidence,
) -> None:
    payload, _, validate = polish_evidence
    payload["surface_contracts"][APP_POLISH_SURFACES[0]]["frame_readiness"] = {
        "consecutive_complete_frames": 1,
        "stable": False,
        "max_changed_pixel_ratio": 0.6,
        "required_regions": [],
    }

    ok, reason = validate()

    assert ok is False
    assert "frame readiness" in reason.lower()


@pytest.mark.parametrize(
    ("invalid", "expected"),
    [
        ("missing cancel", "visible-control contract is incomplete"),
        ("toggle", "baseline toggle"),
    ],
)
def test_app_polish_validator_rejects_incorrect_epoch_controls(
    polish_evidence, invalid, expected
):
    payload, _, validate = polish_evidence
    contract = payload["surface_contracts"][INTERNAL_EPOCH_SCREENSHOT]
    if invalid == "toggle":
        contract["baseline_toggle_state"] = "Off"
    else:
        contract["verified_controls"].remove("Cancel")
    ok, reason = validate()
    assert ok is False
    assert expected in reason.lower()


def test_app_polish_validator_checks_allocations_against_recorded_total(
    polish_evidence,
):
    payload, _, check = polish_evidence
    filename = "data-splitting-preview-dialog.png"
    original = payload["surface_contracts"][filename]

    def validate(contract):
        payload["surface_contracts"][filename] = contract
        return check()

    assert validate(original) == (True, "")
    for changes in (
        {"train": -1000, "validation": 999, "test": 888},
        {"train": -1, "validation": 97, "test": 24},
        {"train": 1},
        {"train": 96, "validation": 24, "test": 0},
        {"train": 0, "validation": 96, "test": 24},
        {"train": 73, "validation": 24, "test": 23},
        {"train": "72"},
        {"test": True},
        {"validation": 24.5},
        {"total": original["trial_count"] + 0.5},
    ):
        corrupted = deepcopy(original)
        corrupted["dataset_rows"][0].update(changes)
        ok, reason = validate(corrupted)
        assert not ok and "trial" in reason, changes

    no_counts = deepcopy(original)
    del no_counts["trial_count"]
    for row in no_counts["dataset_rows"]:
        for field in ("train", "validation", "test", "total"):
            del row[field]
    assert not validate(no_counts)[0]
    assert not validate({**original, "k_fold_count": 2})[0]

    without_validation = deepcopy(original)
    for row in without_validation["dataset_rows"]:
        row["train"] += row["validation"]
        row["validation"] = 0
    assert validate(without_validation) == (True, "")
