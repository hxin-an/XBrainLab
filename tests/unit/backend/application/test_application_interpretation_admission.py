"""Application boundary: interpretation admission behavior."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.application.application_test_support import (
    _recording_service,
    _review_replacement,
    _review_rest_recording,
    _use_test_raw_factory,
    _validated_candidate,
    trial_order_label_choice,
)
from tests.unit.backend.application.interpretation_service_support import (
    _record_preflight_scopes,
    _set_import_ram,
    _warn_for,
)
from tests.unit.backend.application.interpretation_test_support import (
    _service_with_previous_recording,
    _source,
)
from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
    _write_reviewed_epoch_fixture,
)
from tests.unit.backend.load_data.interpretation_fixtures import (
    brainvision_integrity_fixture,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    ChangedState,
    ErrorType,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
    data_interpretation_resources,
)
from XBrainLab.backend.application.data_interpretation_apply import (
    DataInterpretationApplyService,
)
from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
)
from XBrainLab.backend.load_data import (
    content_identity,
)
from XBrainLab.backend.load_data import (
    internal_events as data_interpretation_internal_events,
)


def _mutate_file_same_size(path: Path) -> None:
    with path.open("r+b") as handle:
        first_byte = handle.read(1)
        assert first_byte
        handle.seek(0)
        handle.write(bytes([first_byte[0] ^ 0x01]))


def _prepared_apply_integrity_fixture(
    tmp_path: Path,
    resource_kind: str,
) -> tuple[Path, Path]:
    if resource_kind == "selected_eeg":
        selected = tmp_path / "subject.fif"
        selected.write_bytes(b"selected EEG content")
        return selected, selected
    if resource_kind in {"brainvision_data", "brainvision_markers"}:
        dependency = ".eeg" if resource_kind == "brainvision_data" else ".vmrk"
        return brainvision_integrity_fixture(tmp_path, dependency_suffix=dependency)
    if resource_kind == "eeglab_fdt":
        from scipy.io import savemat

        selected = tmp_path / "subject.set"
        dependency = tmp_path / "subject-data.fdt"
        dependency.write_bytes(b"\0" * (2 * 20 * 4))
        savemat(
            selected,
            {
                "EEG": {
                    "data": dependency.name,
                    "nbchan": 2.0,
                    "pnts": 20.0,
                    "trials": 1.0,
                }
            },
            do_compression=True,
        )
        return selected, dependency
    raise AssertionError(f"Unsupported integrity fixture: {resource_kind}")


def _review_prepared_apply_candidate(
    service: ApplicationService,
    selected_eeg: Path,
    *,
    entrypoint: str,
) -> str:
    choices = {"label_carrier": "embedded_events"}
    if entrypoint == "review":
        reviewed = service.execute(
            ReviewInterpretationCommand(
                source_path=str(selected_eeg),
                choices=choices,
            )
        )
        assert reviewed.ok
        return str(reviewed.diagnostics["candidate"]["candidate_id"])
    assert service.execute(ScanSourceCommand(source_path=str(selected_eeg))).ok
    return _validated_candidate(service, **choices)


def _expect_apply_precondition(service: ApplicationService, candidate_id: str):
    rejected = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )

    assert rejected.failed
    assert rejected.error_type is ErrorType.PRECONDITION
    return rejected


def _recording_reads(service, monkeypatch, *, fail_path=None):
    read = service.dataset._read_recording
    paths = []

    def observe(path):
        paths.append(path)
        if fail_path is not None and path == str(fail_path):
            raise RuntimeError("second recording cannot load")
        return read(path)

    monkeypatch.setattr(service.dataset, "_read_recording", observe)
    return paths


@pytest.fixture
def observed_import(monkeypatch):
    service = ApplicationService()
    try:
        yield service, _recording_reads(service, monkeypatch)
    finally:
        service.close()


@pytest.mark.parametrize(
    "include_second", [False, True], ids=["selected-only", "second-fails"]
)
def test_apply_reads_only_selected_files_and_rolls_back_partial_load(
    tmp_path, include_second, monkeypatch
):
    first = tmp_path / "first_raw.fif"
    second = tmp_path / "second_raw.fif"
    _write_reviewed_epoch_fixture(first)
    _write_reviewed_epoch_fixture(second)
    if include_second:
        service, old_raw = _service_with_previous_recording(tmp_path)
        selected = [first, second]
    else:
        service = ApplicationService()
        selected = [first]
    reads = _recording_reads(service, monkeypatch, fail_path=second)
    candidate = _review_replacement(service, *selected)
    assert not reads
    result = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate, confirmed=True)
    )
    assert reads == [str(path) for path in selected]
    if include_second:
        assert result.failed
        assert result.error_type is ErrorType.RUNTIME
        assert result.diagnostics["state_preserved"] is True
        assert result.state.interpretation.has_applied_interpretation is False
        assert service.study.loaded_data_list == [old_raw]
    else:
        assert result.ok, result.message
        assert [raw.get_filepath() for raw in service.study.loaded_data_list] == reads
        assert result.diagnostics["applied_interpretation"]["loaded_files"] == reads
    service.close()


def _assert_content_rejected(service, candidate_id, old_raw):
    rejected = _expect_apply_precondition(service, candidate_id)
    assert rejected.diagnostics["reason"] == "reviewed_content_or_contract_changed"
    assert service.study.loaded_data_list == [old_raw]
    assert rejected.state.interpretation.has_applied_interpretation is False


def _mutate_after_read(monkeypatch, owner, method, target):
    original = getattr(owner, method)

    def read_then_mutate(*args, **kwargs):
        result = original(*args, **kwargs)
        _mutate_file_same_size(target)
        return result

    monkeypatch.setattr(owner, method, read_then_mutate)


@pytest.mark.parametrize(
    "resource_kind",
    ("selected_eeg", "brainvision_data", "brainvision_markers", "eeglab_fdt"),
)
@pytest.mark.parametrize("entrypoint", ("preview", "review"))
@pytest.mark.parametrize("mutation_phase", ["before_apply", "during_materialization"])
def test_prepared_apply_rejects_reviewed_resource_change(
    tmp_path, monkeypatch, resource_kind, entrypoint, mutation_phase
) -> None:
    selected, mutation_target = _prepared_apply_integrity_fixture(
        tmp_path,
        resource_kind,
    )
    service, old_raw = _service_with_previous_recording(tmp_path)
    load = _use_test_raw_factory(service)
    candidate_id = _review_prepared_apply_candidate(
        service,
        selected,
        entrypoint=entrypoint,
    )

    if mutation_phase == "before_apply":
        _mutate_file_same_size(mutation_target)
    else:
        _mutate_after_read(
            monkeypatch, service.dataset, "_read_recording", mutation_target
        )

    _assert_content_rejected(service, candidate_id, old_raw)
    assert load == [str(selected)]


@pytest.mark.parametrize("mutation_phase", ("before_apply", "during_detached_apply"))
def test_prepared_apply_rejects_label_content_changed_before_or_during_detached_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation_phase: str,
) -> None:
    eeg_path = tmp_path / "subject.fif"
    label_path = tmp_path / "subject_events.csv"
    eeg_path.write_bytes(b"reviewed EEG content")
    label_path.write_text("event_code,label\n1,left\n", encoding="utf-8")
    service, old_raw = _service_with_previous_recording(tmp_path)
    _use_test_raw_factory(service)
    assert service.execute(
        ScanSourceCommand(source_path=str(eeg_path), label_sources=[str(label_path)])
    ).ok
    candidate_id = _validated_candidate(
        service,
        label_carrier_choices={
            str(label_path): {
                "label_field": "label",
                "anchor": "event_code",
                "placement_method": "event_code",
                "role": "class labels",
            }
        },
    )
    if mutation_phase == "before_apply":
        _mutate_file_same_size(label_path)
    else:
        _mutate_after_read(
            monkeypatch,
            DataInterpretationApplyService,
            "apply_label_carriers",
            label_path,
        )
    _assert_content_rejected(service, candidate_id, old_raw)


def _observe_apply_preflight(monkeypatch):
    # Simulate a host where ctime cannot authorize reuse of the review's estimate.
    monkeypatch.setattr(
        data_interpretation_resources, "stat_change_time_is_reliable", lambda: False
    )
    return _record_preflight_scopes(monkeypatch)


def _apply_warning(service, candidate_id, load):
    command = ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    warning = service.execute(command)
    assert warning.failed
    assert warning.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert load == []
    token = warning.diagnostics["resource_preflight"]["confirmation_token"]
    assert token
    return replace(
        command, resource_preflight_confirmed=True, resource_preflight_token=token
    )


@pytest.mark.parametrize(
    "retry", ["unchanged", "blocked", "file_changed", "same_size_rewrite"]
)
def test_prepared_apply_warning_receipt_rechecks_before_materializing(
    tmp_path, monkeypatch, retry, observed_import
):
    eeg = tmp_path / "subject_raw.fif"
    _write_reviewed_epoch_fixture(eeg)
    service, load = observed_import
    candidate_id = _review_prepared_apply_candidate(service, eeg, entrypoint="preview")
    _warn_for(monkeypatch, eeg)
    scopes = _observe_apply_preflight(monkeypatch)
    command = _apply_warning(service, candidate_id, load)

    if retry == "unchanged":
        pending = service.execute(replace(command, resource_preflight_token=None))
        assert pending.failed
        assert pending.error_type is ErrorType.CONFIRMATION_REQUIRED
        assert (
            pending.diagnostics["resource_preflight"]["confirmation_token"]
            == command.resource_preflight_token
        )
        assert load == []
        continued = service.execute(command)
        assert continued.ok
        assert load == [str(eeg)]
        assert continued.diagnostics["resource_preflight"][
            "confirmation_receipt_reused"
        ]
        assert scopes == [(str(eeg),)] * 3
        assert continued.state.raw.count == 1
    else:
        if retry == "blocked":
            _set_import_ram(monkeypatch, 1)
        elif retry == "file_changed":
            eeg.write_bytes(eeg.read_bytes() + b"changed after warning")
        else:
            _mutate_file_same_size(eeg)
        rejected = service.execute(command)
        assert rejected.failed
        assert load == []
        if retry == "blocked":
            assert rejected.error_type is ErrorType.PRECONDITION
        else:
            assert rejected.error_type is ErrorType.CONFIRMATION_REQUIRED
            assert (
                rejected.diagnostics["resource_preflight"]["confirmation_token"]
                != command.resource_preflight_token
            )


def test_prepared_apply_warning_receipt_is_bound_to_exact_candidate_scope(
    tmp_path, monkeypatch, observed_import
):
    first = tmp_path / "first.fif"
    second = tmp_path / "second.fif"
    _write_reviewed_epoch_fixture(first)
    _write_reviewed_epoch_fixture(second)
    service, load = observed_import
    assert service.execute(ScanSourceCommand(source_path=str(tmp_path))).ok

    def preview_recording(recording: Path) -> str:
        return _validated_candidate(
            service, selected_eeg_files=[str(recording)], skip_labels=True
        )

    first_id = preview_recording(first)
    second_candidate_id = preview_recording(second)
    _warn_for(monkeypatch, first)
    _observe_apply_preflight(monkeypatch)
    command = _apply_warning(service, first_id, load)
    rejected = service.execute(replace(command, candidate_id=second_candidate_id))
    assert rejected.failed
    assert rejected.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert rejected.diagnostics["resource_preflight"]["candidate_id"] == (
        second_candidate_id
    )
    assert (
        rejected.diagnostics["resource_preflight"]["confirmation_token"]
        != command.resource_preflight_token
    )
    assert load == []


def _onset_choices(events):
    return {
        str(events): {
            "label_field": "trial_type",
            "anchor": "onset",
            "time_model": "seconds",
            "granularity": "trial",
            "value_decisions": class_value_decisions({"left": "left"}),
        }
    }


def test_prepared_apply_preflight_includes_admitted_external_label_carrier(
    tmp_path, monkeypatch, observed_import
):
    eeg_path = tmp_path / "subject.fif"
    label_path = tmp_path / "subject_events.tsv"
    _write_reviewed_epoch_fixture(eeg_path)
    label_path.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    service, load = observed_import
    assert service.execute(
        ScanSourceCommand(source_path=str(eeg_path), label_sources=[str(label_path)])
    ).ok
    candidate_id = _validated_candidate(
        service, label_carrier_choices=_onset_choices(label_path)
    )
    _set_import_ram(monkeypatch, 1)
    scopes = _observe_apply_preflight(monkeypatch)
    _expect_apply_precondition(service, candidate_id)
    assert scopes == [(str(eeg_path), str(label_path))]
    assert load == []


def test_prepared_apply_uses_the_target_candidates_confirmation_requirement(
    tmp_path: Path,
) -> None:
    service, load = _recording_service()
    confirmation_source, _ = _source(
        tmp_path, "needs-confirmation", "recording_raw.fif"
    )
    events = confirmation_source / "recording_events.tsv"
    events.write_text("onset\ttrial_type\n0.0\tleft\n", encoding="utf-8")
    safe_source, safe_eeg = _source(tmp_path, "safe", "sub-02_task-mi_raw.fif")

    def review(source, expected, **choices):
        assert service.execute(ScanSourceCommand(source_path=str(source))).ok
        preview = service.execute(PreviewInterpretationCommand(choices=choices))
        candidate = preview.diagnostics["candidate"]["candidate_id"]
        validation = service.execute(
            ValidateInterpretationCommand(candidate_id=candidate)
        )
        assert validation.diagnostics["validation_decision"]["decision"] == expected
        return candidate

    needs_confirmation = review(
        confirmation_source,
        "needs_confirmation",
        label_carrier_choices=_onset_choices(events),
    )
    metadata = {"subject": "02", "session": "01", "task": "mi", "run": "1"}
    review(safe_source, "safe", metadata_overrides={safe_eeg.name: metadata})
    rejected = service.execute(
        ApplyInterpretationCommand(candidate_id=needs_confirmation, confirmed=False)
    )

    assert rejected.failed
    assert rejected.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert load == []


def test_prepared_apply_confirmation_cannot_override_sequence_placement_needing_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scipy.io import savemat

    eeg_path = tmp_path / "A01T.gdf"
    label_path = tmp_path / "A01T.mat"
    eeg_path.write_bytes(b"reviewed EEG content")
    savemat(label_path, {"classlabel": [1, 2]})
    monkeypatch.setattr(
        data_interpretation_internal_events,
        "_read_internal_events_for_file",
        lambda _path: {"events": {"768": {"count": 3, "description": "trial"}}},
    )
    service, load = _recording_service()
    assert service.execute(ScanSourceCommand(source_path=str(tmp_path))).ok
    choice = trial_order_label_choice()
    choice["value_decisions"] = class_value_decisions({"1": "left", "2": "right"})
    preview = service.execute(
        PreviewInterpretationCommand(
            choices={"label_carrier_choices": {str(label_path): choice}}
        )
    )
    candidate_id = str(preview.diagnostics["candidate"]["candidate_id"])
    validation = service.execute(
        ValidateInterpretationCommand(candidate_id=candidate_id)
    )

    [carrier] = preview.diagnostics["candidate"]["label_carrier_plan"]
    assert carrier["placement_review"]["status"] == "needs_review"
    assert validation.diagnostics["validation_decision"]["decision"] == "blocked"
    rejected = _expect_apply_precondition(service, candidate_id)
    assert "selected EEG event has no label" in rejected.message
    assert load == []


def test_prepared_apply_blocking_preflight_never_materializes_data(
    tmp_path, monkeypatch, observed_import
):
    eeg_path = tmp_path / "subject.fif"
    _write_reviewed_epoch_fixture(eeg_path)
    service, load = observed_import
    candidate_id = _review_prepared_apply_candidate(
        service,
        eeg_path,
        entrypoint="review",
    )
    _set_import_ram(monkeypatch, 1)
    _observe_apply_preflight(monkeypatch)
    _expect_apply_precondition(service, candidate_id)
    assert load == []
    assert service.study.data_manager.loaded_data_list == []


@pytest.mark.parametrize("changed", [False, True])
def test_apply_safe_review_admission_checks_content(tmp_path, monkeypatch, changed):
    source_dir = tmp_path / "reviewed"
    source_dir.mkdir()
    eeg = source_dir / "subject01_run1.fif"
    payload = b"reviewed EEG identity a"
    eeg.write_bytes(payload)
    service, _ = _recording_service()
    if not changed:
        assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    scopes = _record_preflight_scopes(monkeypatch)

    review = service.execute(
        ReviewInterpretationCommand(
            source_path=str(source_dir),
            choices={"selected_eeg_files": [str(eeg)], "skip_labels": True},
        )
    )
    assert review.ok
    candidate_id = review.diagnostics["candidate"]["candidate_id"]
    assert service.execute(ValidateInterpretationCommand(candidate_id=candidate_id)).ok

    if changed:
        scopes.clear()
        eeg.write_bytes(b"reviewed EEG identity b")
        rejected = _expect_apply_precondition(service, candidate_id)
        assert rejected.diagnostics["reason"] == "reviewed_content_or_contract_changed"
        assert len(scopes) == 1
        assert service.study.data_manager.loaded_data_list == []
        assert rejected.state.interpretation.has_applied_interpretation is False
    else:
        # Count full payload reads during apply, independently of preflight reuse.
        hashed = []
        read_hash = content_identity._stable_stream_sha256

        def observe_hash(path: Path) -> tuple[int, str]:
            result = read_hash(path)
            hashed.append((path, *result))
            return result

        monkeypatch.setattr(content_identity, "_stable_stream_sha256", observe_hash)
        applied = service.execute(
            ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
        )
        assert applied.ok
        assert len(scopes) == (
            1 if data_interpretation_resources.stat_change_time_is_reliable() else 2
        )
        assert hashed == [(eeg, len(payload), hashlib.sha256(payload).hexdigest())]


@pytest.mark.parametrize("verification", ["changed", "unavailable"])
def test_cancelled_command_requires_positive_rollback_evidence(
    tmp_path: Path, monkeypatch, verification: str
) -> None:
    eeg = tmp_path / "selected_raw.fif"
    _write_reviewed_epoch_fixture(eeg)
    service = ApplicationService()
    candidate_id = _review_replacement(service, eeg)
    before_apply = service.get_view_publication()

    def unavailable(**_kwargs):
        raise RuntimeError("verification unavailable")

    def cancel(_prepared):
        if verification == "changed":
            raw = _minimal_raw(tmp_path / "unreverted-cancel.fif")
            service.study.set_loaded_data_list([raw], force_update=True)
        else:
            monkeypatch.setattr(service.state_snapshot, "build", unavailable)
        raise OwnedOperationCancelledError(
            "operation-1", "Committing interpreted dataset"
        )

    monkeypatch.setattr(
        service.interpretation, "commit_prepared_apply_interpretation", cancel
    )
    result = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )
    if verification == "changed":
        assert service.get_state().last_error == result.state.last_error
    service.close()

    assert result.failed
    assert result.diagnostics["state_preserved"] is False
    assert "control_flow_outcome" not in result.diagnostics
    assert result.changed_state != ChangedState()
    assert result.state != before_apply.state
    if verification == "changed":
        assert result.error_type is ErrorType.CANCELLED
        assert result.state.last_error is not None
        assert result.state.last_error.error_type == ErrorType.CANCELLED.value
    else:
        assert result.error_type is ErrorType.INTERNAL
        assert result.changed_state.state_unknown
        assert result.diagnostics["handler_error_type"] == ErrorType.CANCELLED.value
        assert not result.recoverable


def test_failed_replacement_restores_raw_interpretation_and_recipe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, old_eeg = _source(tmp_path, "old_source", "subject01_run1.fif")
    _, new_eeg = _source(tmp_path, "new_source", "subject02_run1.fif")
    recipe_path = tmp_path / "old-recipe.json"
    service, _ = _recording_service()
    manager = service.study.data_manager
    _review_rest_recording(service, old_eeg, "subject01")
    first_apply = service.execute(ApplyInterpretationCommand(confirmed=True))
    saved = service.execute(
        SaveInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )
    assert first_apply.ok is True
    assert saved.ok is True
    old_raw = manager.loaded_data_list[0]
    old_interpretation_id = first_apply.state.interpretation.latest_interpretation_id
    old_recipe_id = saved.state.interpretation.latest_recipe_id

    _review_rest_recording(service, new_eeg, "subject02")
    interpretation = service.interpretation

    def reject_metadata(*args, **kwargs):
        raise RuntimeError("replacement metadata failed")

    monkeypatch.setattr(
        DataInterpretationApplyService,
        "apply_candidate_metadata_to_loaded_data",
        reject_metadata,
    )
    failed = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert failed.failed is True
    assert "replacement metadata failed" in failed.message
    assert manager.loaded_data_list == [old_raw]
    assert failed.state.interpretation.latest_interpretation_id == (
        old_interpretation_id
    )
    assert failed.state.interpretation.latest_recipe_id == old_recipe_id
    assert failed.state.interpretation.recipe_path == str(recipe_path)
    recipe = interpretation.state.checkpoint_session_state().recipe
    assert recipe.recipe_id == old_recipe_id
    assert recipe.label_imports == []
