from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.validation.capture_artifacts import publication_io_path
from scripts.validation.moabb_user_journeys.evidence import (
    artifact_record,
    empty_dataset_evidence,
    evaluate_quality_acceptance,
    persist_training_curves,
    showcase_quality_complete,
)
from scripts.validation.moabb_user_journeys.product import (
    _verify_persisted_training_seeds,
    run_dataset_journey,
    run_import_review,
)
from tests.unit.scripts.moabb_inputs import first_dataset, synthetic_training_dataset
from XBrainLab.backend.application import ApplicationService
from XBrainLab.backend.training.state import PostTrainingSaliencyPhase


@pytest.fixture
def service():
    instance = ApplicationService()
    close = instance.close
    try:
        yield instance
    finally:
        close()


@pytest.fixture
def journey_root(tmp_path_factory):
    return tmp_path_factory.mktemp("journey")


@pytest.fixture
def dataset(journey_root):
    return synthetic_training_dataset(journey_root, "cpu")


def test_showcase_requires_actual_device_curve_and_held_out_metric(
    tmp_path: Path,
) -> None:
    evidence = empty_dataset_evidence(
        first_dataset(),
        source_artifacts=[],
        execution_profile="showcase",
    )
    history = {
        "rows": [
            {
                "train_loss": [1.0, 0.7, 0.5],
                "validation_accuracy": [0.4, 0.5, 0.6],
                "test_accuracy": [0.55],
            }
        ]
    }
    curve = persist_training_curves(tmp_path / "curves.json", training_history=history)
    assert curve is not None
    evidence["training_curves"] = [curve]
    evidence["metrics"] = {"training_history": history}
    evaluation = {
        "valid": True,
        "split": "test",
        "test_prediction_read_count": 1,
        "metrics": {"balanced_accuracy": 0.7, "accuracy": 0.7},
        "baselines": {"chance_baseline": 1 / 7, "majority_baseline": 0.2},
    }
    evidence["quality_acceptance"] = evaluate_quality_acceptance(
        evidence["quality_acceptance"]["specification"],
        [evaluation],
    )

    assert showcase_quality_complete(evidence) is False

    evidence["model"]["actual_device"] = "cpu"
    for index, method in enumerate(evidence["saliency"]["methods"]):
        path = tmp_path / f"saliency-{index}.npz"
        path.write_bytes(method.encode())
        evidence["saliency"]["artifacts"].append(
            artifact_record(
                path,
                source="application_service_saliency_render",
                method=method,
            )
        )
    assert showcase_quality_complete(evidence) is False

    evidence["model"]["reproducibility"] = {
        "base_seed": evidence["seed"],
        "derivation": "base_seed + zero_based_repeat_index",
        "configured_training_state_verified": True,
        "persisted_train_records_verified": True,
        "repeat_seeds": [evidence["seed"]],
    }
    evidence["model"]["resolved_training_state"] = {
        "training_option": {
            "seed": evidence["seed"],
            "repeat_seeds": [evidence["seed"]],
        }
    }
    assert showcase_quality_complete(evidence) is True
    persisted = json.loads((tmp_path / "curves.json").read_text(encoding="utf-8"))
    assert persisted["rows"] == history["rows"]


def test_unmet_showcase_threshold_does_not_qualify_for_quality_evidence() -> None:
    evidence = empty_dataset_evidence(
        first_dataset(),
        source_artifacts=[],
        execution_profile="showcase",
    )
    evidence["quality_acceptance"] = evaluate_quality_acceptance(
        evidence["quality_acceptance"]["specification"],
        [
            {
                "valid": True,
                "split": "test",
                "test_prediction_read_count": 1,
                "metrics": {"balanced_accuracy": 1 / 7, "accuracy": 0.2},
                "baselines": {
                    "chance_baseline": 1 / 7,
                    "majority_baseline": 0.2,
                },
            }
        ],
    )
    assert evidence["quality_acceptance"]["status"] == "threshold_not_met"
    assert evidence["quality_acceptance"]["passed"] is False


def test_fixed_quality_floor_is_not_derived_from_held_out_baselines() -> None:
    specification = {
        "held_out_split": "test",
        "test_access_policy": "Read test predictions once after selection.",
        "rules": [
            {
                "metric": "balanced_accuracy",
                "operator": ">=",
                "threshold": {
                    "kind": "fixed",
                    "name": "predeclared_meaningful_floor",
                    "value": 0.25,
                },
                "rationale": "Predeclared quality margin above seven-class chance.",
            }
        ],
    }

    result = evaluate_quality_acceptance(
        specification,
        [
            {
                "valid": True,
                "split": "test",
                "test_prediction_read_count": 1,
                "metrics": {"balanced_accuracy": 0.24},
                "baselines": {"chance_baseline": 1 / 7},
            }
        ],
    )

    rule = result["evaluations"][0]["acceptance_rules"][0]
    assert rule["threshold_name"] == "predeclared_meaningful_floor"
    assert rule["threshold_value"] == 0.25
    assert rule["passed"] is False
    assert result["passed"] is False


def test_review_uses_read_only_application_service_import_commands(service, dataset):
    review = run_import_review(lambda stage, command: service.execute(command), dataset)
    assert all(result.ok for result in review)
    assert [result.command_name for result in review] == [
        "scan_source",
        "preview_interpretation",
        "validate_interpretation",
    ]
    assert review[-1].diagnostics["validation_decision"]["decision"] in (
        "safe",
        "needs_confirmation",
    )
    assert service.get_state().raw.count == 0


@pytest.mark.parametrize(
    "decision",
    [
        {"decision": "blocked", "blocked_reasons": ["invalid sample"]},
        None,
        {"decision": "unknown"},
    ],
)
def test_journey_rejects_unapproved_review_before_apply(
    service, dataset, journey_root, decision
) -> None:
    execute = service.execute

    def override(command):
        result = execute(command)
        if command.name.value == "validate_interpretation":
            result.diagnostics["validation_decision"] = decision
        return result

    with patch.object(service, "execute", override):
        report = _journey(dataset, service, journey_root, "showcase")
    assert report["import"]["validation_decision"] == decision
    assert [failure["stage"] for failure in report["failures"]] == ["validate"]
    assert report["quality_evidence_status"] == "failed"
    assert [event["stage"] for event in report["command_trace"]] == [
        "scan",
        "preview",
        "validate",
    ]
    assert service.get_state().raw.count == 0


def _journey(dataset, service, root, profile):
    result = run_dataset_journey(
        dataset,
        run_root=root,
        source_artifacts=[],
        execution_profile=profile,
        confirm_resource_plan=False,
        service=service,
    )
    assert not service.is_closed
    return result


def test_journey_setup_failure_leaves_the_borrowed_service_untouched(
    journey_root, dataset, service
):
    (journey_root / dataset["id"]).write_text("not a directory")
    with (
        patch.object(service, "execute", wraps=service.execute) as commands,
        pytest.raises(FileExistsError),
    ):
        _journey(dataset, service, journey_root, "smoke")
    commands.assert_not_called()
    assert not service.is_closed


def test_showcase_journey_records_actual_product_sequence_and_quality_inputs(
    journey_root, dataset, service
):
    import numpy as np

    workflow = dataset["workflow"]
    workflow["preprocessing"] = first_dataset()["workflow"]["preprocessing"]
    workflow["preprocessing"][0]["channels"] = ["C3", "C4", "Cz", "Pz"]
    workflow["training_profiles"]["showcase"]["batch_size"] = 2
    render = service.get_evaluation_render

    def positive_control(request):
        # The tiny FIF contains noise. Keep the real held-out labels and identity,
        # controlling only the scores to exercise successful qualification.
        publication = render(request)
        data = publication.data
        scores = np.eye(data.outputs.shape[1])[data.labels]
        return replace(publication, data=replace(data, outputs=scores))

    with (
        patch.object(
            service, "get_evaluation_render", side_effect=positive_control
        ) as renders,
        patch.object(service, "execute", wraps=service.execute) as commands,
        patch.object(
            service,
            "wait_for_background_tasks",
            wraps=service.wait_for_background_tasks,
        ) as waits,
    ):
        evidence = _journey(dataset, service, journey_root, "showcase")
    assert evidence["failures"] == []
    renders.assert_called_once()
    request = renders.call_args.args[0]
    publication = service.get_view_publication()
    assert request.trainer_identity == publication.training_boundary.trainer_identity
    assert request.trainer_identity
    assert (
        request.split_specification_fingerprint
        == publication.state.dataset.split_specification_fingerprint
    )
    assert request.split_specification_fingerprint
    assert (
        request.split_epoch_revision == publication.state.dataset.split_epoch_revision
    )
    assert request.split_epoch_revision == 1
    assert evidence["model"]["epochs"] == 30
    assert evidence["model"]["actual_device"] == "cpu"
    option = evidence["model"]["resolved_training_state"]["training_option"]
    assert option["device"] == "cpu"
    assert option["seed"] == evidence["seed"]
    assert option["repeat_seeds"] == [evidence["seed"]]
    assert evidence["model"]["reproducibility"] == {
        "base_seed": evidence["seed"],
        "derivation": "base_seed + zero_based_repeat_index",
        "configured_training_state_verified": True,
        "persisted_train_records_verified": True,
        "repeat_seeds": [evidence["seed"]],
    }
    submitted = [call.args[0] for call in commands.call_args_list]
    (configured,) = [cmd for cmd in submitted if cmd.name.value == "configure_training"]
    assert configured.seed == evidence["seed"]
    assert evidence["quality_evidence_status"] == "complete"
    assert evidence["training_curves"][0]["size_bytes"] > 0
    assert evidence["quality_acceptance"]["passed"] is True
    assert {item["method"] for item in evidence["saliency"]["artifacts"]} == {
        "Gradient",
        "Gradient * Input",
    }
    assert [
        call.kwargs["timeout"]
        for call in waits.call_args_list
        if "training_handoff_generation" not in call.kwargs
    ] == [1800.0, 1800.0, 30.0]
    assert [command.name.value for command in submitted] == [
        "scan_source",
        "preview_interpretation",
        "validate_interpretation",
        "apply_interpretation",
        "save_interpretation_recipe",
        "preprocess",
        "preprocess",
        "preprocess",
        "preprocess",
        "create_epoch",
        "configure_dataset_split",
        "configure_training",
        "saliency",
        "train",
        "saliency",
        "query_state",
        "evaluate",
        "saliency",
    ]


def _failed_capture(qapp, service, dataset, root, profile):
    from scripts.validation.moabb_ui_evidence import capture
    from XBrainLab.backend import application

    record = {"stages": {}, "limitations": []}
    with (
        patch.object(application, "get_application_service", return_value=service),
        patch.object(capture, "_capture_final_panels") as capture_panels,
    ):
        capture._capture_finished_journey(
            qapp,
            dataset,
            dataset_dir=root,
            output_root=root,
            source_artifacts=[],
            execution_profile=profile,
            confirm_resource_plan=False,
            record=record,
        )
    capture_panels.assert_not_called()
    assert service.is_closed
    assert record["execution"]["status"] == "failed"
    evidence = json.loads((root / "journey-evidence.json").read_text())
    assert evidence["saliency"]["artifacts"] == []
    assert "evaluate" not in [item["command"] for item in evidence["command_trace"]]
    return evidence


@pytest.mark.parametrize(
    "phase", [PostTrainingSaliencyPhase.FAILED, PostTrainingSaliencyPhase.CANCELLED]
)
def test_journey_stops_before_export_when_saliency_does_not_succeed(
    qapp, journey_root, dataset, service, phase
):
    dataset["workflow"]["training_profiles"]["showcase"].update(epochs=1, batch_size=2)
    read = service.get_view_publication

    def with_failed_saliency():
        publication = read()
        view = publication.state.visualization
        status = replace(view.post_training_saliency, phase=phase)
        state = replace(
            publication.state,
            visualization=replace(view, post_training_saliency=status),
        )
        return replace(publication, state=state)

    with patch.object(service, "get_view_publication", with_failed_saliency):
        evidence = _failed_capture(qapp, service, dataset, journey_root, "showcase")
    assert evidence["failures"][0]["stage"] == "saliency"
    assert phase.value in evidence["failures"][0]["message"]
    assert evidence["quality_evidence_status"] == "failed"


def test_journey_saliency_timeout_fails_closed_and_closes_service(
    qapp, journey_root, dataset, service
):
    wait = service.wait_for_background_tasks
    waits = []

    def time_out_after_training(**kwargs):
        settled = wait(**kwargs)
        if "training_handoff_generation" in kwargs:
            return settled
        waits.append(kwargs["timeout"])
        return settled and len(waits) < 2

    with patch.object(service, "wait_for_background_tasks", time_out_after_training):
        evidence = _failed_capture(qapp, service, dataset, journey_root, "smoke")
    assert waits == [1800.0, 1800.0, 30.0]
    assert [(item["stage"], item["type"]) for item in evidence["failures"]] == [
        ("saliency", "TimeoutError"),
        ("cleanup", "TimeoutError"),
    ]


def test_capture_keeps_scan_failure_and_cleanup_timeout(
    qapp, journey_root, service, dataset, monkeypatch
):
    dataset["import"]["source_path"] = str(journey_root / "missing.fif")
    monkeypatch.setattr(service, "wait_for_background_tasks", lambda **_: False)
    report = _failed_capture(qapp, service, dataset, journey_root, "smoke")
    assert [failure["stage"] for failure in report["failures"]] == ["scan", "cleanup"]
    assert report["failures"][1]["type"] == "TimeoutError"


def test_real_journey_computes_configured_saliency_after_training(
    journey_root, dataset, service
):
    import numpy as np

    evidence = _journey(dataset, service, journey_root, "smoke")
    assert evidence["failures"] == []
    assert evidence["model"]["epochs"] == 1
    assert evidence["quality_evidence_status"] == "pending"
    assert evidence["model"]["terminal_training_state"]["finished_run_count"] == 1
    artifacts = evidence["saliency"]["artifacts"]
    assert {item["method"] for item in artifacts} == set(
        dataset["workflow"]["saliency"]["methods"]
    )
    for artifact in artifacts:
        with np.load(artifact["path"], allow_pickle=False) as archive:
            assert archive.files
            assert all(
                archive[key].size > 0 and np.isfinite(archive[key]).all()
                for key in archive.files
            )


def test_showcase_journey_fails_closed_when_configured_seed_is_unverifiable(
    journey_root, dataset, service
):
    execute = service.execute

    def without_seed(command):
        result = execute(command)
        if command.name.value == "configure_training":
            option = result.state.training.training_option
            option.pop("seed", None)
            option.pop("repeat_seeds", None)
        return result

    with patch.object(service, "execute", without_seed):
        evidence = _journey(dataset, service, journey_root, "showcase")
    assert evidence["quality_evidence_status"] == "failed"
    assert evidence["failures"] == [
        {
            "stage": "training",
            "type": "RuntimeError",
            "message": (
                "Configured training state does not verify the requested repeat "
                "seeds: expected [1729], observed None."
            ),
            "recoverable": True,
        }
    ]
    assert "train" not in [row["command"] for row in evidence["command_trace"]]


def _save_repeat_seed(plan: Path, seed: int) -> Path:
    from XBrainLab.backend.training.record.artifact_store import (
        TRAINING_RECORD_ARTIFACT_TYPE,
        write_json_npz_artifact,
    )

    record = plan / "Repeat-0" / "record"
    write_json_npz_artifact(
        publication_io_path(record),
        artifact_type=TRAINING_RECORD_ARTIFACT_TYPE,
        payload={"record_schema_version": 1, "seed": seed},
        arrays={},
    )
    return record


def test_persisted_training_seed_verification_fails_closed_on_mismatch(
    tmp_path: Path,
) -> None:
    _save_repeat_seed(tmp_path / "dataset" / "model-plan", 1730)
    with pytest.raises(RuntimeError, match="Persisted TrainRecord seeds"):
        _verify_persisted_training_seeds(tmp_path, expected_seeds=[1729])


def test_persisted_training_seed_verification_accepts_each_dataset_plan(
    tmp_path: Path,
) -> None:
    for plan_name in ("model-plan-a", "model-plan-b"):
        _save_repeat_seed(tmp_path / plan_name, 1729)
    assert _verify_persisted_training_seeds(tmp_path, expected_seeds=[1729]) == [1729]


def test_short_valid_record_cannot_hide_wrong_seed_in_deep_plan(tmp_path: Path):
    with tempfile.TemporaryDirectory(dir=publication_io_path(tmp_path)) as directory:
        root = tmp_path / Path(directory).name
        _save_repeat_seed(root / "current", 1729)
        older = _save_repeat_seed(root.joinpath(*(["recording" * 7] * 4)), 1730)
        assert len(str(older)) > 260
        with pytest.raises(RuntimeError, match="Persisted TrainRecord seeds"):
            _verify_persisted_training_seeds(root, expected_seeds=[1729])
        assert _verify_persisted_training_seeds(
            root, expected_seeds=[1729], ignored_record_paths={older}
        ) == [1729]


@pytest.mark.parametrize("close_error", [False, True])
def test_import_capture_keeps_scan_error_and_both_cleanup_failures(
    qapp, service, dataset, journey_root, monkeypatch, close_error
):
    from scripts.validation.moabb_ui_evidence import capture
    from XBrainLab.backend import application

    dataset["import"]["source_path"] = str(journey_root / "missing.fif")
    monkeypatch.setattr(application, "get_application_service", lambda: service)
    monkeypatch.setattr(service, "wait_for_background_tasks", lambda *, timeout: False)
    failures = []
    with (
        patch.object(
            service, "close", side_effect=OSError("close") if close_error else None
        ) as close,
        pytest.raises(RuntimeError, match="scan"),
    ):
        capture._capture_import_review(
            qapp,
            dataset,
            dataset_dir=journey_root,
            output_root=journey_root,
            confirm_resource_plan=False,
            cleanup_failures=failures,
        )
    close.assert_called_once_with()
    assert [(item["stage"], item["type"]) for item in failures] == [
        ("cleanup", "TimeoutError"),
        ("cleanup", "OSError" if close_error else "TimeoutError"),
    ]
