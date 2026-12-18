"""Real dataset transitions, downstream readiness and training through ApplicationService."""

from __future__ import annotations

from threading import Event, Thread
from typing import Any

import pytest

from tests.integration.backend.interpretation_inputs import (
    _apply_synthetic_internal_event_interpretation,
    _normalize,
)
from tests.integration.backend.training_inputs import (
    EXPECTED_SYNTHETIC_SPLIT_25_25_SUMMARY,
    one_epoch,
    write_synthetic_raw_fif,
)
from tests.integration.data_interpretation_support import (
    execute_ok,
    import_recording_through_interpretation,
    save_trial_split,
)
from XBrainLab.backend.application import (
    ApplyInterpretationCommand,
    ApplyMontageCommand,
    ApplySmartParseCommand,
    CommandName,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    DatasetSplitContextRequest,
    ErrorType,
    EvaluateCommand,
    PreviewInterpretationCommand,
    QueryStateCommand,
    ReloadInterpretationRecipeCommand,
    RemoveFilesCommand,
    ResetPreprocessCommand,
    ResetSessionCommand,
    ReviewInterpretationCommand,
    SaliencyCommand,
    SaveDatasetSplitCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    TrainCommand,
    UpdateMetadataCommand,
    ValidateInterpretationCommand,
    VisualizeCommand,
)
from XBrainLab.backend.training.trainer import Trainer

EXPECTED_SYNTHETIC_SPLIT_20_20_SUMMARY = {
    "count": 1,
    "train_count": 8,
    "val_count": 2,
    "test_count": 2,
    "audit": {
        "ok": True,
        "dataset_count": 1,
        "issues": [],
        "truncated_issue_count": 0,
    },
}


def _motor_epochs(*, t_max: float) -> CreateEpochCommand:
    return CreateEpochCommand(t_min=0.0, t_max=t_max, event_ids=["left", "right"])


def _individual_trial_split() -> SaveDatasetSplitCommand:
    return SaveDatasetSplitCommand(
        test_ratio=0.25,
        val_ratio=0.25,
        split_strategy="trial",
        training_mode="individual",
    )


def test_invalid_import_preserves_existing_real_raw_data(tmp_path, service):
    fif_path = write_synthetic_raw_fif(tmp_path)
    imported = import_recording_through_interpretation(service, fif_path)
    raw_before = imported.state.raw
    invalid_path = tmp_path / "not-an-eeg-recording.txt"
    invalid_path.write_text("not an EEG recording", encoding="utf-8")

    review = service.execute(
        ReviewInterpretationCommand(
            source_path=str(invalid_path),
            source_hint="file",
        )
    )
    result = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert review.ok is True
    assert result.failed is True
    assert result.state.raw == raw_before
    assert result.state.raw.count == 1
    assert result.state.raw.metadata[0]["file"] == fif_path.name


def test_remove_files_removes_the_exact_real_raw_row(tmp_path, service):
    first_path = write_synthetic_raw_fif(tmp_path)
    second_path = tmp_path / "second_synthetic_raw.fif"
    second_path.write_bytes(first_path.read_bytes())

    scan = service.execute(ScanSourceCommand(source_path=str(tmp_path)))
    preview = service.execute(
        PreviewInterpretationCommand(
            choices={
                "selected_eeg_files": [str(first_path), str(second_path)],
                "skip_labels": True,
            }
        )
    )
    validated = service.execute(ValidateInterpretationCommand())
    loaded = service.execute(ApplyInterpretationCommand(confirmed=True))
    removed = service.execute(RemoveFilesCommand(indices=[0]))

    assert scan.ok is True
    assert preview.ok is True
    assert validated.ok is True
    assert loaded.ok is True
    assert loaded.state.raw.count == 2
    assert removed.ok is True
    assert removed.diagnostics["success_count"] == 1
    assert removed.state.raw.count == 1
    assert removed.state.raw.metadata == [
        {
            "index": "0",
            "file": second_path.name,
            "subject": "0",
            "session": "0",
        }
    ]


def test_update_metadata_persists_exact_subject_and_session_for_real_raw(
    tmp_path, service
):
    fif_path = write_synthetic_raw_fif(tmp_path)
    import_recording_through_interpretation(service, fif_path)

    updated = service.execute(
        UpdateMetadataCommand(index=0, subject="Sub001", session="Ses01")
    )

    assert updated.ok is True
    assert updated.diagnostics["success_count"] == 1
    assert updated.state.raw.metadata == [
        {
            "index": "0",
            "file": fif_path.name,
            "subject": "Sub001",
            "session": "Ses01",
        }
    ]


def test_reset_session_clears_real_raw_data_and_downstream_state(tmp_path, service):
    fif_path = write_synthetic_raw_fif(tmp_path)
    imported = import_recording_through_interpretation(service, fif_path)
    assert imported.state.raw.loaded is True
    assert imported.state.preprocessed.available is True

    reset = service.execute(ResetSessionCommand(confirmed=True))

    assert reset.ok is True
    assert reset.state.raw.loaded is False
    assert reset.state.raw.count == 0
    assert reset.state.preprocessed.available is False
    assert reset.state.epoch.available is False
    assert reset.state.dataset.available is False
    assert reset.state.training.has_model is False


def test_apply_smart_parse_persists_exact_metadata_for_real_raw(tmp_path, service):
    fif_path = write_synthetic_raw_fif(tmp_path)
    import_recording_through_interpretation(service, fif_path)

    parsed = service.execute(
        ApplySmartParseCommand(
            results={str(fif_path.resolve()): ("Sub002", "Ses02")},
        )
    )

    assert parsed.ok is True
    assert parsed.diagnostics["success_count"] == 1
    assert parsed.state.raw.metadata == [
        {
            "index": "0",
            "file": fif_path.name,
            "subject": "Sub002",
            "session": "Ses02",
        }
    ]


def test_application_service_load_epoch_saved_split_workflow(tmp_path, service):
    fif_path = write_synthetic_raw_fif(tmp_path)

    load_result = _apply_synthetic_internal_event_interpretation(service, fif_path)

    assert load_result.ok is True
    assert load_result.diagnostics["success_count"] == 1
    assert load_result.changed_state.raw_changed is True
    assert load_result.changed_state.preprocessed_changed is True
    assert load_result.state.raw.loaded is True
    assert load_result.state.preprocessed.available is True
    assert service.get_capabilities().get(CommandName.CREATE_EPOCH).available is True

    preprocess_result = service.execute(_normalize())
    assert preprocess_result.ok is True
    assert preprocess_result.changed_state.preprocessed_changed is True

    epoch_result = service.execute(_motor_epochs(t_max=1.3))

    assert epoch_result.ok is True
    assert epoch_result.changed_state.epoch_changed is True
    assert epoch_result.state.epoch.available is True
    assert epoch_result.state.epoch.epoch_count == 12
    assert epoch_result.state.dataset.available is False
    policy_after_epoch = service.get_capabilities()
    assert policy_after_epoch.get(CommandName.APPLY_INTERPRETATION).available is False
    assert policy_after_epoch.get(CommandName.CREATE_EPOCH).available is False
    assert (
        "Reset the session"
        in policy_after_epoch.get(
            CommandName.CREATE_EPOCH,
        ).reasons[0]
    )
    assert (
        policy_after_epoch.get(CommandName.RESET_SESSION).confirmation_required is True
    )

    dataset_result = service.execute(_individual_trial_split())

    assert dataset_result.ok is True
    assert dataset_result.changed_state.datasets_changed is True
    assert dataset_result.diagnostics["materialized"] is False
    assert dataset_result.state.dataset.available is False
    assert dataset_result.state.dataset.count == 0
    assert dataset_result.state.dataset.generator_exists is False
    assert dataset_result.state.dataset.split_spec_saved is True
    assert dataset_result.state.dataset.split_materialized is False
    assert dataset_result.state.dataset.split_lifecycle.value == "saved"
    assert dataset_result.state.dataset.active_split_summary == {}
    assert service.get_capabilities().get(CommandName.TRAIN).available is False

    model_result = service.execute(ConfigureTrainingCommand(model_name="EEGNet"))
    assert model_result.ok is True
    assert model_result.changed_state.training_changed is True
    assert model_result.state.training.has_model is True
    assert service.get_capabilities().get(CommandName.TRAIN).available is False

    training_result = service.execute(one_epoch(tmp_path / "training-output"))
    assert training_result.ok is True
    assert training_result.state.training.has_training_option is True
    assert service.get_capabilities().get(CommandName.TRAIN).available is True

    evaluate_result = service.execute(EvaluateCommand())
    visualize_result = service.execute(VisualizeCommand())
    saliency_result = service.execute(SaliencyCommand())
    query_result = service.execute(QueryStateCommand(query="data_summary"))

    assert evaluate_result.failed is True
    assert visualize_result.ok is True
    assert visualize_result.diagnostics["payload_type"] == "visualization_summary"
    assert saliency_result.ok is True
    assert saliency_result.diagnostics["payload_type"] == "saliency_summary"
    assert query_result.ok is True
    assert query_result.diagnostics["count"] == 1
    prior_error = query_result.state.last_error
    assert evaluate_result.state.last_error is None
    assert evaluate_result.changed_state.error_changed is False
    assert prior_error is None

    reset_preprocess_without_confirmation = service.execute(ResetPreprocessCommand())
    assert reset_preprocess_without_confirmation.failed is True
    assert reset_preprocess_without_confirmation.error_type is (
        ErrorType.CONFIRMATION_REQUIRED
    )
    assert reset_preprocess_without_confirmation.state.last_error == prior_error

    reset_without_confirmation = service.execute(ResetSessionCommand())
    assert reset_without_confirmation.failed is True
    assert reset_without_confirmation.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert reset_without_confirmation.state.last_error == prior_error

    reset_result = service.execute(ResetSessionCommand(confirmed=True))
    assert reset_result.ok is True
    assert reset_result.state.raw.loaded is False
    assert reset_result.state.preprocessed.available is False
    assert reset_result.state.epoch.available is False
    assert reset_result.state.dataset.available is False
    assert reset_result.state.training.has_model is False
    assert reset_result.state.training.has_training_option is False
    assert reset_result.state.training.has_trainer is False
    assert reset_result.state.last_error is None
    assert reset_result.changed_state.error_changed is False
    assert service.get_capabilities().get(CommandName.SCAN_SOURCE).available is True


def test_reviewed_multiclass_epoch_unlocks_deferred_dataset_split(
    tmp_path,
    service,
) -> None:
    fif_path = write_synthetic_raw_fif(tmp_path)

    apply_result = _apply_synthetic_internal_event_interpretation(service, fif_path)

    assert apply_result.ok is True
    assert apply_result.state.interpretation.class_map == {
        "1": "left",
        "2": "right",
    }
    assert apply_result.state.interpretation.epoch_handoff["supervised_ready"] is True
    assert apply_result.state.interpretation.epoch_handoff["supervised_blockers"] == []
    recipe_result = service.execute(
        SaveInterpretationRecipeCommand(
            recipe_path=str(tmp_path / "load-only-recipe.json"),
        ),
    )
    assert recipe_result.ok is True
    assert apply_result.state.raw.loaded is True
    assert {
        "epoch",
        "epoch_handoff",
        "epoch_settings",
        "epoch_window",
        "baseline",
    }.isdisjoint(recipe_result.diagnostics["recipe"])
    blocked_before_epoch = service.get_capabilities().get(
        CommandName.CONFIGURE_DATASET_SPLIT
    )
    assert blocked_before_epoch.enabled is False
    assert (
        "Create EEG epochs before building the training dataset."
        in blocked_before_epoch.reasons
    )

    preprocess_result = service.execute(_normalize())
    epoch_result = service.execute(_motor_epochs(t_max=1.3))

    assert preprocess_result.ok is True
    assert epoch_result.ok is True
    assert epoch_result.state.pipeline_stage == "epoch_ready"
    assert epoch_result.state.epoch.epoch_count == 12
    assert epoch_result.state.epoch.event_names == ["left", "right"]
    assert epoch_result.state.epoch.event_ids == {"left": 0, "right": 1}
    dataset_capability = service.get_capabilities().get(
        CommandName.CONFIGURE_DATASET_SPLIT
    )
    assert dataset_capability.enabled is True
    assert dataset_capability.reasons == []

    dataset_result = service.execute(_individual_trial_split())

    assert dataset_result.ok is True
    assert dataset_result.state.dataset.available is False
    assert dataset_result.state.dataset.split_spec_saved is True
    assert dataset_result.state.dataset.split_materialized is False


def test_montage_preserves_real_epoch_channels_and_locks_replacement_afterward(
    tmp_path,
    service,
):
    fif_path = write_synthetic_raw_fif(tmp_path)

    _apply_synthetic_internal_event_interpretation(service, fif_path)
    assert service.execute(_motor_epochs(t_max=1.3)).ok is True
    split_context = service.get_dataset_split_context(
        DatasetSplitContextRequest(
            publication_generation=service.get_view_publication().generation,
        ),
    )
    assert split_context.context.epoch_available is True
    assert split_context.context.trial_count == 12

    montage_result = service.execute(
        ApplyMontageCommand(
            channels=["EEG2", "EEG0", "EEG3", "EEG1"],
            positions=[
                (0.0, 0.04, 0.08),
                (-0.04, 0.0, 0.08),
                (0.04, 0.0, 0.04),
                (0.0, -0.04, 0.12),
            ],
            montage_name="integration-order",
        )
    )

    assert montage_result.ok is True
    assert montage_result.state.epoch.channel_names == ["EEG0", "EEG1", "EEG2", "EEG3"]
    assert montage_result.state.visualization.montage_positions == [
        [-0.04, 0.0, 0.08],
        [0.0, -0.04, 0.12],
        [0.0, 0.04, 0.08],
        [0.04, 0.0, 0.04],
    ]
    generated = service.execute(_individual_trial_split())
    assert generated.ok is True
    assert generated.state.dataset.split_materialized is False
    assert service.execute(
        one_epoch(tmp_path / "montage-lock-training-output", model_name="EEGNet")
    ).ok
    trained = service.execute(TrainCommand(confirmed=True, interactive=False))
    assert trained.ok is True
    assert trained.diagnostics["split_preparation"]["materialized"] is True
    blocked = service.execute(
        ApplyMontageCommand(
            channels=["EEG0", "EEG2", "EEG1", "EEG3"],
            positions=[
                (-0.03, 0.0, 0.08),
                (0.0, 0.04, 0.08),
                (0.0, -0.04, 0.12),
                (0.04, 0.0, 0.04),
            ],
            montage_name="too-late",
        )
    )

    assert blocked.failed is True
    assert "Clear training" in blocked.message
    assert blocked.state.epoch.channel_names == ["EEG0", "EEG1", "EEG2", "EEG3"]
    assert blocked.state.visualization.montage_positions == [
        [-0.04, 0.0, 0.08],
        [0.0, -0.04, 0.12],
        [0.0, 0.04, 0.08],
        [0.04, 0.0, 0.04],
    ]
    assert blocked.state.dataset == trained.state.dataset


def test_application_service_accepts_dialog_split_specification_and_updates_readiness(
    tmp_path,
    service,
):
    fif_path = write_synthetic_raw_fif(tmp_path)

    _apply_synthetic_internal_event_interpretation(service, fif_path)
    execute_ok(service, _normalize(), _motor_epochs(t_max=1.3))

    dialog_like_config = {
        "train_type": "Full Data",
        "is_cross_validation": False,
        "val_splitters": [
            {"split_type": "By Trial", "split_unit": "Ratio", "value": "0.2"},
        ],
        "test_splitters": [
            {"split_type": "By Trial", "split_unit": "Ratio", "value": "0.2"},
        ],
    }
    context_result = service.get_dataset_split_context(
        DatasetSplitContextRequest(
            publication_generation=service.get_view_publication().generation,
        ),
    )

    assert context_result.context.epoch_available is True
    assert context_result.context.trial_count == 12
    dataset_result = service.execute(
        SaveDatasetSplitCommand(split_config=dialog_like_config),
    )

    assert dataset_result.ok is True
    assert dataset_result.diagnostics["materialized"] is False
    assert dataset_result.state.dataset.available is False
    assert dataset_result.state.dataset.count == 0
    assert dataset_result.state.dataset.split_spec_saved is True
    assert dataset_result.state.dataset.split_materialized is False
    assert dataset_result.state.dataset.active_split_summary == {}

    assert service.execute(ConfigureTrainingCommand(model_name="EEGNet")).ok is True
    execute_ok(service, one_epoch(tmp_path / "training-output"))
    assert service.get_capabilities().get(CommandName.TRAIN).available is True


def test_dataset_replacement_rejects_invalid_split_then_can_commit(tmp_path, service):
    fif_path = write_synthetic_raw_fif(tmp_path)

    _apply_synthetic_internal_event_interpretation(service, fif_path)
    execute_ok(service, _normalize(), _motor_epochs(t_max=1.3))
    initial = service.execute(_individual_trial_split())
    assert initial.ok is True
    assert service.execute(
        one_epoch(tmp_path / "replacement-training-output", model_name="EEGNet")
    ).ok
    initial_train = service.execute(TrainCommand(confirmed=True, interactive=False))
    assert initial_train.ok is True
    assert initial_train.diagnostics["split_preparation"]["materialized"] is True
    before_replacement = service.get_state()
    old_summary = before_replacement.dataset.active_split_summary
    assert old_summary == EXPECTED_SYNTHETIC_SPLIT_25_25_SUMMARY

    invalid_specification = service.execute(
        SaveDatasetSplitCommand(
            split_config={
                "train_type": "Full Data",
                "is_cross_validation": False,
                "val_splitters": [],
                "test_splitters": [],
            },
        ),
    )

    assert invalid_specification.failed is True
    assert invalid_specification.error_type is ErrorType.VALIDATION
    assert invalid_specification.recoverable is True
    assert "requires exactly one supported test rule" in invalid_specification.message
    assert invalid_specification.state.dataset.split_spec_saved is True
    assert invalid_specification.state.dataset.split_materialized is True
    assert invalid_specification.state.dataset.active_split_summary == old_summary
    assert invalid_specification.state.active_dataset == (
        before_replacement.active_dataset
    )
    assert invalid_specification.state.active_training == (
        before_replacement.active_training
    )
    committed_specification = save_trial_split(service)

    assert committed_specification.state.dataset.split_materialized is False
    assert committed_specification.state.dataset.active_split_summary == old_summary

    committed_replacement = service.execute(
        TrainCommand(confirmed=True, interactive=False)
    )

    assert committed_replacement.ok is True
    assert (
        committed_replacement.diagnostics["split_preparation"]["materialized"] is True
    )
    assert (
        committed_replacement.diagnostics["split_preparation"]["trainer_retired"]
        is True
    )
    assert committed_replacement.state.dataset.active_split_summary == (
        EXPECTED_SYNTHETIC_SPLIT_20_20_SUMMARY
    )
    assert committed_replacement.state.dataset.generator_exists is True
    assert committed_replacement.state.training.has_trainer is True


def test_dataset_replacement_fences_plan_generation_across_real_publication(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    service,
) -> None:
    fif_path = write_synthetic_raw_fif(tmp_path)

    _apply_synthetic_internal_event_interpretation(service, fif_path)
    execute_ok(
        service,
        _normalize(),
        _motor_epochs(t_max=1.3),
        _individual_trial_split(),
        ConfigureTrainingCommand(model_name="EEGNet"),
        one_epoch(tmp_path / "atomic-replacement-output"),
    )
    replacement_specification = save_trial_split(service)
    assert replacement_specification.state.dataset.split_materialized is False

    manager = service.study.training_manager
    trainer = Trainer([])
    manager.trainer = trainer
    original_set_datasets = service.study.data_manager.set_datasets
    original_clean = trainer.clean
    publication_visible = Event()
    release_publication = Event()
    clean_started = Event()
    release_clean = Event()
    publication_owned: list[bool] = []
    published_datasets: list[Any] = []

    def block_after_publication(
        datasets: list[Any],
        force_update: bool = False,
    ) -> None:
        original_set_datasets(datasets, force_update=force_update)
        published_datasets[:] = datasets
        publication_owned.append(manager._training_operation_owner is not None)
        publication_visible.set()
        assert release_publication.wait(timeout=2.0)

    def hold_trainer_cleanup(*, force_update: bool = False) -> None:
        clean_started.set()
        assert release_clean.wait(timeout=2.0)
        original_clean(force_update=force_update)

    monkeypatch.setattr(
        service.study.data_manager,
        "set_datasets",
        block_after_publication,
    )
    monkeypatch.setattr(trainer, "clean", hold_trainer_cleanup)
    command_results: list[Any] = []
    command_errors: list[BaseException] = []
    contender_errors: list[BaseException] = []
    contender_started = Event()

    def train_with_replacement() -> None:
        try:
            command_results.append(
                service.execute(
                    TrainCommand(confirmed=True, interactive=False),
                ),
            )
        except BaseException as exc:
            command_errors.append(exc)

    def generate_competing_plan() -> None:
        contender_started.set()
        try:
            manager.generate_plan(
                list(published_datasets),
                append=True,
            )
        except BaseException as exc:
            contender_errors.append(exc)

    replacement = Thread(target=train_with_replacement, daemon=True)
    contender = Thread(target=generate_competing_plan, daemon=True)
    replacement.start()
    try:
        assert publication_visible.wait(timeout=2.0)
        contender.start()
        assert contender_started.wait(timeout=1.0)
        contender.join(timeout=0.05)
        assert contender.is_alive()
    finally:
        release_publication.set()
        try:
            assert clean_started.wait(timeout=2.0)
            contender.join(timeout=1.0)
        finally:
            release_clean.set()

    replacement.join(timeout=2.0)
    contender.join(timeout=2.0)

    assert not replacement.is_alive()
    assert not contender.is_alive()
    assert command_errors == []
    assert len(command_results) == 1
    assert command_results[0].ok is True
    assert command_results[0].diagnostics["split_preparation"]["materialized"] is True
    assert publication_owned == [True]
    assert len(contender_errors) == 1
    assert isinstance(contender_errors[0], RuntimeError)
    assert "Another training lifecycle operation" in str(contender_errors[0])
    assert manager.trainer is not trainer


def test_data_interpretation_to_deferred_split_workflow_is_non_mocked(
    tmp_path, service_factory
):
    service = service_factory()
    fif_path = write_synthetic_raw_fif(tmp_path)
    recipe_path = tmp_path / "synthetic_import_recipe.json"

    scan_result = service.execute(ScanSourceCommand(source_path=str(fif_path)))
    recipe_choices = {
        "metadata_overrides": {
            fif_path.name: {
                "subject": "S01",
                "task": "motor-imagery",
            }
        },
        "internal_event_selection": {
            "label_event_codes": ["left", "right"],
            "class_map": {"left": "left", "right": "right"},
        },
        "label_carrier": "embedded_events",
        "event_roles": {"internal_events": "class cue"},
        "class_map": {"1": "left", "2": "right"},
    }
    preview_result = service.execute(
        PreviewInterpretationCommand(choices=recipe_choices),
    )
    validation_result = service.execute(ValidateInterpretationCommand())

    assert scan_result.ok is True
    assert scan_result.diagnostics["payload_type"] == "scan_result"
    assert preview_result.ok is True
    assert preview_result.diagnostics["payload_type"] == "interpretation_preview"
    assert validation_result.ok is True
    assert validation_result.state.interpretation.validation_decision == (
        "needs_confirmation"
    )

    apply_without_confirmation = service.execute(ApplyInterpretationCommand())
    assert apply_without_confirmation.failed is True
    assert apply_without_confirmation.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert apply_without_confirmation.state.last_error is None

    apply_result = service.execute(ApplyInterpretationCommand(confirmed=True))
    save_recipe_result = service.execute(
        SaveInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )

    assert apply_result.ok is True
    assert apply_result.changed_state.raw_changed is True
    assert apply_result.changed_state.interpretation_changed is True
    assert apply_result.state.raw.loaded is True
    assert apply_result.state.interpretation.has_applied_interpretation is True
    assert save_recipe_result.ok is True
    assert save_recipe_result.state.interpretation.has_recipe is True
    assert recipe_path.exists()

    reload_service = service_factory()
    reload_result = reload_service.execute(
        ReloadInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )

    assert reload_result.ok is True
    assert reload_result.diagnostics["payload_type"] == "recipe_reload_preview"
    assert reload_result.state.raw.loaded is False
    assert reload_result.state.interpretation.has_preview is True
    assert reload_result.state.interpretation.has_validation_decision is True
    reloaded_candidate = reload_result.diagnostics["candidate"]
    reload_preview = reload_result.diagnostics["preview"]
    assert (
        reloaded_candidate["choices"]["metadata_overrides"]
        == (recipe_choices["metadata_overrides"])
    )
    assert reload_preview["recipe_reload_summary"]["reapplied_choice_types"] == [
        "selected EEG files",
        "metadata overrides",
        "event roles",
        "class map",
    ]
    assert {
        "item": "EEG files",
        "status": "Matched",
        "detail": "Saved recipe still matches 1 saved file(s).",
    } in reload_preview["recipe_reload_summary"]["diff_rows"]
    assert reloaded_candidate["event_roles"]["internal_events"] == "class cue"
    assert reloaded_candidate["class_map"] == {"1": "left", "2": "right"}
    assert "choices:metadata_overrides" in reloaded_candidate["recipe_trace"]
    assert "choices:event_roles" in reloaded_candidate["recipe_trace"]
    assert "choices:class_map" in reloaded_candidate["recipe_trace"]

    reload_apply_without_confirmation = reload_service.execute(
        ApplyInterpretationCommand(),
    )
    reload_apply_result = reload_service.execute(
        ApplyInterpretationCommand(confirmed=True),
    )

    assert reload_apply_without_confirmation.failed is True
    assert reload_apply_without_confirmation.error_type is (
        ErrorType.CONFIRMATION_REQUIRED
    )
    assert reload_apply_without_confirmation.state.last_error is None
    assert reload_apply_result.ok is True
    assert reload_apply_result.state.raw.loaded is True
    assert reload_apply_result.state.raw.files == [fif_path.name]
    assert reload_apply_result.diagnostics["applied_interpretation"][
        "loaded_files"
    ] == [str(fif_path)]

    preprocess_result = service.execute(_normalize())
    epoch_result = service.execute(_motor_epochs(t_max=0.25))
    dataset_result = service.execute(_individual_trial_split())

    assert preprocess_result.ok is True
    assert epoch_result.ok is True
    assert epoch_result.state.epoch.epoch_count == 12
    assert dataset_result.ok is True
    assert dataset_result.diagnostics["materialized"] is False
    assert dataset_result.state.dataset.available is False
    assert dataset_result.state.dataset.count == 0
    assert dataset_result.state.dataset.split_spec_saved is True
    assert dataset_result.state.dataset.split_materialized is False
    assert dataset_result.state.dataset.active_split_summary == {}


def test_application_service_failed_command_sets_and_clears_last_error(
    tmp_path, service
):
    fif_path = write_synthetic_raw_fif(tmp_path)

    load_result = _apply_synthetic_internal_event_interpretation(service, fif_path)
    assert load_result.ok is True
    assert load_result.state.last_error is None

    premature_dataset = service.execute(SaveDatasetSplitCommand())
    assert premature_dataset.failed is True
    assert premature_dataset.state.last_error is not None
    assert premature_dataset.state.raw.loaded is True
    assert premature_dataset.state.epoch.available is False
    assert premature_dataset.state.dataset.available is False
    assert premature_dataset.changed_state.error_changed is True
    assert premature_dataset.changed_state.datasets_changed is False

    epoch_result = service.execute(_motor_epochs(t_max=0.25))

    assert epoch_result.ok is True
    assert epoch_result.state.epoch.available is True
    assert epoch_result.state.last_error is None
    assert epoch_result.changed_state.error_changed is True
