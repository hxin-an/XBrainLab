"""Recording selection, dependency admission and remapping."""

import json
from pathlib import Path

import pytest

from tests.unit.backend.load_data.candidate_fixtures import (
    _bids_runs,
    _candidate,
    _class_value_decision,
    _events_scan,
    _mi_metadata,
    _mi_run,
    _recordings,
    _scan,
)
from tests.unit.backend.load_data.interpretation_fixtures import (
    admitted_reader,
    copy_brainvision_recording,
    write_external_set_header,
)
from tests.unit.backend.load_data.interpretation_fixtures import (
    metadata_field as _field,
)
from tests.unit.backend.path_assertions import (
    assert_filesystem_path_lists_equal,
    assert_filesystem_paths_equal,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.load_data.candidate import (
    build_interpretation_candidate,
    resolve_interpretation_resource_scope,
)
from XBrainLab.backend.load_data.metadata import (
    FileMetadataResolution,
)
from XBrainLab.backend.load_data.review import (
    build_interpretation_preview,
)


def test_candidate_rejects_label_carrier_changed_after_resource_admission(
    tmp_path,
    monkeypatch,
) -> None:
    eeg_path = tmp_path / "signal.npy"
    label_path = tmp_path / "labels.csv"
    eeg_path.write_bytes(b"eeg")
    label_path.write_text("label\nleft\n", encoding="utf-8")
    paths = [str(eeg_path), str(label_path)]
    reader = admitted_reader(paths, monkeypatch)
    label_path.write_text("label\nchanged\n", encoding="utf-8")

    with pytest.raises(PreconditionError) as raised:
        build_interpretation_candidate(
            candidate_id="candidate-admission-label",
            scan=_recordings(
                eeg_path, labels=[label_path], bids={"is_bids": False}, metadata=[]
            ),
            resource_reader=reader,
        )

    assert raised.value.diagnostics["purpose"] == "label carrier preview"


def test_bids_review_rejects_eeg_changed_after_resource_admission(
    tmp_path,
    monkeypatch,
) -> None:
    eeg_path = tmp_path / "sub-01_task-mi_eeg.fif"
    events_path = tmp_path / "sub-01_task-mi_events.tsv"
    eeg_path.write_bytes(b"not-yet-materialized")
    events_path.write_text(
        "onset\tduration\ttrial_type\n0\t1\tleft\n",
        encoding="utf-8",
    )
    paths = [str(eeg_path), str(events_path)]
    reader = admitted_reader(paths, monkeypatch)
    eeg_path.write_bytes(b"changed-after-admission")

    with pytest.raises(PreconditionError) as raised:
        build_interpretation_candidate(
            candidate_id="candidate-admission-bids",
            scan=_bids_runs(
                [_mi_run(eeg_path, events_path)], source_path=str(tmp_path), metadata=[]
            ),
            choices={
                "label_carrier_choices": {
                    str(events_path): {"label_field": "trial_type"}
                }
            },
            resource_reader=reader,
        )

    assert raised.value.diagnostics["purpose"] == "BIDS run review"


def test_internal_event_preview_rejects_eeg_changed_after_resource_admission(
    tmp_path,
    monkeypatch,
) -> None:
    eeg_path = tmp_path / "embedded-events.gdf"
    eeg_path.write_bytes(b"original-header")
    reader = admitted_reader([str(eeg_path)], monkeypatch)
    eeg_path.write_bytes(b"changed-header!")

    with pytest.raises(PreconditionError) as raised:
        build_interpretation_candidate(
            candidate_id="candidate-admission-embedded",
            scan=_recordings(eeg_path, bids={"is_bids": False}, metadata=[]),
            choices={"label_carrier": "embedded_events"},
            resource_reader=reader,
        )

    assert raised.value.diagnostics["purpose"] == "embedded EEG event preview"


def test_resource_scope_keeps_missing_selection_but_only_materializes_scanned_files():
    scanned = "/data/sub-01_task-mi_raw.fif"
    missing = "/data/missing_raw.fif"

    scope = resolve_interpretation_resource_scope(
        _scan(eeg_files=[scanned], label_carriers=[]),
        {"selected_eeg_files": [scanned, missing]},
    )

    assert scope.selected_eeg_files == [scanned, missing]
    assert scope.materializable_eeg_files == [scanned]
    assert scope.paths == [scanned]


def test_duplicate_basename_recipe_selection_is_ambiguous_and_blocks_import():
    saved = "/recipe/old/run_raw.fif"
    scanned = ["/scan/site-a/run_raw.fif", "/scan/site-b/run_raw.fif"]
    scan = _recordings(*scanned, bids={"is_bids": False}, metadata=[])
    choices = {"recipe_id": "recipe-1", "selected_eeg_files": [saved]}
    scope = resolve_interpretation_resource_scope(scan, choices)
    candidate = build_interpretation_candidate(
        candidate_id="candidate-ambiguous",
        scan=scan,
        choices=choices,
    )
    preview = build_interpretation_preview(
        preview_id="preview-ambiguous",
        candidate=candidate,
        scan=scan,
    )

    assert scope.selected_eeg_files == [saved]
    assert scope.materializable_eeg_files == []
    assert any(
        "ambiguous" in reason.lower()
        and "/scan/site-a/run_raw.fif" in reason
        and "/scan/site-b/run_raw.fif" in reason
        for reason in candidate.blocked_reasons
    )
    assert any(
        item["severity"] == "blocked" and item["target_step"] == "Choose EEG Data"
        for item in preview.action_items
    )


def test_duplicate_basename_required_label_carrier_requires_explicit_remap(
    tmp_path: Path,
):
    saved = "/recipe/old/events.tsv"
    first = tmp_path / "site-a" / "events.tsv"
    second = tmp_path / "site-b" / "events.tsv"
    first.parent.mkdir()
    second.parent.mkdir()
    for path in (first, second):
        path.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    scan = _scan(
        source_kind="folder",
        label_carriers=[str(first), str(second)],
        label_carrier_sources={str(first): "auto", str(second): "auto"},
        bids={"is_bids": False},
    )

    candidate = build_interpretation_candidate(
        candidate_id="candidate-label-ambiguous",
        scan=scan,
        choices={
            "recipe_id": "recipe-1",
            "required_label_carriers": [saved],
        },
    )

    assert any(
        "ambiguous" in reason.lower() and str(first) in reason and str(second) in reason
        for reason in candidate.blocked_reasons
    )

    optional = build_interpretation_candidate(
        candidate_id="candidate-optional",
        scan=scan,
        choices={
            "required_label_carriers": [str(second)],
            "excluded_label_carriers": [str(first)],
            "label_carrier_choices": {
                str(first): {"label_field": "other"},
                str(second): {"label_field": "trial_type"},
            },
        },
    )
    assert optional.label_carriers == [str(second)]
    assert optional.label_carrier_plan[0]["selected_label_field"] == "trial_type"
    assert not any("Saved label/event" in reason for reason in optional.blocked_reasons)


def test_resource_scope_includes_referenced_eeglab_external_data(tmp_path: Path):
    set_path = tmp_path / "subject.set"
    fdt_path = tmp_path / "Signal-Case.FDT"
    fdt_path.write_bytes(b"\0" * (2 * 20 * 4))
    write_external_set_header(set_path, fdt_path, points=20, compressed=True)

    scope = resolve_interpretation_resource_scope(
        _scan(eeg_files=[str(set_path)], label_carriers=[]),
    )

    assert scope.materializable_eeg_files == [str(set_path)]
    assert scope.eeg_dependency_files == [str(fdt_path)]
    assert scope.paths == [str(set_path), str(fdt_path)]


def test_resource_scope_includes_all_brainvision_parser_dependencies_without_opening_payloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vhdr_path = tmp_path / "subject.vhdr"
    eeg_path = tmp_path / "subject-data.eeg"
    vmrk_path = tmp_path / "subject-markers.vmrk"
    eeg_path.write_bytes(b"eeg payload must not be opened for dependency discovery")
    vmrk_path.write_text(
        "Brain Vision Data Exchange Marker File, Version 1.0\n",
        encoding="utf-8",
    )
    vhdr_path.write_text(
        "\n".join(
            (
                "Brain Vision Data Exchange Header File Version 1.0",
                "[Common Infos]",
                "Codepage=UTF-8",
                f"DataFile={eeg_path.name}",
                f"MarkerFile={vmrk_path.name}",
            )
        ),
        encoding="utf-8",
    )
    real_open = Path.open
    opened_paths: list[Path] = []

    def _observed_open(path: Path, *args, **kwargs):
        resolved = path.resolve(strict=False)
        opened_paths.append(resolved)
        if resolved in {eeg_path.resolve(), vmrk_path.resolve()}:
            raise AssertionError("dependency discovery must not open EEG payloads")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _observed_open)

    scope = resolve_interpretation_resource_scope(
        _scan(eeg_files=[str(vhdr_path)], label_carriers=[]),
    )

    assert scope.eeg_dependency_files == [str(eeg_path), str(vmrk_path)]
    assert scope.eeg_dependencies_by_file == {
        str(vhdr_path): [str(eeg_path), str(vmrk_path)]
    }
    assert scope.paths == [str(vhdr_path), str(eeg_path), str(vmrk_path)]
    assert opened_paths == [vhdr_path.resolve()]


def _brainvision_run(root: Path, name: str):
    eeg_dir = root / "sub-01" / "eeg"
    eeg_dir.mkdir(parents=True)
    (root / "dataset_description.json").write_text(
        json.dumps({"Name": name, "BIDSVersion": "1.11.0"}), encoding="utf-8"
    )
    vhdr_path = eeg_dir / "sub-01_task-rest_eeg.vhdr"
    eeg_path = eeg_dir / "sub-01_task-rest_eeg.eeg"
    vmrk_path = eeg_dir / "sub-01_task-rest_eeg.vmrk"
    eeg_path.write_bytes(b"signal")
    vmrk_path.write_text("marker", encoding="utf-8")
    vhdr_path.write_text(
        f"[Common Infos]\nDataFile={eeg_path.name}\nMarkerFile={vmrk_path.name}\n",
        encoding="utf-8",
    )
    return vhdr_path, eeg_path, vmrk_path


def test_bids_brainvision_dependency_resolution_uses_index_without_directory_walk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from XBrainLab.backend.load_data.bids_dataset_index import (
        build_bids_dataset_index,
    )

    vhdr_path, eeg_path, vmrk_path = _brainvision_run(tmp_path, "brainvision")
    build_bids_dataset_index(tmp_path)

    def _forbid_rewalk(_path: Path):
        pytest.fail("BrainVision dependency resolver walked an indexed BIDS directory")

    monkeypatch.setattr(Path, "iterdir", _forbid_rewalk)

    scope = resolve_interpretation_resource_scope(
        _scan(eeg_files=[str(vhdr_path)], label_carriers=[]),
    )

    assert scope.eeg_dependency_files == [str(eeg_path), str(vmrk_path)]


def test_nested_bids_brainvision_falls_back_when_parent_index_does_not_own_recording(
    tmp_path: Path,
) -> None:
    from XBrainLab.backend.load_data.bids_dataset_index import (
        build_bids_dataset_index,
    )

    parent_root = tmp_path / "parent-bids"
    nested_root = parent_root / "sourcedata" / "nested-bids"
    vhdr_path, eeg_path, vmrk_path = _brainvision_run(nested_root, "nested")
    (parent_root / "dataset_description.json").write_text(
        '{"Name":"parent","BIDSVersion":"1.11.0"}',
        encoding="utf-8",
    )
    parent_index = build_bids_dataset_index(parent_root)
    assert parent_index.contains_recording(vhdr_path) is False

    scope = resolve_interpretation_resource_scope(
        _scan(eeg_files=[str(vhdr_path)], label_carriers=[]),
    )

    assert scope.eeg_dependency_files == [str(eeg_path), str(vmrk_path)]


def test_candidate_rebinds_changed_brainvision_reference_to_admitted_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vhdr_path, signal, marker = copy_brainvision_recording(tmp_path)
    copied_paths = [str(path) for path in (vhdr_path, signal, marker)]
    stem = vhdr_path.stem
    changed_eeg_path = tmp_path / "changed.eeg"
    changed_eeg_path.write_bytes(signal.read_bytes())
    reader = admitted_reader(copied_paths, monkeypatch)
    vhdr_path.write_text(
        vhdr_path.read_text(encoding="utf-8").replace(
            f"DataFile={stem}.eeg",
            f"DataFile={changed_eeg_path.name}",
        ),
        encoding="utf-8",
    )

    with pytest.raises(PreconditionError) as raised:
        build_interpretation_candidate(
            candidate_id="candidate-brainvision-reference-change",
            scan=_recordings(vhdr_path, bids={"is_bids": False}, metadata=[]),
            choices={"label_carrier": "embedded_events"},
            resource_reader=reader,
        )

    assert raised.value.diagnostics["code"] == "interpretation_resource_not_admitted"
    assert_filesystem_paths_equal(raised.value.diagnostics["owner_path"], vhdr_path)
    assert_filesystem_path_lists_equal(
        raised.value.diagnostics["missing_paths"],
        [changed_eeg_path],
    )


def test_selected_recordings_keep_their_own_metadata_and_edits():
    paths = [
        "/data/sub-01/run_raw.fif",
        "/data/sub-02/run_raw.fif",
        "/data/other_raw.fif",
    ]
    metadata = [_mi_metadata(path, str(index)) for index, path in enumerate(paths)]
    scan = _scan(
        eeg_files=paths,
        metadata=metadata,
        label_carriers=[],
        label_carrier_sources={},
        bids={"is_bids": False},
    )
    narrow = build_interpretation_candidate(
        candidate_id="narrow",
        scan=scan,
        choices={"selected_eeg_files": [paths[0], paths[2]]},
    )
    assert narrow.selected_eeg_files == [paths[0], paths[2]]
    assert [row.file for row in narrow.metadata] == [paths[0], paths[2]]
    edited = build_interpretation_candidate(
        candidate_id="all",
        scan=scan,
        choices={
            "metadata_overrides": {
                paths[0]: {"subject": "edited"},
                "run_raw.fif": {"subject": "ambiguous"},
            }
        },
    )
    assert [row.subject.value for row in edited.metadata] == ["edited", "1", "2"]
    assert edited.metadata[0].subject.recipe_trace == ["metadata_override:subject"]
    assert edited.metadata[0].session == metadata[0].session
    assert metadata[0].subject.value == "0"
    assert not metadata[0].subject.recipe_trace


def test_candidate_only_requires_subject_metadata_confirmation():
    candidate = build_interpretation_candidate(
        candidate_id="candidate-optional-metadata",
        scan=_recordings(
            "/data/signal.fif",
            metadata=[
                FileMetadataResolution(
                    file="/data/signal.fif",
                    subject=_field("subject"),
                    session=_field("session"),
                    task=_field("task"),
                    run=_field("run"),
                )
            ],
        ),
        choices={"skip_labels": True},
    )

    assert candidate.confirmation_items == [
        "Confirm subject metadata for signal.fif.",
    ]


def test_build_interpretation_candidate_resolves_relative_selected_file_to_scan_path(
    tmp_path,
):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    selected_eeg = source_dir / "selected.fif"
    sibling_eeg = source_dir / "sibling.fif"
    selected_eeg.write_bytes(b"selected")
    sibling_eeg.write_bytes(b"sibling")

    candidate = _candidate(
        _recordings(
            str(selected_eeg),
            str(sibling_eeg),
            source_path=str(source_dir),
            metadata=[
                _mi_metadata(str(selected_eeg), "01"),
                _mi_metadata(str(sibling_eeg), "02"),
            ],
        ),
        choices={"selected_eeg_files": ["selected.fif"]},
    )

    assert candidate.blocked_reasons == []
    assert candidate.selected_eeg_files == [str(selected_eeg)]
    assert [Path(item.file).name for item in candidate.metadata] == ["selected.fif"]


@pytest.mark.parametrize("use_basename", [False, True])
def test_build_interpretation_candidate_remaps_saved_selected_eeg_file_choices(
    use_basename,
):
    prefix = "" if use_basename else "/data/"
    candidate = _candidate(
        _scan(
            eeg_files=["/data/renamed_raw.fif"],
            label_carriers=[],
            label_carrier_sources={},
            bids={"is_bids": False, "events_files": []},
            metadata=[
                _mi_metadata("/data/renamed_raw.fif"),
            ],
        ),
        choices={
            "recipe_id": "recipe-1",
            "selected_eeg_files": ["/data/original_raw.fif"],
            "eeg_file_remap": {
                f"{prefix}original_raw.fif": "/data/renamed_raw.fif",
            },
            "label_carrier_remap": {
                f"{prefix}original_events.tsv": "/data/renamed_events.tsv",
            },
            "run_event_mappings": {
                "/data/original_raw.fif": {"T1": "left hand"},
                "/data/original_events.tsv": {"T1": "right hand"},
            },
            "metadata_overrides": {
                "/data/original_raw.fif": {"subject": "S01"},
            },
        },
    )

    assert candidate.blocked_reasons == []
    assert candidate.selected_eeg_files == ["/data/renamed_raw.fif"]
    assert candidate.metadata[0].subject.value == "S01"
    assert candidate.metadata[0].subject.source == "user_override"
    assert "choices:eeg_file_remap" in candidate.recipe_trace
    assert candidate.run_event_mappings == {
        "/data/renamed_raw.fif": {"T1": "left hand"},
        "/data/renamed_events.tsv": {"T1": "right hand"},
    }


def test_build_interpretation_candidate_blocks_required_label_carriers_missing_from_scan(
    tmp_path,
):
    events = tmp_path / "sub-01_task-mi_events.tsv"
    events.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    candidate = _candidate(
        _events_scan(events, label_carrier_sources={str(events): "auto"}),
        choices={
            "recipe_id": "recipe-1",
            "required_label_carriers": [
                str(events),
                "/data/missing_events.tsv",
            ],
        },
    )

    missing_reason = next(
        reason for reason in candidate.blocked_reasons if "missing_events.tsv" in reason
    )
    assert "label/event carrier" in missing_reason
    assert "choices:label_carriers" in candidate.recipe_trace


def test_build_interpretation_candidate_skip_labels_suppresses_external_carriers():
    candidate = _candidate(
        _scan(
            label_carriers=["/data/sub-01_task-mi_events.tsv"],
            metadata=[
                _mi_metadata("/data/sub-01_task-mi_raw.fif", "01"),
            ],
        ),
        choices={
            "skip_labels": True,
            "label_carrier": "embedded_events",
            "event_roles": {"internal_events": "event role candidates"},
            "class_map": {"769": "left hand"},
            "run_event_mappings": {
                "S001R04.edf": {"T1": "left fist", "T2": "right fist"},
            },
            "required_label_carriers": ["/data/missing_events.tsv"],
            "label_carrier_choices": {
                "/data/missing_events.tsv": {
                    "label_field": "trial_type",
                    "anchor": "onset",
                }
            },
        },
    )

    assert candidate.blocked_reasons == []
    assert candidate.label_carriers == []
    assert candidate.label_carrier_plan == []
    assert candidate.event_roles == {}
    assert candidate.class_map == {}
    assert candidate.internal_event_preview == {}
    assert candidate.internal_event_selection == {}
    assert candidate.run_event_mappings == {}
    assert candidate.confirmation_items == []
    assert [
        entry for entry in candidate.recipe_trace if entry.startswith("choices:")
    ] == ["choices:skip_labels"]


@pytest.mark.parametrize("basename", [False, True])
def test_build_interpretation_candidate_remaps_saved_label_carrier_choices(
    tmp_path, basename
):
    original = tmp_path / "original_events.tsv"
    renamed = tmp_path / "renamed_events.tsv"
    renamed.write_text(
        "onset\ttrial_type\n0.0\tleft\n1.0\tright\n",
        encoding="utf-8",
    )
    candidate = _candidate(
        _events_scan(renamed, label_carrier_sources={str(renamed): "auto"}),
        choices={
            "recipe_id": "recipe-1",
            "required_label_carriers": [str(original)],
            "label_carrier_remap": {
                original.name if basename else str(original): str(renamed),
            },
            "label_carrier_choices": {
                str(original): {
                    "label_field": "trial_type",
                    "anchor": "onset",
                    "time_model": "seconds",
                    "granularity": "trial",
                    "role": "class cue labels",
                    "value_decisions": {
                        "left": _class_value_decision("left"),
                        "right": _class_value_decision("right"),
                    },
                }
            },
        },
    )

    assert candidate.blocked_reasons == []
    assert candidate.label_carrier_plan[0]["path"] == str(renamed)
    assert candidate.label_carrier_plan[0]["selected_label_field"] == "trial_type"
    assert candidate.label_carrier_plan[0]["selected_anchor"] == "onset"
    assert candidate.label_carrier_plan[0]["role"] == "class cue labels"
    assert "choices:label_carrier_remap" in candidate.recipe_trace
