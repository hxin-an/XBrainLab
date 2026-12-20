"""Non-mocked external event-value workflow through ApplicationService."""

from __future__ import annotations

from pathlib import Path

from tests.integration.data_interpretation_support import (
    execute_ok,
    interval_choices,
    normalize_z_score,
    preview_bids,
)
from tests.interpretation_choices import event_value_choice, mixed_bids_recording
from XBrainLab.backend.application import (
    ApplyInterpretationCommand,
    CreateEpochCommand,
    ReloadInterpretationRecipeCommand,
    SaveInterpretationRecipeCommand,
    ValidateInterpretationCommand,
)

CHANNELS = "name\tstatus\nC3\tgood\nC4\tbad\n"


def _mixed_event_decisions():
    return {
        "left": event_value_choice("stimulus", True, "Left hand"),
        "right": event_value_choice("stimulus", True, "Right hand"),
        "button_press": event_value_choice("response", False),
        "bad_segment": event_value_choice("artifact", False, keep_event=False),
        "boundary": event_value_choice("boundary", False),
    }


def _apply_and_check_recording(service):
    applied = execute_ok(service, ApplyInterpretationCommand(confirmed=True))
    assert applied.diagnostics["channels_apply"][0]["bad_channels"] == ["C4"]
    raw = service.study.loaded_data_list[0].get_mne()
    assert raw.info["bads"] == ["C4"]
    assert set(raw.annotations.description) == {
        "Left hand",
        "Right hand",
        "response/button_press",
        "BAD_boundary/boundary",
    }


def test_save_reload_apply_epoch_preserves_event_value_truth(
    tmp_path: Path, service_factory
) -> None:
    bids_root, eeg, events = mixed_bids_recording(tmp_path, channels=CHANNELS)
    recipe_path = tmp_path / "mixed-events-recipe.json"
    writer = service_factory()
    preview = preview_bids(
        writer,
        bids_root,
        interval_choices(
            eeg, events, granularity="event", value_decisions=_mixed_event_decisions()
        ),
    )
    validated = execute_ok(writer, ValidateInterpretationCommand())
    decision = validated.diagnostics["validation_decision"]
    assert decision["decision"] == "safe"
    assert all(item["severity"] != "blocking" for item in decision["action_items"])
    _apply_and_check_recording(writer)
    saved = execute_ok(writer, SaveInterpretationRecipeCommand(str(recipe_path)))
    saved_decisions = saved.diagnostics["recipe"]["label_carrier_plan"][0][
        "value_decisions"
    ]
    assert saved_decisions["boundary"]["role"] == "boundary"
    assert (
        saved_decisions
        == preview.diagnostics["candidate"]["label_carrier_plan"][0]["value_decisions"]
    )

    reader = service_factory()
    reload_recipe = ReloadInterpretationRecipeCommand(str(recipe_path))
    reloaded = execute_ok(reader, reload_recipe)
    reloaded_plan = reloaded.diagnostics["candidate"]["label_carrier_plan"][0]
    assert reloaded_plan["value_decisions"] == saved_decisions
    assert reloaded_plan["value_decisions"]["boundary"]["role"] == "boundary"
    _apply_and_check_recording(reader)

    normalize_z_score(reader)
    epoch = execute_ok(reader, CreateEpochCommand(t_min=0.0, t_max=0.2))
    assert set(epoch.state.epoch.event_ids or {}) == {"Left hand", "Right hand"}
    handoff = epoch.state.interpretation.epoch_handoff
    assert handoff["default_epoch_events"] == ["Left hand", "Right hand"]
    assert {row["raw_value"] for row in handoff["class_targets"]} == {
        "left",
        "right",
    }
    assert {
        row["raw_value"]
        for row in handoff["event_catalog"]
        if row["keep_event"] is True and row["use_as_class"] is False
    } == {"button_press", "boundary"}

    before = events.read_text(encoding="utf-8")
    assert before.count("\tright\t") == 1
    events.write_text(before.replace("\tright\t", "\tnew_value\t"), encoding="utf-8")
    changed_session = service_factory()
    changed = execute_ok(changed_session, reload_recipe)
    changed_candidate = changed.diagnostics["candidate"]
    assert changed.diagnostics["validation_decision"]["decision"] == "blocked"
    assert changed_candidate["label_carrier_plan"][0]["unresolved_values"] == [
        "new_value"
    ]
    assert any("right" in warning for warning in changed_candidate["warnings"])
    blocked = changed_session.execute(ApplyInterpretationCommand(confirmed=True))
    assert blocked.failed
    assert not blocked.state.raw.loaded


def test_confirmed_apply_cannot_override_unresolved_bids_values(
    tmp_path: Path,
    service,
) -> None:
    bids_root, eeg, events = mixed_bids_recording(tmp_path, channels=CHANNELS)
    preview_bids(
        service,
        bids_root,
        {
            **interval_choices(eeg, events),
            "class_map": {
                "left": "Left hand",
                "right": "Right hand",
                "button_press": "Button",
                "bad_segment": "Bad",
                "boundary": "Boundary",
            },
        },
    )
    validation = service.execute(ValidateInterpretationCommand())
    apply = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert validation.diagnostics["validation_decision"]["decision"] == "blocked"
    assert apply.ok is False
    assert "selected event values have no complete semantic decision" in str(
        apply.error_message
    )
    assert apply.state.raw.loaded is False


def test_channels_name_mismatch_fails_apply_and_rolls_back(
    tmp_path: Path, service
) -> None:
    bids_root, eeg, events = mixed_bids_recording(tmp_path, channels=CHANNELS)
    events.with_name("sub-01_task-mi_channels.tsv").write_text(
        "name\tstatus\nC3\tgood\nPO10\tbad\n",
        encoding="utf-8",
    )
    preview_bids(
        service,
        bids_root,
        interval_choices(eeg, events, value_decisions=_mixed_event_decisions()),
    )
    assert service.execute(ValidateInterpretationCommand()).ok

    apply = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert apply.ok is False
    assert "do not match" in str(apply.error_message)
    assert apply.state.raw.loaded is False
