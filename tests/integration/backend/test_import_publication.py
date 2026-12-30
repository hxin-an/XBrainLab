"""Applied BIDS metadata, montage publication and import recipe recovery."""

from __future__ import annotations

from threading import Event

import pytest

from tests.integration.backend.interpretation_inputs import (
    _normalize,
    _write_bids_eeg_motor_imagery_fixture,
)
from tests.integration.backend.training_inputs import (
    write_synthetic_raw_fif,
)
from tests.integration.data_interpretation_support import (
    apply_reviewed,
    execute_ok,
    interval_choices,
    preview_bids,
)
from tests.interpretation_choices import class_value_decisions
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CreateEpochCommand,
    ErrorType,
    ImportRecipe,
    PreprocessRenderRequest,
    PreviewInterpretationCommand,
    QueryStateCommand,
    ReloadInterpretationRecipeCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)


def _motor_choices(eeg, events):
    decisions = class_value_decisions({"left": "Left hand", "right": "Right hand"})
    return interval_choices(eeg, events, decisions)


def _apply_motor_recording(service, root, eeg, events):
    preview_bids(service, root, _motor_choices(eeg, events))
    return apply_reviewed(service)


def test_product_smoke_bids_import_apply_create_epoch(tmp_path, service_factory):
    service = service_factory()
    bids_root, eeg_path, events_path, channels_path = (
        _write_bids_eeg_motor_imagery_fixture(tmp_path)
    )
    recipe_path = tmp_path / "bids-import-recipe.json"

    scan_result = service.execute(
        ScanSourceCommand(source_path=str(bids_root), source_hint="bids"),
    )
    preview_result = service.execute(
        PreviewInterpretationCommand(choices=_motor_choices(eeg_path, events_path)),
    )
    validation_result = service.execute(ValidateInterpretationCommand())

    assert scan_result.ok is True
    assert scan_result.state.interpretation.bids["is_bids"] is True
    assert scan_result.state.interpretation.bids["scan_location"] == str(
        bids_root.resolve()
    )
    assert scan_result.state.interpretation.label_carriers == [
        str(events_path.resolve())
    ]
    assert scan_result.state.interpretation.bids["channels_files"] == [
        str(channels_path.resolve())
    ]
    assert preview_result.ok is True
    preview = preview_result.diagnostics["preview"]
    assert preview["bids"]["selected_scope"]["eeg_files"] == [str(eeg_path.resolve())]
    assert preview["metadata_preview"][0]["subject"]["value"] == "01"
    assert preview["metadata_preview"][0]["session"]["value"] == "01"
    assert preview["metadata_preview"][0]["task"]["value"] == "mi"
    assert preview["metadata_preview"][0]["run"]["value"] == "1"
    assert preview["class_map"] == {"left": "Left hand", "right": "Right hand"}
    assert validation_result.ok is True

    apply_result = service.execute(ApplyInterpretationCommand(confirmed=True))
    recipe_result = service.execute(
        SaveInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )

    assert apply_result.ok is True
    handoff = apply_result.state.interpretation.epoch_handoff
    assert handoff["label_source"] == "bids_events"
    assert handoff["default_epoch_events"] == ["Left hand", "Right hand"]
    assert handoff["bids"]["selected_scope"]["events_files"] == [
        str(events_path.resolve())
    ]
    assert recipe_result.ok is True
    assert recipe_result.diagnostics["recipe"]["bids"]["root"] == str(
        bids_root.resolve()
    )
    reload_service = service_factory()
    reload_result = reload_service.execute(
        ReloadInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )
    assert reload_result.ok is True
    assert reload_result.diagnostics["candidate"]["bids"]["selected_scope"][
        "events_files"
    ] == [str(events_path.resolve())]
    assert reload_result.diagnostics["candidate"]["class_map"] == {
        "left": "Left hand",
        "right": "Right hand",
    }
    assert reload_result.diagnostics["recipe"]["bids"]["root"] == str(
        bids_root.resolve()
    )

    preprocess_result = service.execute(_normalize())
    epoch_result = service.execute(CreateEpochCommand(t_min=-0.1, t_max=0.3))

    assert preprocess_result.ok is True
    assert epoch_result.ok is True
    assert epoch_result.state.epoch.available is True
    assert epoch_result.state.epoch.epoch_count == 6
    assert set(epoch_result.state.epoch.event_ids) == {"Left hand", "Right hand"}


def test_data_summary_stays_available_during_optional_montage_commit(tmp_path):
    """A background montage publication must not hide committed inventory."""
    bids_root, eeg_path, events_path, _channels = _write_bids_eeg_motor_imagery_fixture(
        tmp_path
    )

    service = ApplicationService()
    commit_entered = Event()
    release_commit = Event()
    original_commit = service.bids_montage_preparation._commit_publication
    assert original_commit is not None

    def block_optional_commit(work, snapshot) -> None:
        with service._command_lock:
            commit_entered.set()
            assert release_commit.wait(timeout=5.0)
        original_commit(work, snapshot)

    service.bids_montage_preparation._commit_publication = block_optional_commit
    try:
        _apply_motor_recording(service, bids_root, eeg_path, events_path)
        assert commit_entered.wait(timeout=5.0)
        committed_during_load = service.get_view_publication()

        summary_result = service.execute(QueryStateCommand(query="data_summary"))
        mutable_result = service.execute(QueryStateCommand(query="data_lists"))

        assert summary_result.ok is True
        assert summary_result.state == committed_during_load.state
        assert "application_busy" not in summary_result.diagnostics
        assert summary_result.diagnostics["count"] == 1
        assert summary_result.diagnostics["files"] == [eeg_path.name]
        assert mutable_result.failed is True
        assert mutable_result.error_type is ErrorType.PRECONDITION
        assert mutable_result.recoverable is True
        assert mutable_result.diagnostics["application_busy"] is True

        release_commit.set()
        assert service.bids_montage_preparation.wait_for_idle(timeout=5.0)

        final_publication = service.get_view_publication()
        assert final_publication.usable is True
        assert final_publication.revision > committed_during_load.revision
        stale_result = service.execute(
            QueryStateCommand(query="data_summary"),
            expected_publication_generation=committed_during_load.generation,
        )
        current_result = service.execute(
            QueryStateCommand(query="data_summary"),
            expected_publication_generation=final_publication.generation,
        )
        assert stale_result.failed is True
        assert stale_result.diagnostics["stale_publication"] is True
        assert current_result.ok is True
        assert current_result.diagnostics["count"] == 1
        assert current_result.diagnostics["files"] == [eeg_path.name]
    finally:
        release_commit.set()
        service.bids_montage_preparation.wait_for_idle(timeout=5.0)
        service.close()


def test_bids_montage_publication_stales_only_the_old_generation(tmp_path, monkeypatch):
    """The real advisory BIDS worker changes generation, not import identity."""
    service = ApplicationService()
    bids_root, eeg_path, events_path, _channels_path = (
        _write_bids_eeg_motor_imagery_fixture(tmp_path)
    )
    preparation_started = Event()
    release_preparation = Event()
    original_prepare = service.bids_montage_preparation._prepare

    def _blocked_prepare(*args, **kwargs):
        preparation_started.set()
        assert release_preparation.wait(timeout=2.0)
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(
        service.bids_montage_preparation,
        "_prepare",
        _blocked_prepare,
    )
    try:
        applied = _apply_motor_recording(service, bids_root, eeg_path, events_path)
        assert preparation_started.wait(timeout=2.0)
        pending = service.get_view_publication()
        applied_identity = applied.diagnostics["applied_interpretation"]
        assert pending.state.visualization.montage_preparation_state == "pending"
        assert pending.state.interpretation == applied.state.interpretation
        assert (
            pending.state.interpretation.latest_interpretation_id
            == applied_identity["interpretation_id"]
        )

        release_preparation.set()
        assert service.bids_montage_preparation.wait_for_idle(timeout=2.0)
        settled = service.get_view_publication()
        stale_epoch = service.execute(
            CreateEpochCommand(t_min=0, t_max=1),
            expected_publication_generation=pending.generation,
        )
        assert stale_epoch.failed and stale_epoch.diagnostics["stale_publication"]
        assert not service.get_state().active_dataset.has_epoch_data
        stale_save = service.execute(
            SaveInterpretationRecipeCommand(recipe_path=str(tmp_path / "stale.json")),
            expected_publication_generation=pending.generation,
        )
        fresh_save = service.execute(
            SaveInterpretationRecipeCommand(recipe_path=str(tmp_path / "fresh.json")),
            expected_publication_generation=settled.generation,
        )

        assert settled.generation > pending.generation
        assert (
            settled.state.visualization.montage_preparation_state
            != pending.state.visualization.montage_preparation_state
        )
        assert settled.state.interpretation == pending.state.interpretation
        assert stale_save.failed
        assert stale_save.diagnostics["stale_publication"] is True
        assert fresh_save.ok
    finally:
        release_preparation.set()
        service.bids_montage_preparation.wait_for_idle(timeout=2.0)
        service.close()


def _reload_blocked_recipe(service, root, recordings, **selection):
    recipe = root / "recipe.json"
    ImportRecipe(
        recipe_id="recipe-missing",
        interpretation_id="interpretation-1",
        source_path=str(root),
        source_kind="folder",
        selected_eeg_files=[str(path) for path in recordings],
        **selection,
    ).write_json(str(recipe))
    result = execute_ok(service, ReloadInterpretationRecipeCommand(str(recipe)))
    assert result.diagnostics["validation_decision"]["decision"] == "blocked"
    assert result.state.interpretation.validation_decision == "blocked"
    blocked = service.execute(ApplyInterpretationCommand(confirmed=True))
    assert blocked.failed
    assert blocked.changed_state.raw_changed is False
    assert blocked.changed_state.preprocessed_changed is False
    summary = execute_ok(service, QueryStateCommand(query="data_summary"))
    assert summary.diagnostics["count"] == 0
    return result.diagnostics


@pytest.mark.parametrize("missing", ["missing_raw.fif", "missing_events.tsv"])
def test_reload_recipe_blocks_missing_saved_input(tmp_path, service, missing):
    recordings = [write_synthetic_raw_fif(tmp_path)]
    labels = []
    path = tmp_path / missing
    if path.suffix == ".fif":
        recordings.append(path)
    else:
        labels.append(str(path))
    review = _reload_blocked_recipe(
        service, tmp_path, recordings, label_carriers=labels
    )
    reason = review["validation_decision"]["blocked_reasons"][0]
    assert missing in reason
    if labels:
        assert "label/event carrier" in reason


def _validate_recipe_remap(service, scan, choices):
    preview = execute_ok(
        service, PreviewInterpretationCommand(scan_id=scan["scan_id"], choices=choices)
    )
    validation = execute_ok(service, ValidateInterpretationCommand())
    return preview.diagnostics["candidate"], validation.diagnostics[
        "validation_decision"
    ]["decision"]


def test_reload_recipe_accepts_explicit_label_carrier_remap(tmp_path, service):
    fif_path = write_synthetic_raw_fif(tmp_path)
    old_events = tmp_path / "old_events.tsv"
    new_events = tmp_path / "renamed_events.tsv"
    new_events.write_text("onset\tduration\ttrial_type\n1\t0\tleft\n", encoding="utf-8")
    review = _reload_blocked_recipe(
        service,
        tmp_path,
        [fif_path],
        label_carriers=[str(old_events)],
        label_carrier_plan=[
            {
                "path": str(old_events),
                "selected_label_field": "trial_type",
                "selected_anchor": "onset",
                "time_model": "seconds",
                "granularity": "trial",
                "role": "class cue labels",
            }
        ],
    )
    scan = review["scan_result"]
    candidate = review["candidate"]
    assert str(old_events) not in scan["label_carriers"]
    assert all(
        row["path"] != str(old_events) for row in candidate["label_carrier_plan"]
    )
    assert str(old_events) in candidate["choices"]["label_carrier_choices"]
    choices = dict(candidate["choices"])
    choices["label_carrier_remap"] = {
        str(old_events): str(new_events),
    }
    choices["label_carrier_choices"][str(old_events)]["value_decisions"] = (
        class_value_decisions({"left": "Remapped left"})
    )

    remapped, decision = _validate_recipe_remap(service, scan, choices)
    assert decision == "needs_confirmation"
    plan = remapped["label_carrier_plan"][0]
    assert plan["path"] == str(new_events)
    assert plan["selected_label_field"] == "trial_type"
    assert "choices:label_carrier_remap" in remapped["recipe_trace"]
    applied = service.execute(ApplyInterpretationCommand(confirmed=True))
    assert applied.ok, applied.message
    summary = service.execute(QueryStateCommand(query="data_summary"))
    assert summary.ok, summary.message
    assert summary.diagnostics["count"] == 1
    rendered = service.get_preprocess_render(
        PreprocessRenderRequest(
            publication_generation=service.get_view_publication().generation,
            duration_seconds=26,
        )
    ).data
    assert rendered.sampling_frequency == 128
    # The public DTO includes both the new class and preserved source context.
    expected_events = [
        (second * 128, "left" if index % 2 == 0 else "right", 0.0)
        for index, second in enumerate(range(1, 25, 2))
    ]
    expected_events.append((128, "Remapped left", 0.0))
    assert sorted(
        (
            event.onset_seconds * rendered.sampling_frequency,
            event.label,
            event.duration_seconds,
        )
        for event in rendered.events
    ) == sorted(expected_events)


def test_reload_recipe_accepts_explicit_eeg_file_remap(tmp_path, service):
    fif_path = write_synthetic_raw_fif(tmp_path)
    old_fif = tmp_path / "old_raw.fif"
    review = _reload_blocked_recipe(service, tmp_path, [old_fif])
    choices = dict(review["candidate"]["choices"])
    choices["eeg_file_remap"] = {str(old_fif): str(fif_path)}
    remapped, decision = _validate_recipe_remap(service, review["scan_result"], choices)
    assert decision in {"safe", "needs_confirmation"}
    assert remapped["selected_eeg_files"] == [str(fif_path)]
    assert "choices:eeg_file_remap" in remapped["recipe_trace"]
    applied = execute_ok(service, ApplyInterpretationCommand(confirmed=True))
    assert [row["file"] for row in applied.state.raw.metadata] == [fif_path.name]
