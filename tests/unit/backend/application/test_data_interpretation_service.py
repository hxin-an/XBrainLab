"""Discovery, preview, and validation state transitions."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.application.discovery_commands import (
    run_discovery,
)
from tests.unit.backend.application.interpretation_service_support import (
    _discovery_payload,
    _payload,
    _reload,
    _scan_payload,
    _scan_recording_with_labels,
    _service,
    _skip_recipe,
)
from tests.unit.backend.load_data.interpretation_fixtures import (
    brainvision_integrity_fixture,
    write_bids_run,
)
from XBrainLab.backend.application import (
    data_interpretation_resources as resources,
)
from XBrainLab.backend.application import (
    data_interpretation_service,
    resource_guard,
)
from XBrainLab.backend.application import (
    data_interpretation_state as state_module,
)
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.errors import (
    PreconditionError,
)
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    PreparedCommandBoundary,
)
from XBrainLab.backend.load_data.bids_dataset_index import BidsDatasetIndex
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
)


def test_discovery_commit_publishes_prepared_state_without_commit_time_copy(
    prepared_discovery,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, prepared = prepared_discovery
    assert service.state.snapshot().has_scan_result is False

    monkeypatch.setattr(
        state_module,
        "deepcopy",
        lambda _value: pytest.fail("commit copied prepared session state"),
    )

    payload = _payload(service.commit_prepared_interpretation_discovery(prepared))

    assert payload["payload_type"] == "scan_result"
    assert service.state.snapshot().has_scan_result is True


@pytest.fixture
def prepared_discovery(tmp_path: Path):
    eeg_path = tmp_path / "sub-01_task-mi_raw.fif"
    eeg_path.write_bytes(b"stable EEG header")
    service = _service()
    plan = service.begin_interpretation_discovery(
        ScanSourceCommand(source_path=str(eeg_path)),
        application_boundary=PreparedCommandBoundary(
            publication_generation=0,
            publication_revision=0,
            state=ApplicationStateSnapshot.empty(),
        ),
    )
    prepared = service.prepare_interpretation_discovery(plan)
    return service, prepared


def test_discovery_prepared_state_is_one_shot_without_second_live_mutation(
    prepared_discovery,
):
    service, prepared = prepared_discovery
    service.commit_prepared_interpretation_discovery(prepared)
    committed = service.state.checkpoint_session_state()

    with pytest.raises(PreconditionError, match="state changed"):
        service.commit_prepared_interpretation_discovery(prepared)

    assert service.state.checkpoint_session_state() == committed


def test_review_detaches_choices_and_published_diagnostics(tmp_path):
    eeg = tmp_path / "subject.bdf"
    eeg.write_bytes(b"stable EEG header")
    service = _service()
    metadata = {"session": "reviewed"}
    command = ReviewInterpretationCommand(
        source_path=str(eeg), choices={"metadata_overrides": {eeg.name: metadata}}
    )
    plan = service.begin_interpretation_discovery(
        command,
        application_boundary=PreparedCommandBoundary(
            0, 0, ApplicationStateSnapshot.empty()
        ),
    )
    metadata["session"] = "changed after admission"
    prepared = service.prepare_interpretation_discovery(plan)
    with pytest.raises(RuntimeError, match="already transferred"):
        service.prepare_interpretation_discovery(plan)

    payload = _payload(service.commit_prepared_interpretation_discovery(prepared))
    assert payload["preview"]["metadata_preview"][0]["session"]["value"] == "reviewed"
    review = service.current_review()
    payload["preview"]["metadata_preview"].clear()
    payload["candidate"]["choices"].clear()
    payload["resource_preflight"].clear()
    assert service.current_review() == review


def test_discovery_commit_validates_cache_payload_before_live_publication(
    prepared_discovery,
):
    service, prepared = prepared_discovery
    malformed = replace(
        prepared,
        safe_preview_admissions=(([], object()),),
    )
    before = service.state.checkpoint_session_state()

    with pytest.raises(TypeError, match="unhashable"):
        service.commit_prepared_interpretation_discovery(malformed)

    assert service.state.checkpoint_session_state() == before


def test_apply_resource_preflight_publishes_scope_estimate_and_finalize_stages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eeg_path = tmp_path / "subject.bdf"
    eeg_path.write_bytes(b"header")
    service = _service()
    _discovery_payload(
        service,
        ReviewInterpretationCommand(
            source_path=str(eeg_path), choices={"skip_labels": True}
        ),
    )
    candidate = service.state.resolve_candidate(None)
    # Force the uncached path even on filesystems with reliable change times.
    monkeypatch.setattr(resources, "stat_change_time_is_reliable", lambda: False)
    stages: list[str] = []
    monkeypatch.setattr(
        data_interpretation_service,
        "owned_work_checkpoint",
        lambda stage, **_kwargs: stages.append(stage),
    )
    preflight, reused = service._resolve_apply_resource_preflight(
        command=ApplyInterpretationCommand(candidate_id=candidate.candidate_id),
        candidate=candidate,
    )

    assert preflight.risk_level is resource_guard.ResourceRiskLevel.SAFE
    assert reused is False
    assert stages == [
        "Binding reviewed import resource scope",
        "Estimating reviewed import resources",
        "Finalizing reviewed import resource preflight",
    ]


def _non_bids_interpretation_source(
    tmp_path: Path,
    source_format: str,
) -> tuple[Path, str]:
    if source_format == "gdf":
        source = tmp_path / "A01T.gdf"
        source.write_bytes(b"GDF header only")
        return source, "file"
    if source_format == "edf":
        source = tmp_path / "S001R04.edf"
        source.write_bytes(b"EDF header only")
        return tmp_path, "folder"
    if source_format == "brainvision":
        source, _dependency = brainvision_integrity_fixture(
            tmp_path,
            dependency_suffix=".eeg",
        )
        return source, "file"
    raise AssertionError(f"Unsupported non-BIDS source format: {source_format}")


def test_resource_admission_deduplicates_cross_host_path_aliases() -> None:
    first_spelling = r"C:\EEG Data\Subject.fif"

    assert resources._deduplicate_resource_paths(
        [
            first_spelling,
            r"c:\eeg data\subject.fif",
            r"C:\EEG Data\labels.tsv",
        ]
    ) == [first_spelling, r"C:\EEG Data\labels.tsv"]


def test_scan_preview_validate_and_clear_are_owned_by_interpretation_service(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "reviewed_source"
    source_dir.mkdir()
    eeg_path = source_dir / "sub-01_task-mi_raw.fif"
    events_path = source_dir / "events.tsv"
    eeg_path.write_bytes(b"not loaded during scan")
    events_path.write_text("onset\ttrial_type\n0.0\tleft\n", encoding="utf-8")
    service = _service()

    scan_payload = _scan_payload(service, source_dir)
    preview_payload = _discovery_payload(
        service,
        PreviewInterpretationCommand(
            choices={
                "label_carrier_choices": {
                    str(events_path): {
                        "label_field": "trial_type",
                        "anchor": "onset",
                        "time_model": "seconds",
                        "granularity": "trial",
                        "value_decisions": class_value_decisions({"left": "left hand"}),
                    },
                },
            },
        ),
    )
    validation_payload = _discovery_payload(service, ValidateInterpretationCommand())
    snapshot = service.snapshot()

    assert scan_payload["payload_type"] == "scan_result"
    assert scan_payload["scan_result"]["eeg_files"] == [str(eeg_path)]
    assert scan_payload["scan_result"]["label_carriers"] == [str(events_path)]
    assert preview_payload["payload_type"] == "interpretation_preview"
    assert preview_payload["preview"]["label_carrier_count"] == 1
    assert validation_payload["payload_type"] == "validation_decision"
    assert validation_payload["validation_decision"]["decision"] == "safe"
    assert validation_payload["validation_decision"]["required_confirmations"] == []
    assert snapshot.has_scan_result is True
    assert snapshot.has_candidate is True
    assert snapshot.has_preview is True
    assert snapshot.has_validation_decision is True
    assert snapshot.pending_confirmation is False
    assert snapshot.class_map == {"left": "left hand"}

    service.clear()

    cleared = service.snapshot()
    assert cleared.has_scan_result is False
    assert cleared.has_candidate is False
    assert cleared.has_preview is False
    assert cleared.has_validation_decision is False


@pytest.mark.parametrize("source_format", ["gdf", "edf", "brainvision"])
def test_non_bids_scan_preview_validate_has_no_bids_root_warning(
    tmp_path: Path,
    source_format: str,
) -> None:
    source_path, source_hint = _non_bids_interpretation_source(
        tmp_path,
        source_format,
    )
    service = _service()

    scan_payload = _discovery_payload(
        service,
        ScanSourceCommand(
            source_path=str(source_path),
            source_hint=source_hint,
        ),
    )
    preview_payload = _discovery_payload(
        service,
        PreviewInterpretationCommand(choices={"skip_labels": True}),
    )
    validation_payload = _discovery_payload(service, ValidateInterpretationCommand())

    missing_bids_root = (
        "dataset_description.json is missing from the selected BIDS root."
    )
    assert missing_bids_root not in scan_payload["scan_result"]["warnings"]
    assert preview_payload["candidate"]["bids"]["root_validation_issue"] == ""
    assert missing_bids_root not in preview_payload["candidate"]["warnings"]
    assert missing_bids_root not in preview_payload["preview"]["warnings"]
    assert (
        missing_bids_root not in validation_payload["validation_decision"]["warnings"]
    )


def test_scan_preview_includes_labels_from_external_folder(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "eeg"
    label_dir = tmp_path / "labels"
    source_dir.mkdir()
    label_dir.mkdir()
    eeg_path = source_dir / "sub-01_task-mi_raw.fif"
    label_path = label_dir / "sub-01_task-mi_events.tsv"
    eeg_path.write_bytes(b"not loaded during scan")
    label_path.write_text("onset\ttrial_type\n0.0\tleft\n", encoding="utf-8")
    service = _service()

    scan_payload = _discovery_payload(
        service,
        ScanSourceCommand(
            source_path=str(source_dir),
            label_sources=[str(label_dir)],
        ),
    )
    preview_payload = _discovery_payload(
        service,
        PreviewInterpretationCommand(
            choices={
                "label_carrier_choices": {
                    str(label_path): {
                        "label_field": "trial_type",
                        "anchor": "onset",
                        "time_model": "seconds",
                        "granularity": "trial",
                    },
                },
            },
        ),
    )
    snapshot = service.snapshot()

    assert scan_payload["scan_result"]["label_sources"] == [str(label_dir.resolve())]
    assert scan_payload["scan_result"]["label_carriers"] == [str(label_path.resolve())]
    assert preview_payload["candidate"]["label_sources"] == [str(label_dir.resolve())]
    assert preview_payload["preview"]["label_carrier_count"] == 1
    assert preview_payload["preview"]["label_carrier_preview"][0]["source_kind"] == (
        "user_added"
    )
    assert snapshot.label_sources == [str(label_dir.resolve())]
    assert snapshot.action_items


def test_review_explicit_file_selection_does_not_scan_unselected_subfolders(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "source"
    label_dir = source_dir / "label"
    unrelated_dir = source_dir / "multiformat"
    label_dir.mkdir(parents=True)
    unrelated_dir.mkdir()
    selected_eeg_files = [
        source_dir / "A01T.fif",
        source_dir / "A02T.fif",
        source_dir / "A03T.fif",
    ]
    for eeg_path in selected_eeg_files:
        eeg_path.write_bytes(b"header only")
        (label_dir / f"{eeg_path.stem}.csv").write_text(
            "label\n1\n",
            encoding="utf-8",
        )
    unrelated_eeg = unrelated_dir / "A01T-mini-real.edf"
    unrelated_eeg.write_bytes(b"not part of the explicit file selection")
    (label_dir / "unrelated.csv").write_text("label\n2\n", encoding="utf-8")
    service = _service()

    payload = _discovery_payload(
        service,
        ReviewInterpretationCommand(
            source_path=str(source_dir),
            source_hint="file",
            choices={
                "selected_eeg_files": [
                    str(path.resolve()) for path in selected_eeg_files
                ],
            },
        ),
    )

    expected_eeg_files = [str(path.resolve()) for path in selected_eeg_files]
    expected_label_files = [
        str((label_dir / f"{path.stem}.csv").resolve()) for path in selected_eeg_files
    ]
    assert payload["scan_result"]["source_kind"] == "file"
    assert payload["scan_result"]["eeg_files"] == expected_eeg_files
    assert payload["scan_result"]["label_carriers"] == expected_label_files
    assert payload["candidate"]["selected_eeg_files"] == expected_eeg_files
    assert payload["resource_preflight"]["eeg_path_count"] == 3
    assert str(unrelated_eeg.resolve()) not in payload["scan_result"]["eeg_files"]


def test_folder_preview_materializes_only_the_selected_admitted_eeg_scope(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "source"
    nested_dir = source_dir / "other-format"
    nested_dir.mkdir(parents=True)
    selected_eeg = source_dir / "selected.fif"
    unrelated_eeg = nested_dir / "unrelated.edf"
    selected_eeg.write_bytes(b"selected header")
    unrelated_eeg.write_bytes(b"unselected header")
    service = _service()

    run_discovery(
        service,
        ScanSourceCommand(
            source_path=str(source_dir),
            source_hint="folder",
        ),
    )
    payload = _discovery_payload(
        service,
        PreviewInterpretationCommand(
            choices={
                "selected_eeg_files": [str(selected_eeg.resolve())],
                "label_carrier": "embedded_events",
            },
        ),
    )

    assert payload["candidate"]["selected_eeg_files"] == [
        str(selected_eeg.resolve()),
    ]
    capability_paths = {
        item["path"] for item in payload["candidate"]["format_capabilities"]
    }
    assert str(unrelated_eeg.resolve()) not in capability_paths


def test_current_review_returns_exact_serialized_review_without_rescanning(
    tmp_path: Path,
) -> None:
    eeg_path = tmp_path / "subject.fif"
    eeg_path.write_bytes(b"header only")
    service = _service()
    payload = _discovery_payload(
        service,
        ReviewInterpretationCommand(
            source_path=str(eeg_path),
            choices={"metadata_overrides": {str(eeg_path): {"subject": "01"}}},
        ),
    )

    review = service.current_review()

    assert review["source_path"] == str(eeg_path.resolve())
    assert review["source_hint"] == "auto"
    assert review["label_sources"] == []
    assert review["choices"] == payload["candidate"]["choices"]
    assert review["scan_result"] == payload["scan_result"]
    assert review["candidate"] == payload["candidate"]
    assert review["preview"] == payload["preview"]
    assert review["validation_decision"] == payload["validation_decision"]


def test_first_bids_preview_checks_the_cached_directory_snapshot_once(
    tmp_path, monkeypatch
):
    for run in (1, 2, 3):
        write_bids_run(tmp_path, run=run, event_rows=[("0.1", "0.1", "left")])
    service = _service()
    scan = ScanSourceCommand(source_path=str(tmp_path), source_hint="bids")
    run_discovery(service, scan)
    checks = []
    verify = BidsDatasetIndex.is_current

    def observe(index, **kwargs):
        checks.append(index)
        return verify(index, **kwargs)

    monkeypatch.setattr(BidsDatasetIndex, "is_current", observe)
    preview = _discovery_payload(service, PreviewInterpretationCommand())
    assert preview["resource_preflight"]["admission_cache_reused"] is True
    assert len(checks) == 1

    # An additional run must still invalidate the candidate at validation.
    write_bids_run(tmp_path, run=4, event_rows=[("0.2", "0.1", "right")])
    result = _discovery_payload(service, ValidateInterpretationCommand())
    assert any(
        "structure changed" in reason
        for reason in result["validation_decision"]["blocked_reasons"]
    )


def test_preview_and_validation_exclude_unneeded_review_payloads(tmp_path, monkeypatch):
    service = _service()
    _reload(service, _skip_recipe(tmp_path))
    previous = service.state.resolve_candidate(None)
    before = previous.to_dict()

    def unexpected_copy(*_args):
        pytest.fail("copied a review payload not used by this command")

    monkeypatch.setattr(
        state_module.InterpretationPreview,
        "__deepcopy__",
        unexpected_copy,
        raising=False,
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            InterpretationCandidate, "__deepcopy__", unexpected_copy, raising=False
        )
        run_discovery(
            service, PreviewInterpretationCommand(choices={"skip_labels": True})
        )
    current = service.state.resolve_candidate(None)
    assert current.candidate_id != previous.candidate_id
    result = _discovery_payload(service, ValidateInterpretationCommand())
    assert result["validation_decision"]["candidate_id"] == current.candidate_id
    assert service.state.resolve_candidate(previous.candidate_id).to_dict() == before


def test_new_scan_avoids_copying_history_but_keeps_old_candidate_addressable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service()
    _reload(service, _skip_recipe(tmp_path))
    previous = service.state.resolve_candidate(None)
    review = service.current_review()
    run_discovery(
        service, ScanSourceCommand(source_path=previous.source_path, catalog_only=True)
    )
    assert service.current_review() == review

    def unexpected_copy(*_args):
        pytest.fail("new scan copied a previous review")

    with monkeypatch.context() as patch:
        patch.setattr(
            InterpretationCandidate, "__deepcopy__", unexpected_copy, raising=False
        )
        run_discovery(service, ScanSourceCommand(source_path=previous.source_path))

    assert service.state.resolve_candidate(previous.candidate_id) == previous
    run_discovery(
        service, ValidateInterpretationCommand(candidate_id=previous.candidate_id)
    )
    assert service.state.resolve_validation_decision(previous.candidate_id) is not None
    with pytest.raises(PreconditionError, match="No Data Import review"):
        service.current_review()


def test_validate_blocks_when_label_content_changes_after_preview(
    tmp_path: Path,
) -> None:
    eeg_path = tmp_path / "subject.fif"
    label_path = tmp_path / "subject_labels.csv"
    eeg_path.write_bytes(b"reviewed EEG scope")
    label_path.write_text("event_code,label\n1,left\n", encoding="utf-8")
    service = _scan_recording_with_labels(eeg_path, label_path)
    run_discovery(
        service,
        PreviewInterpretationCommand(
            choices={
                "label_carrier_choices": {
                    str(label_path): {
                        "label_field": "label",
                        "anchor": "event_code",
                        "placement_method": "event_code",
                        "role": "class labels",
                    }
                }
            }
        ),
    )
    label_path.write_text("event_code,label\n1,foot\n", encoding="utf-8")

    payload = _discovery_payload(service, ValidateInterpretationCommand())

    decision = payload["validation_decision"]
    assert decision["decision"] == "blocked"
    assert any("changed after preview" in item for item in decision["blocked_reasons"])
    assert any(
        item["severity"] == "blocked"
        and item["target_step"] == "Load Labels"
        and "Preview and review" in item["next_action"]
        for item in decision["action_items"]
    )
