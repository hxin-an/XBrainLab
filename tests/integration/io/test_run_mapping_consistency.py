"""Reviewed per-recording meanings must survive real import and recipe replay."""

from __future__ import annotations

import shutil
from contextlib import closing
from pathlib import Path
from typing import Any

import mne
import numpy as np
import pytest

from tests.integration.data_interpretation_support import (
    apply_reviewed,
    execute_ok,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CreateEpochCommand,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.load_data.recipe import ImportRecipe


@pytest.fixture
def service():
    with closing(ApplicationService()) as instance:
        yield instance


def _write_runs(root: Path, *, same_name: bool = False) -> list[Path]:
    paths = []
    for index, run in enumerate(("04", "08")):
        folder = root / f"sub-{index + 1}"
        folder.mkdir(parents=True)
        path = folder / ("recording_raw.fif" if same_name else f"S001R{run}_raw.fif")
        raw = mne.io.RawArray(
            np.random.default_rng(index).normal(0, 1e-6, (2, 1400)),
            mne.create_info(["C3", "C4"], 100.0, ch_types="eeg"),
            verbose=False,
        )
        raw.set_annotations(
            mne.Annotations(np.arange(1, 11), [0.0] * 10, ["T1", "T2"] * 5)
        )
        raw.save(path, overwrite=True, verbose=False)
        paths.append(path)
    return paths


def _assert_mapping_round_trip(
    root: Path,
    paths: list[Path],
    choices: dict[str, Any],
    expected: list[dict[str, str]],
    *,
    remap: dict[Path, Path] | None = None,
) -> None:
    original = {path: path.read_bytes() for path in paths}
    recipe = root.parent / "recipe.json"
    labels = {label for mapping in expected for label in mapping.values()}
    for replay in (False, True):
        with closing(ApplicationService()) as service:
            if replay:
                for source, destination in (remap or {}).items():
                    shutil.copy2(source, destination)
                execute_ok(service, ReloadInterpretationRecipeCommand(str(recipe)))
                if remap:
                    replacements = {str(src): str(dst) for src, dst in remap.items()}
                    execute_ok(
                        service,
                        PreviewInterpretationCommand(
                            choices={**choices, "eeg_file_remap": replacements}
                        ),
                    )
                    paths = [remap.get(path, path) for path in paths]
            else:
                execute_ok(
                    service,
                    ScanSourceCommand(source_path=str(root), source_hint="folder"),
                    PreviewInterpretationCommand(choices=choices),
                )
            applied = apply_reviewed(service)
            mappings = dict(zip(paths, expected, strict=True))
            recordings = service.study.preprocessed_data_list
            assert len(recordings) == len(mappings)
            for item in recordings:
                path = Path(item.get_filepath())
                mapping = mappings.pop(path)
                hint = item.get_runtime_detail("data_interpretation_epoch_hint")
                assert hint["class_map"] == mapping
                assert hint["event_label_aliases"] == mapping
                with mne.io.read_raw_fif(path, verbose=False) as source:
                    np.testing.assert_array_equal(
                        item.get_mne().get_data(), source.get_data()
                    )
                    np.testing.assert_array_equal(
                        item.get_mne().annotations.onset, source.annotations.onset
                    )
            handoff = applied.state.interpretation.epoch_handoff
            assert set(handoff["usable_class_labels"]) == labels
            assert handoff["run_dependent_mapping"] is (expected[0] != expected[1])
            if not replay:
                execute_ok(service, SaveInterpretationRecipeCommand(str(recipe)))
            epoch = execute_ok(service, CreateEpochCommand(t_min=0.0, t_max=0.25))
            assert set(epoch.state.epoch.event_ids) == labels
    assert {path: path.read_bytes() for path in original} == original


def _shared_choices(shared: dict[str, str]) -> dict[str, Any]:
    return {
        "label_carrier": "embedded_events",
        "class_map": shared,
        "internal_event_selection": {
            "label_event_codes": ["T1", "T2"],
            "not_label_event_codes": [],
            "class_map": shared,
        },
    }


@pytest.mark.parametrize("run_key", ["none", "path", "posix", "identity"])
def test_shared_internal_class_choices_survive_apply_recipe_and_epoch(
    tmp_path: Path, run_key: str
) -> None:
    """Ordinary class choices suffice; explicit recipe overrides still win."""
    root = tmp_path.resolve() / "source"
    paths = _write_runs(root)
    shared = {"T1": "A", "T2": "B"}
    override = {"T1": "left fist", "T2": "right fist"}
    choices = _shared_choices(shared)
    if run_key == "identity":
        override = {"T1": "T1", "T2": "T2"}
    if run_key != "none":
        key = paths[0].as_posix() if run_key == "posix" else str(paths[0])
        choices["run_event_mappings"] = {key: override}
    expected = [shared if run_key == "none" else override, shared]
    _assert_mapping_round_trip(root, paths, choices, expected)


@pytest.fixture
def reviewed_runs(tmp_path, service):
    tmp_path = tmp_path.resolve()
    first, _ = _write_runs(tmp_path)
    shared = {"T1": "A", "T2": "B"}
    override = {"T1": "left", "T2": "right"}
    execute_ok(
        service,
        ReviewInterpretationCommand(
            str(tmp_path),
            source_hint="folder",
            choices={
                **_shared_choices(shared),
                "run_event_mappings": {str(first): override},
            },
        ),
    )
    applied = apply_reviewed(service)
    assert applied.state.interpretation.epoch_handoff["run_dependent_mapping"]
    return service, first, shared


def test_epoch_dialog_label_edits_remain_detached(reviewed_runs):
    service, _, _ = reviewed_runs
    dialog = service.get_epoch_dialog_context()
    assert dialog.epoch_handoff and dialog.epoch_setup
    dialog.epoch_handoff["usable_class_labels"].clear()
    expected = {"A", "B", "left", "right"}
    assert set(dialog.epoch_setup["epoch_handoff"]["usable_class_labels"]) == expected
    dialog.epoch_setup["epoch_handoff"]["usable_class_labels"].clear()
    reopened = service.get_epoch_dialog_context()
    assert set(reopened.epoch_handoff["usable_class_labels"]) == expected


@pytest.mark.parametrize(
    "fault", ["changed_after_read", "read_failed", "no_aliases", "partial", "other_run"]
)
def test_epoch_uses_reviewed_hint_from_each_run_or_preserves_sources(
    reviewed_runs, monkeypatch, fault
):
    service, first, shared = reviewed_runs
    recordings = service.study.preprocessed_data_list
    source = next(raw for raw in recordings if Path(raw.get_filepath()) == first)
    read = source.get_runtime_detail
    already_read = False

    def change_evidence(key):
        nonlocal already_read
        value = read(key)
        if key == "data_interpretation_epoch_hint":
            if fault == "read_failed":
                raise OSError("unreadable event evidence")
            if fault == "no_aliases":
                value["event_label_aliases"] = {}
            elif fault == "partial":
                del value["event_label_aliases"]["T2"]
            elif fault == "other_run" or already_read:
                value["event_label_aliases"] = shared
            already_read = True
        return value

    monkeypatch.setattr(source, "get_runtime_detail", change_evidence)
    result = service.execute(CreateEpochCommand(t_min=0.0, t_max=0.25))
    if fault == "changed_after_read":
        assert result.ok, result.message
        assert set(result.state.epoch.event_ids) == {"A", "B", "left", "right"}
    else:
        assert not result.ok
        reason = (
            "could not be read"
            if fault == "read_failed"
            else "per-recording class labels are incomplete"
        )
        assert reason in result.message
        assert service.study.epoch_data is None
        assert service.study.preprocessed_data_list is recordings
        assert all(recording.is_raw() for recording in recordings)


def test_recipe_cannot_replace_a_missing_recording_with_its_namesake(
    tmp_path: Path, service: ApplicationService
) -> None:
    root = tmp_path.resolve() / "source"
    first, second = _write_runs(root, same_name=True)
    selected = [str(first), str(second)]
    recipe = tmp_path / "saved.json"
    ImportRecipe(
        recipe_id="namesakes",
        interpretation_id="reviewed",
        source_path=str(root),
        source_kind="folder",
        selected_eeg_files=selected,
        skip_labels=True,
    ).write_json(str(recipe))
    renamed = first.rename(first.with_name("moved_raw.fif"))
    replay = execute_ok(service, ReloadInterpretationRecipeCommand(str(recipe)))
    assert replay.diagnostics["validation_decision"]["decision"] == "blocked"
    summary = replay.diagnostics["preview"]["recipe_reload_summary"]
    assert [option["saved"] for option in summary["eeg_file_remap_options"]] == [
        str(first)
    ]
    eeg = next(row for row in summary["diff_rows"] if row["item"] == "EEG files")
    assert "Matched 1 saved file" in eeg["detail"]
    assert "Missing from scan" in eeg["detail"]
    assert not service.execute(ApplyInterpretationCommand(confirmed=True)).ok
    assert not service.study.loaded_data_list

    execute_ok(
        service,
        PreviewInterpretationCommand(
            choices={
                "skip_labels": True,
                "selected_eeg_files": selected,
                "eeg_file_remap": {str(first): str(renamed)},
                "metadata_overrides": {str(first): {"subject": "repaired"}},
            }
        ),
    )
    applied = apply_reviewed(service)
    assert [Path(item.get_filepath()) for item in service.study.loaded_data_list] == [
        renamed,
        second,
    ]
    assert [
        row["subject"]["value"] for row in applied.state.interpretation.metadata_preview
    ] == ["repaired", "2"]


@pytest.mark.parametrize(
    "alias", ["same_name", "short_source", "short_target", "both_short"]
)
def test_remap_cannot_overwrite_another_recordings_metadata(tmp_path, service, alias):
    root = tmp_path.resolve() / "source"
    first, second = _write_runs(root, same_name=alias == "same_name")
    source = first.name if alias in {"short_source", "both_short"} else str(first)
    target = second.name if alias in {"short_target", "both_short"} else str(second)
    review = execute_ok(
        service,
        ReviewInterpretationCommand(
            str(root),
            source_hint="folder",
            choices={
                "skip_labels": True,
                "selected_eeg_files": [source, target],
                "eeg_file_remap": {source: str(second)},
                "metadata_overrides": {
                    target: {"subject": "kept"},
                    source: {"subject": "wrong"},
                },
            },
        ),
    )
    assert review.diagnostics["validation_decision"]["decision"] == "blocked"
    metadata = review.state.interpretation.metadata_preview
    assert "kept" in {row["subject"]["value"] for row in metadata}
    assert not service.execute(ApplyInterpretationCommand(confirmed=True)).ok
    assert not service.study.loaded_data_list


@pytest.mark.parametrize(
    "case", ["unused_remap", "missing_target", "moved", "explicit", "original"]
)
def test_recording_remaps_apply_only_to_selected_sources_and_exact_destinations(
    tmp_path: Path, service: ApplicationService, case: str
):
    root = tmp_path.resolve() / "source"
    current, _ = _write_runs(root)
    old = current.with_name("old_raw.fif")
    missing = root / "absent" / current.name
    selected, remap = {
        "unused_remap": (current, {str(old): str(current)}),
        "missing_target": (old, {str(old): str(missing)}),
        "moved": (missing, {}),
        "explicit": (old, {str(old): str(current)}),
        "original": (current, {}),
    }[case]
    review = execute_ok(
        service,
        ReviewInterpretationCommand(
            str(root),
            source_hint="folder",
            choices={
                "skip_labels": True,
                "selected_eeg_files": [str(selected)],
                "eeg_file_remap": remap,
                "metadata_overrides": {
                    str(current): {"subject": "current"},
                    str(old): {"subject": "old"},
                },
            },
        ),
    )
    applied = service.execute(ApplyInterpretationCommand(confirmed=True))
    if case == "missing_target":
        assert review.diagnostics["validation_decision"]["decision"] == "blocked"
        assert not applied.ok
        assert not service.study.loaded_data_list
    else:
        assert applied.ok, applied.message
        assert [
            Path(item.get_filepath()) for item in service.study.loaded_data_list
        ] == [current]
        metadata = applied.state.interpretation.metadata_preview
        assert metadata[0]["subject"]["value"] == (
            "old" if case == "explicit" else "current"
        )


def test_file_review_admits_the_unique_basename_remap_before_reading(
    tmp_path: Path, service: ApplicationService
) -> None:
    current, _ = _write_runs(tmp_path.resolve() / "source")
    old = current.with_name("old_raw.fif")
    reviewed = execute_ok(
        service,
        ReviewInterpretationCommand(
            str(current),
            source_hint="file",
            choices={
                "skip_labels": True,
                "selected_eeg_files": [str(old)],
                "eeg_file_remap": {old.name: str(current)},
                "metadata_overrides": {str(old): {"subject": "renamed"}},
            },
        ),
    )
    assert reviewed.diagnostics["candidate"]["selected_eeg_files"] == [str(current)]
    assert (
        reviewed.state.interpretation.metadata_preview[0]["subject"]["value"]
        == "renamed"
    )


@pytest.mark.parametrize(
    "invalid", ["recording_raw.fif", {"path": "recording_raw.fif"}, [" "]]
)
def test_invalid_selection_cannot_import_the_whole_folder(tmp_path, service, invalid):
    root = tmp_path.resolve() / "source"
    _write_runs(root)
    review = service.execute(
        ReviewInterpretationCommand(
            str(root),
            source_hint="folder",
            choices={
                "selected_eeg_files": invalid,
                "skip_labels": True,
            },
        )
    )
    assert not review.ok
    assert not service.execute(ApplyInterpretationCommand(confirmed=True)).ok
    assert not service.study.loaded_data_list


def test_selected_recording_does_not_include_same_named_sibling_metadata(
    tmp_path: Path,
) -> None:
    paths = _write_runs(tmp_path / "source", same_name=True)
    with closing(ApplicationService()) as service:
        execute_ok(
            service,
            ScanSourceCommand(
                source_path=str(tmp_path / "source"), source_hint="folder"
            ),
        )
        preview = execute_ok(
            service,
            PreviewInterpretationCommand(
                choices={
                    "selected_eeg_files": [str(paths[0])],
                    "skip_labels": True,
                }
            ),
        )
        assert len(preview.state.interpretation.metadata_preview) == 1
        assert (
            preview.state.interpretation.metadata_preview[0]["subject"]["value"] == "1"
        )
        apply_reviewed(service)
        assert [
            str(item.get_filepath()) for item in service.study.preprocessed_data_list
        ] == [str(paths[0])]


@pytest.mark.parametrize(
    "mapping_key",
    [
        "path",
        "basename",
        "run",
        "run-prefix",
        "metadata-run",
        "path-remap",
        "partial-path-remap",
    ],
)
def test_reviewed_run_mapping_survives_apply_recipe_and_epoch(
    tmp_path: Path, mapping_key: str
) -> None:
    root = tmp_path / "source"
    paths = _write_runs(
        root, same_name=mapping_key in {"metadata-run", "partial-path-remap"}
    )
    expected = [
        {"T1": "left fist", "T2": "right fist"},
        {"T1": "both fists", "T2": "both feet"},
    ]
    keys = {
        "path": [str(path) for path in paths],
        "basename": [path.name for path in paths],
        "run": ["04", "08"],
        "run-prefix": ["run-04", "run-08"],
        "metadata-run": ["run-alpha", "run-beta"],
        "path-remap": [str(path) for path in paths],
        "partial-path-remap": [str(path) for path in paths],
    }[mapping_key]
    choices = {
        "selected_eeg_files": [str(path) for path in paths],
        "label_carrier": "embedded_events",
        "internal_event_selection": {"label_event_codes": ["T1", "T2"]},
        "run_event_mappings": dict(zip(keys, expected, strict=True)),
    }
    if mapping_key == "metadata-run":
        choices["metadata_overrides"] = {
            str(path): {"run": run}
            for path, run in zip(paths, ["alpha", "beta"], strict=True)
        }
    remap = {}
    if mapping_key in {"path-remap", "partial-path-remap"}:
        moved = paths if mapping_key == "path-remap" else paths[1:]
        remap = {path: path.with_name(f"renamed_{path.name}") for path in moved}
    _assert_mapping_round_trip(root, paths, choices, expected, remap=remap)


@pytest.mark.parametrize("alias", ["basename", "run", "basename-remap"])
def test_ambiguous_alias_cannot_fill_an_unmapped_recording(
    tmp_path: Path, alias: str
) -> None:
    root = tmp_path / "source"
    paths = _write_runs(root, same_name=alias.startswith("basename"))
    remap = {}
    if alias == "basename-remap":
        destination = paths[1].with_name("renamed_raw.fif")
        shutil.copy2(paths[1], destination)
        remap[str(paths[1])] = str(destination)
    reviewed = {"T1": "left fist", "T2": "right fist"}
    with closing(ApplicationService()) as service:
        execute_ok(
            service, ScanSourceCommand(source_path=str(root), source_hint="folder")
        )
        execute_ok(
            service,
            PreviewInterpretationCommand(
                choices={
                    "selected_eeg_files": [str(path) for path in paths],
                    "eeg_file_remap": remap,
                    "label_carrier": "embedded_events",
                    "internal_event_selection": {"label_event_codes": ["T1", "T2"]},
                    "run_event_mappings": {
                        **({str(paths[0]): reviewed} if not remap else {}),
                        (paths[0].name if alias.startswith("basename") else "run-04"): {
                            "T1": "wrong left",
                            "T2": "wrong right",
                        },
                    },
                    "metadata_overrides": {str(path): {"run": "04"} for path in paths},
                }
            ),
        )
        execute_ok(service, ValidateInterpretationCommand())
        unconfirmed = service.execute(ApplyInterpretationCommand(confirmed=False))
        assert not unconfirmed.ok
        assert service.study.preprocessed_data_list == []
        execute_ok(service, ApplyInterpretationCommand(confirmed=True))
        data = service.study.preprocessed_data_list
        assert len(data) == 2
        if remap:
            for item in data:
                assert item.get_runtime_detail("data_interpretation_epoch_hint") is None
                assert set(item.get_mne().annotations.description) == {"T1", "T2"}
        else:
            hints = {
                str(item.get_filepath()): item.get_runtime_detail(
                    "data_interpretation_epoch_hint"
                )["class_map"]
                for item in data
            }
            assert hints[str(paths[0])] == reviewed
            assert hints[str(paths[1])] == {}
        epoch = service.execute(CreateEpochCommand(t_min=0.0, t_max=0.25))
        assert not epoch.ok
        assert not epoch.state.epoch.exists
