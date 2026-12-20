"""Focused tests for analysis and visualization command handlers."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import numpy as np
import pytest
import torch

from tests.unit.backend.application.application_test_support import (
    _valid_training_option,
)
from tests.unit.backend.application.evaluation_fixtures import (
    EvaluationPlan,
    EvaluationRun,
)
from tests.unit.backend.resource_fixtures import stub_system_ram
from tests.unit.backend.training.plan_fixtures import prediction_record
from XBrainLab.backend.application import saliency_resource
from XBrainLab.backend.application.analysis_service import (
    AnalysisCommandService,
    HandlerResult,
)
from XBrainLab.backend.application.commands import (
    EvaluateCommand,
    SaliencyCommand,
    VisualizeCommand,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.evaluation_render import (
    EvaluationModelSummary,
    EvaluationPlanIdentity,
    EvaluationRunIdentity,
    EvaluationSummaryIdentity,
)
from XBrainLab.backend.application.resource_guard import (
    ResourceConfirmationRequiredError,
)
from XBrainLab.backend.application.resource_preflight import ResourcePreflightView
from XBrainLab.backend.application.saliency_state import (
    VisualizationStateService,
)
from XBrainLab.backend.application.state import (
    ActiveDatasetSnapshot,
    ActiveTrainingSnapshot,
    ApplicationStateSnapshot,
    DatasetStateSnapshot,
    EpochStateSnapshot,
    EvaluationStateSnapshot,
    SaliencyMethodCoverageSnapshot,
    SaliencyRunCoverageSnapshot,
    TrainingStateSnapshot,
    VisualizationStateSnapshot,
)
from XBrainLab.backend.application.training_runtime import (
    TrainingProjectionReadPort,
    TrainingRuntimeContext,
)
from XBrainLab.backend.saliency.policy import normalize_saliency_params
from XBrainLab.backend.training.manager import (
    PostTrainingSaliencyTarget,
    TrainingManager,
    post_training_saliency_target,
)
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyScheduleDisposition,
    PostTrainingSaliencyScheduleOutcome,
    PostTrainingSaliencyScheduleReason,
    PostTrainingSaliencyStatus,
    TrainingRunIdentity,
)

from .analysis_data import (
    analysis_dataset,
    assert_stale_schedule,
    expected_plan,
    recommended_saliency_command,
    stale_schedule,
)


def _runtime(
    plans=(),
    *,
    datasets=None,
    training_option=None,
    model_holder=None,
    is_training=False,
):
    runtime = Mock(spec_set=TrainingProjectionReadPort)
    runtime.training_plan_holders.side_effect = lambda: tuple(plans)
    runtime.resource_context.return_value = TrainingRuntimeContext(
        datasets=datasets or (analysis_dataset(),),
        training_option=training_option or _valid_training_option(batch_size=2),
        model_holder=model_holder
        or ModelHolder(lambda **_: torch.nn.Linear(32, 32, bias=False), {}),
    )
    runtime.is_training.return_value = is_training
    return runtime


def _scheduled(params, target):
    status = PostTrainingSaliencyStatus.pending(
        generation=1,
        run=target.run,
        training_generation=7,
        methods=tuple(params["_methods"]),
    )
    return PostTrainingSaliencyScheduleOutcome(
        disposition=PostTrainingSaliencyScheduleDisposition.SCHEDULED,
        reason=PostTrainingSaliencyScheduleReason.SCHEDULED,
        message=status.message or "Saliency is waiting to start.",
        status=status,
    )


def _warning_ram(monkeypatch):
    # This tiny model uses just over 80 MiB including the runtime workspace.
    stub_system_ram(monkeypatch, available=115 * 1024**2)


def _resource_challenge(error: ResourceConfirmationRequiredError):
    preflight = ResourcePreflightView.from_diagnostics(error.diagnostics)
    assert preflight is not None
    assert preflight.challenge is not None
    return preflight.challenge


def _state(
    *,
    saliency_available: bool = False,
    saliency_configured: bool = False,
    finished_runs: int = 0,
    montage_available: bool = True,
    channel_positions_available: bool = True,
    montage_preparation_state: str = "not_applicable",
    has_model: bool = True,
    has_training_option: bool = True,
    has_trainer: bool = False,
    saliency_coverage: list[SaliencyRunCoverageSnapshot] | None = None,
) -> ApplicationStateSnapshot:
    return replace(
        ApplicationStateSnapshot.empty(),
        pipeline_stage="dataset_ready",
        epoch=EpochStateSnapshot(available=True, exists=True),
        dataset=DatasetStateSnapshot(available=True, count=1),
        training=TrainingStateSnapshot(
            has_model=has_model,
            has_training_option=has_training_option,
            has_trainer=has_trainer,
        ),
        evaluation=EvaluationStateSnapshot(
            available=finished_runs > 0,
            total_plans=1 if finished_runs else 0,
            total_runs=finished_runs,
            finished_runs=finished_runs,
            metrics_available=finished_runs > 0,
        ),
        visualization=VisualizationStateSnapshot(
            saliency_configured=saliency_configured,
            saliency_available=saliency_available,
            montage_available=montage_available,
            channel_positions_available=channel_positions_available,
            montage_preparation_state=montage_preparation_state,
            channel_count=1,
            saliency_coverage=list(saliency_coverage or []),
        ),
        active_dataset=ActiveDatasetSnapshot(has_epoch_data=True, has_datasets=True),
        active_training=ActiveTrainingSnapshot(
            has_model=has_model,
            has_training_option=has_training_option,
            has_trainer=has_trainer,
        ),
    )


def _service(
    *,
    plans: list[EvaluationPlan] | None = None,
    training_runtime: TrainingProjectionReadPort | None = None,
    manager: TrainingManager | None = None,
) -> AnalysisCommandService:
    return AnalysisCommandService(
        training_runtime=training_runtime or _runtime(plans or []),
        visualization=VisualizationStateService(manager or TrainingManager()),
    )


def _expect_payload(result: HandlerResult) -> tuple[str, dict[str, Any]]:
    assert isinstance(result, tuple)
    return result


@pytest.mark.parametrize("target", [None, "latest"])
def test_analysis_service_summarizes_finished_evaluation_runs(target) -> None:
    plan = EvaluationPlan(
        [EvaluationRun(), EvaluationRun(finished=False)], name="Plan A"
    )
    service = _service(plans=[plan])

    message, diagnostics = _expect_payload(
        service.handle_evaluate(EvaluateCommand(target=target)),
    )

    assert message == "Evaluation summary ready."
    assert diagnostics["payload_type"] == "evaluation_summary"
    assert diagnostics["available"] is True
    assert diagnostics["target"] == target
    assert "plan_objects" not in diagnostics
    assert "metrics" not in diagnostics["plans"][0]
    assert "pooled_eval_results" not in diagnostics
    assert "model_summaries" not in diagnostics
    assert diagnostics["plan_count"] == 1
    assert diagnostics["finished_run_count"] == 1
    assert diagnostics["evaluation_splits"] == ["test"]
    assert diagnostics["training_active"] is False
    assert diagnostics["cross_fold_choices"] == []
    assert diagnostics["plans"] == [expected_plan(include_unfinished=True)]


def _fold_datasets():
    epoch = SimpleNamespace(label_map={0: "Left", 1: "Right"})

    config = SimpleNamespace(is_cross_validation=True)

    class Fold:
        def __init__(self, index):
            self.epoch_data = epoch
            self.config = config
            self.cross_validation_cohort_id = "cohort-1"
            self._test_mask = np.arange(2) == index
            self.mask_reads = 0

        @property
        def test_mask(self):
            self.mask_reads += 1
            return self._test_mask

        def get_epoch_data(self):
            return self.epoch_data

    return Fold(0), Fold(1)


def _fold_plans(datasets, round_id=None):
    plans = []
    for index, dataset in enumerate(datasets):
        run = EvaluationRun(
            np.asarray([index]),
            np.asarray([[0.8, 0.2] if index == 0 else [0.1, 0.9]]),
            dataset=dataset,
        )
        plans.append(EvaluationPlan([run], name="Fold", training_round_id=round_id))
    return plans


@pytest.mark.parametrize(
    ("round_ids", "names"),
    [
        ([None], ["All Folds"]),
        (["training-round-1", "training-round-2"], ["Fold Set 1", "Fold Set 2"]),
    ],
)
def test_cross_fold_catalog_by_training_round(round_ids, names):
    datasets = _fold_datasets()
    plans = [plan for rid in round_ids for plan in _fold_plans(datasets, rid)]
    service = _service(plans=plans)
    _, catalog = _expect_payload(service.handle_evaluate(EvaluateCommand()))
    _, repeated = _expect_payload(service.handle_evaluate(EvaluateCommand()))
    assert catalog == repeated
    expected = [
        {
            "identity": {
                "members": [
                    {"plan_index": start, "run_index": 0},
                    {"plan_index": start + 1, "run_index": 0},
                ]
            },
            "display_name": name,
            "run_label": "Run 1",
            "evaluation_splits": ["test"],
            "fold_count": 2,
            "sample_count": 2,
        }
        for start, name in zip(range(0, len(plans), 2), names, strict=True)
    ]
    assert catalog["cross_fold_choices"] == expected
    for dataset in datasets:
        dataset.mask_reads = 0
    _, visualization = _expect_payload(
        service.handle_visualize(VisualizeCommand(view="summary"), _state())
    )
    assert visualization["trainer_count"] == len(plans)
    assert visualization["saliency_cross_fold_choices"] == []
    assert visualization["evaluation_cross_fold_choices"] == [
        {
            **choice,
            "saliency_available": False,
            "saliency_reason": (
                "Saliency has not been computed for this Fold Set. "
                "Use Compute Saliency to continue."
            ),
        }
        for choice in expected
    ]
    assert [dataset.mask_reads for dataset in datasets] == [
        len(round_ids),
        len(round_ids),
    ]


def test_analysis_service_reports_validation_fallback_provenance() -> None:
    plan = EvaluationPlan(
        [
            EvaluationRun(split="validation"),
            EvaluationRun(split="test"),
        ],
    )
    service = _service(plans=[plan])

    _message, diagnostics = _expect_payload(
        service.handle_evaluate(EvaluateCommand(target="latest")),
    )

    assert diagnostics["evaluation_splits"] == ["test", "validation"]
    assert diagnostics["plans"][0]["evaluation_splits"] == ["test", "validation"]


def test_analysis_service_reports_every_saved_split_per_run() -> None:
    run = EvaluationRun()
    run.evaluation_records = {
        "training": prediction_record(
            np.array([0]), np.array([[1.0, 0.0]]), split="training"
        ),
        "validation": prediction_record(
            np.array([1]), np.array([[0.0, 1.0]]), split="validation"
        ),
        "test": run.eval_record,
    }
    service = _service(plans=[EvaluationPlan([run], name="Plan A")])

    _message, diagnostics = _expect_payload(service.handle_evaluate(EvaluateCommand()))

    assert diagnostics["plans"][0]["runs"][0]["evaluation_splits"] == [
        "test",
        "training",
        "validation",
    ]


def test_analysis_service_reports_no_results_without_facade() -> None:
    service = _service()

    message, diagnostics = _expect_payload(
        service.handle_evaluate(EvaluateCommand(target="latest")),
    )

    assert message == "No completed training runs are available for evaluation yet."
    assert diagnostics["payload_type"] == "evaluation_summary"
    assert diagnostics["available"] is False
    assert diagnostics["plan_count"] == 0
    assert diagnostics["finished_run_count"] == 0
    assert diagnostics["training_active"] is False
    assert diagnostics["plans"] == []


@pytest.mark.parametrize("command", [EvaluateCommand(), VisualizeCommand()])
def test_catalog_propagates_training_read_failure(command) -> None:
    runtime = _runtime()
    runtime.training_plan_holders.side_effect = RuntimeError("evaluation query failed")
    service = _service(training_runtime=runtime)
    with pytest.raises(RuntimeError, match="evaluation query failed"):
        if isinstance(command, EvaluateCommand):
            service.handle_evaluate(command)
        else:
            service.handle_visualize(command, _state())


def test_analysis_service_rejects_stale_model_summary_identity() -> None:
    service = _service()
    stale_identity = EvaluationSummaryIdentity(
        plan=EvaluationPlanIdentity(plan_index=4),
    )

    with pytest.raises(PreconditionError, match="no longer available"):
        service.prepare_evaluate(stale_identity)


@pytest.mark.parametrize("finished", [False, True], ids=["pending", "unavailable"])
def test_terminal_summary_revalidation_refreshes_catalog_but_rejects_removed_run(
    finished: bool,
) -> None:
    run = EvaluationRun(finished=finished)
    plan = EvaluationPlan([run], name="Selected")
    plans = [plan]
    service = _service(training_runtime=_runtime(plans))
    plan_identity = EvaluationPlanIdentity(plan_index=0)
    command = EvaluateCommand(
        summary_identity=EvaluationSummaryIdentity(
            plan=plan_identity,
            run=EvaluationRunIdentity(plan=plan_identity, run_index=0),
        )
    )
    assert command.summary_identity is not None
    preparation = service.prepare_evaluate(command.summary_identity)
    summary = service.build_prepared_model_summary(preparation)
    assert isinstance(summary, EvaluationModelSummary)
    assert summary == EvaluationModelSummary(
        status="unavailable" if finished else "pending"
    )

    plans.append(EvaluationPlan([EvaluationRun(finished=False)], name="Unrelated"))
    refreshed = service.revalidate_prepared_evaluate(command, preparation, summary)
    assert refreshed is not None
    assert refreshed[1]["model_summary"]["status"] == summary.status
    assert [entry["name"] for entry in refreshed[1]["plans"]] == [
        "Selected",
        "Unrelated",
    ]

    plan.runs.clear()
    assert service.revalidate_prepared_evaluate(command, preparation, summary) is None


def test_analysis_service_reports_training_active_without_facade() -> None:
    plan_a = EvaluationPlan([EvaluationRun()], name="Plan A")
    plan_b = EvaluationPlan([EvaluationRun()], name="Plan B")
    service = _service(
        training_runtime=_runtime([plan_a, plan_b], is_training=True),
    )

    _message, diagnostics = _expect_payload(
        service.handle_evaluate(EvaluateCommand(target="latest")),
    )

    assert diagnostics["plan_count"] == 2
    assert diagnostics["finished_run_count"] == 2
    assert diagnostics["training_active"] is True
    assert [plan["name"] for plan in diagnostics["plans"]] == ["Plan A", "Plan B"]


def test_analysis_service_visualize_and_saliency_handlers() -> None:
    state = _state(saliency_available=True, saliency_configured=True, finished_runs=1)
    service = _service()

    _visualize_message, visualize = _expect_payload(
        service.handle_visualize(VisualizeCommand(view="summary"), state),
    )
    _saliency_message, saliency = _expect_payload(
        service.handle_saliency(
            SaliencyCommand(method="SmoothGrad", params={"nt_samples": 2}),
            state,
        ),
    )
    assert visualize["payload_type"] == "visualization_summary"
    assert "saliency map" in visualize["available_views"]
    assert visualize["saliency_cross_fold_choices"] == []
    assert saliency["payload_type"] == "saliency_configuration"
    assert saliency["requested_method"] == "SmoothGrad"
    assert saliency["params"]["_methods"] == ["SmoothGrad"]
    assert saliency["params"]["SmoothGrad"]["nt_samples"] == 2
    assert service.visualization.get_saliency_params() is not None


@pytest.mark.parametrize(
    ("prior_samples", "method", "params"),
    [
        (
            (3, 9),
            "SmoothGrad",
            {"nt_samples": 7, "nt_samples_batch_size": 2, "stdevs": 0.25},
        ),
        (
            (None,),
            "Gradient",
            {"profile": "recommended", "methods": ["Gradient", "Gradient * Input"]},
        ),
    ],
    ids=["conflicting-prior-samples", "exclude-prior-advanced-method"],
)
def test_saliency_preflight_uses_requested_settings_over_artifact_defaults(
    monkeypatch, prior_samples, method, params
):
    runs = []
    coverage = []
    for index, samples in enumerate(prior_samples):
        run = EvaluationRun()
        previous: dict[str, object] = (
            {}
            if samples is None
            else {
                "SmoothGrad": {
                    "nt_samples": samples,
                    "nt_samples_batch_size": None,
                    "stdevs": 0.5,
                }
            }
        )
        assert run.eval_record is not None
        run.eval_record.saliency_method_parameters = previous
        runs.append(run)
        coverage.append(
            SaliencyRunCoverageSnapshot(
                plan_index=0,
                run_index=index,
                methods=[
                    SaliencyMethodCoverageSnapshot(
                        method="SmoothGrad", available=True, complete=True
                    )
                ],
            )
        )
    state = _state(
        has_trainer=True,
        finished_runs=len(runs),
        saliency_available=True,
        saliency_coverage=coverage,
    )
    manager = TrainingManager()
    monkeypatch.setattr(manager, "_schedule_post_training_saliency", _scheduled)
    service = _service(plans=[EvaluationPlan(runs, name="Plan A")], manager=manager)
    stub_system_ram(monkeypatch)
    admitted = []

    def observe_preflight(datasets, option, model, params, **kwargs):
        from copy import deepcopy

        admitted.append(deepcopy(params))
        return saliency_resource.check_saliency_resource_preflight(
            datasets, option, model, params, **kwargs
        )

    monkeypatch.setattr(
        "XBrainLab.backend.application.analysis_service.check_saliency_resource_preflight",
        observe_preflight,
    )
    target = PostTrainingSaliencyTarget(
        run=TrainingRunIdentity(trainer_id="trainer-a", run_id=1),
        finished_runs_after=len(runs),
    )
    with post_training_saliency_target(target):
        service.handle_saliency(
            SaliencyCommand(method=method, params=dict(params)), state
        )
    [actual] = admitted
    if method == "SmoothGrad":
        assert actual["_methods"] == ["SmoothGrad"]
        assert actual["SmoothGrad"] == params
    else:
        assert actual["_methods"] == ["Gradient", "Gradient * Input"]
        assert actual["_profile"] == "recommended"


def test_analysis_service_rejects_oversized_saliency_before_evaluator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    option = _valid_training_option(batch_size=32)
    option.use_cpu = False
    option.gpu_idx = 0
    runtime = _runtime(
        datasets=(analysis_dataset((64, 128, 4096)),), training_option=option
    )
    service = _service(training_runtime=runtime)
    setter = Mock(side_effect=AssertionError("unexpected saliency evaluation"))
    monkeypatch.setattr(service.visualization, "set_saliency_params", setter)
    state = _state(has_trainer=True, finished_runs=1)
    stub_system_ram(monkeypatch, available=2 * 1024**3, total=4 * 1024**3)
    monkeypatch.setattr(
        "XBrainLab.backend.application.resource_guard.ResourceChecker.get_gpu_vram_status",
        staticmethod(
            lambda _gpu_idx=None: {
                "available_bytes": 1024**3,
                "total_bytes": 2 * 1024**3,
                "used_bytes": 1024**3,
                "gpu_index": 0,
                "reason": None,
            }
        ),
    )

    with pytest.raises(
        PreconditionError,
        match=r"(?i)(?:saliency.*memory|memory.*saliency)",
    ):
        service.handle_saliency(
            SaliencyCommand(
                method="SmoothGrad",
                params={"nt_samples": 512},
            ),
            state,
        )

    setter.assert_not_called()


@pytest.mark.parametrize(
    ("risk", "command"),
    [
        (
            "warning",
            SaliencyCommand(
                method="SmoothGrad",
                params={"nt_samples": 2, "nt_samples_batch_size": 1, "stdevs": 0.1},
            ),
        ),
        ("warning", SaliencyCommand(method="Gradient")),
        ("unknown", SaliencyCommand(method="Gradient")),
    ],
)
def test_saliency_rechecks_resources_and_consumes_receipt_once(
    monkeypatch, risk, command
):
    manager = TrainingManager()
    runtime = _runtime(model_holder=ModelHolder(lambda **_: torch.nn.Linear(32, 2), {}))
    service = _service(training_runtime=runtime, manager=manager)
    state = _state(has_trainer=True, finished_runs=1)
    expected, _ = normalize_saliency_params(command.method, command.params)
    context = runtime.resource_context()
    estimate = saliency_resource.estimate_saliency_resources(
        context.datasets, context.training_option, context.model_holder, expected
    )
    assert estimate["model_parameter_bytes"] == (32 * 2 + 2) * 4
    required = estimate["estimated_ram_working_set_bytes"]
    available = required * 10 // 7 if risk == "warning" else None
    stub_system_ram(
        monkeypatch, available=available, total=available * 2 if available else None
    )
    checker = saliency_resource.ResourceChecker
    probes = Mock(wraps=checker.get_system_ram_status)
    monkeypatch.setattr(checker, "get_system_ram_status", staticmethod(probes))
    changed = Mock()
    service.visualization.subscribe("saliency_changed", changed)
    setter = Mock(wraps=manager.set_saliency_params)
    monkeypatch.setattr(manager, "set_saliency_params", setter)

    with pytest.raises(ResourceConfirmationRequiredError) as raised:
        service.handle_saliency(command, state)
    challenge = _resource_challenge(raised.value)
    assert challenge.command_name == "saliency"
    assert probes.call_count == 1
    assert manager.get_saliency_params() is None
    changed.assert_not_called()
    setter.assert_not_called()

    approved = replace(
        command,
        resource_preflight_confirmed=True,
        resource_preflight_token=challenge.challenge_id,
    )
    _, diagnostics = _expect_payload(service.handle_saliency(approved, state))
    assert probes.call_count == 2
    assert diagnostics["resource_preflight"]["risk_level"] == risk
    assert diagnostics["resource_preflight"]["confirmation_receipt_reused"] is True
    assert manager.get_saliency_params() == expected
    changed.assert_called_once_with()

    with pytest.raises(ResourceConfirmationRequiredError) as replayed:
        service.handle_saliency(replace(approved), state)
    assert _resource_challenge(replayed.value).challenge_id != challenge.challenge_id
    assert probes.call_count == 3
    assert manager.get_saliency_params() == expected
    changed.assert_called_once_with()
    setter.assert_called_once_with(expected)


@pytest.mark.parametrize(
    "case", ["tokenless", "mismatched", "expired", "changed-warning"]
)
def test_analysis_service_rejects_invalid_saliency_confirmation(monkeypatch, case):
    now = [100.0]
    if case == "expired":
        monkeypatch.setattr(saliency_resource.time, "monotonic", lambda: now[0])
    service = _service()
    setter = Mock(wraps=service.visualization.set_saliency_params)
    monkeypatch.setattr(service.visualization, "set_saliency_params", setter)
    state = _state(has_trainer=True, finished_runs=1)
    _warning_ram(monkeypatch)
    with pytest.raises(ResourceConfirmationRequiredError) as initial:
        service.handle_saliency(SaliencyCommand(method="Gradient"), state)
    first = _resource_challenge(initial.value)
    if case == "expired":
        now[0] += 121.0
    elif case == "changed-warning":
        stub_system_ram(monkeypatch, available=116 * 1024**2)
    command = SaliencyCommand(
        method="SmoothGrad" if case == "mismatched" else "Gradient",
        params={"nt_samples": 2} if case == "mismatched" else {},
        resource_preflight_confirmed=True,
        resource_preflight_token=None if case == "tokenless" else first.challenge_id,
    )
    with pytest.raises(ResourceConfirmationRequiredError) as raised:
        service.handle_saliency(command, state)
    replacement = _resource_challenge(raised.value)
    assert replacement.command_name == "saliency"
    assert replacement.challenge_id != first.challenge_id
    assert (replacement.scope_fingerprint != first.scope_fingerprint) is (
        case in {"mismatched", "changed-warning"}
    )
    assert service.visualization.get_saliency_params() is None
    setter.assert_not_called()


def test_analysis_service_allows_safe_saliency_without_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    state = _state(has_trainer=True, finished_runs=1)
    stub_system_ram(monkeypatch)

    _message, diagnostics = _expect_payload(
        service.handle_saliency(SaliencyCommand(method="Gradient"), state)
    )

    assert service.visualization.get_saliency_params() is not None
    assert diagnostics["resource_preflight"]["risk_level"] == "safe"
    assert diagnostics["resource_preflight"]["confirmation_receipt_reused"] is False
    assert "confirmation_challenge" not in diagnostics["resource_preflight"]


@pytest.mark.parametrize("context_failure", [False, True])
def test_blocked_saliency_cannot_reach_evaluator(monkeypatch, context_failure):
    runtime = _runtime()
    if context_failure:
        runtime.resource_context.side_effect = RuntimeError("resource snapshot failed")
    else:
        stub_system_ram(monkeypatch, available=0)
    service = _service(training_runtime=runtime)
    setter = Mock(side_effect=AssertionError("unexpected saliency evaluation"))
    monkeypatch.setattr(service.visualization, "set_saliency_params", setter)
    state = _state(has_trainer=True, finished_runs=1)
    with pytest.raises(PreconditionError) as raised:
        service.handle_saliency(SaliencyCommand(method="Gradient"), state)

    setter.assert_not_called()
    if context_failure:
        assert "current dataset, model, and training settings" in str(raised.value)
        assert raised.value.diagnostics["resource_preflight"] == {
            "operation": "saliency_recomputation",
            "risk_level": "blocking",
            "reason": "resource_context_read_failed",
            "error_type": "RuntimeError",
        }
    else:
        preflight = ResourcePreflightView.from_diagnostics(raised.value.diagnostics)
        assert preflight is not None
        assert preflight.risk_level == "blocking"
        assert preflight.challenge is None


@pytest.mark.parametrize("samples", [5, 2.0], ids=["lossy", "coerced"])
def test_analysis_service_rejects_unverified_saliency_readback(monkeypatch, samples):
    manager = TrainingManager()
    service = _service(manager=manager)

    def corrupt_readback():
        params = manager.get_saliency_params()
        smooth = {**params["SmoothGrad"], "nt_samples": samples}
        if samples == 5:
            smooth["nt_samples_batch_size"] = None
        return {**params, "SmoothGrad": smooth}

    monkeypatch.setattr(service.visualization, "get_saliency_params", corrupt_readback)
    command = SaliencyCommand(
        method="SmoothGrad",
        params={"nt_samples": 2, "nt_samples_batch_size": 1, "stdevs": 1.0},
    )
    with pytest.raises(ValueError, match="could not be verified"):
        service.handle_saliency(command, _state(has_trainer=True, finished_runs=1))


def test_analysis_service_rejects_automatic_scheduler_noop_with_terminal_status() -> (
    None
):
    service = _service()
    state = _state(has_trainer=True, finished_runs=1)
    with (
        stale_schedule("missing-trainer") as target,
        pytest.raises(PreconditionError) as raised,
    ):
        service.handle_saliency(recommended_saliency_command(), state)
    assert_stale_schedule(target, str(raised.value), raised.value.diagnostics)


def test_analysis_service_settings_params_select_only_advanced_methods() -> None:
    state = _state(saliency_available=False, saliency_configured=False, finished_runs=1)
    service = _service()

    _message, saliency = _expect_payload(
        service.handle_saliency(
            SaliencyCommand(
                params={
                    "SmoothGrad": {"nt_samples": 3},
                    "SmoothGrad_Squared": {"nt_samples": 3},
                    "VarGrad": {"nt_samples": 3},
                },
            ),
            state,
        ),
    )

    assert saliency["payload_type"] == "saliency_configuration"
    assert saliency["params"]["_methods"] == [
        "SmoothGrad",
        "SmoothGrad_Squared",
        "VarGrad",
    ]
    assert service.visualization.get_saliency_params() is not None
    assert service.visualization.get_saliency_params()["_methods"] == [
        "SmoothGrad",
        "SmoothGrad_Squared",
        "VarGrad",
    ]


def test_analysis_service_reports_saliency_configuration_readiness(monkeypatch) -> None:
    state = _state(
        has_model=False,
        has_training_option=False,
        has_trainer=False,
    )
    service = _service()
    setter = Mock(wraps=service.visualization.set_saliency_params)
    monkeypatch.setattr(service.visualization, "set_saliency_params", setter)

    _message, saliency = _expect_payload(service.saliency_summary(state))

    assert saliency["payload_type"] == "saliency_summary"
    assert saliency["configure_available"] is False
    assert saliency["configure_reasons"] == [
        "Select a model and training settings before configuring saliency."
    ]
    command = SaliencyCommand(method="Gradient")
    with pytest.raises(PreconditionError) as blocked:
        service.handle_saliency(command, state)
    assert str(blocked.value) == saliency["configure_reasons"][0]
    setter.assert_not_called()

    service.handle_saliency(command, _state())
    setter.assert_called_once()


def test_analysis_service_reports_montage_setup_without_plot_views() -> None:
    state = _state()
    service = _service()

    _message, visualize = _expect_payload(
        service.handle_visualize(VisualizeCommand(view="summary"), state),
    )

    assert visualize["payload_type"] == "visualization_summary"
    assert visualize["available"] is True
    assert visualize["available_views"] == ["montage setup"]
    assert visualize["plot_views_available"] is False


@pytest.mark.parametrize("preparation", ["not_applicable", "pending"])
def test_summary_explains_missing_channel_positions(preparation):
    state = _state(
        saliency_available=True,
        saliency_configured=True,
        finished_runs=1,
        montage_available=False,
        channel_positions_available=False,
        montage_preparation_state=preparation,
    )
    service = _service()
    _, summary = _expect_payload(
        service.handle_visualize(VisualizeCommand(view="summary"), state)
    )
    assert "saliency map" in summary["available_views"]
    for view, layout in [
        ("3D plot", "a 3D Electrode Layout"),
        ("topographic map", "Electrode Layout"),
    ]:
        assert view not in summary["available_views"]
        reason = (
            "Preparing electrode positions..."
            if preparation == "pending"
            else f"Configure {layout} in Dataset before opening the {view}."
        )
        assert summary["blocked_views"][view] == [reason]


def test_analysis_service_returns_only_detached_visualization_summary(
    monkeypatch,
) -> None:
    state = _state(saliency_available=True, saliency_configured=True, finished_runs=1)
    service = _service(plans=[EvaluationPlan([], name="Plan A")])

    average = Mock()
    monkeypatch.setattr(
        service.visualization, "get_averaged_record", average, raising=False
    )
    _message, diagnostics = _expect_payload(
        service.handle_visualize(VisualizeCommand(view="summary"), state),
    )

    assert diagnostics["trainer_count"] == 1
    assert "trainer_objects" not in diagnostics
    assert "averaged_records" not in diagnostics
    average.assert_not_called()


def test_analysis_service_does_not_define_live_object_projection_helpers() -> None:
    assert not hasattr(AnalysisCommandService, "_averaged_record")
