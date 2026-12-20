"""Application boundary: analysis behavior."""

from __future__ import annotations

import gc
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import torch

from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _mark_training_completed,
    _paused_command,
    _positive_epoch_data,
    _RecoveryBlockingPlan,
    _saliency_recompute_service,
    _valid_training_option,
)
from tests.unit.backend.application.prepared_command_checks import (
    assert_unlocked,
    cancel_promptly,
    retry_after_cancel,
)
from tests.unit.backend.resource_fixtures import stub_system_ram
from tests.unit.backend.training.plan_fixtures import prediction_record, tiny_cpu_plan
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationService,
    ClearTrainingHistoryCommand,
    CommandName,
    ConfigureTrainingCommand,
    ErrorType,
    EvaluateCommand,
    NewSessionCommand,
    QueryStateCommand,
    SaliencyCommand,
    ScanSourceCommand,
    StopTrainingCommand,
    VisualizeCommand,
)
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.evaluation_render import (
    EvaluationModelSummaryPreparation,
    EvaluationPlanIdentity,
    EvaluationSummaryIdentity,
    build_prepared_evaluation_model_summary,
)
from XBrainLab.backend.application.owned_work import (
    OwnedWorkPhase,
)
from XBrainLab.backend.application.state import (
    ActiveTrainingSnapshot,
    ApplicationStateSnapshot,
    EvaluationStateSnapshot,
    TrainingStateSnapshot,
)
from XBrainLab.backend.model_base.EEGNet import EEGNet
from XBrainLab.backend.saliency import attribution
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.record import (
    EvalRecord,
)
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    TrainingOutcomeState,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder

from .analysis_data import (
    analysis_dataset,
    assert_stale_schedule,
    expected_plan,
    recommended_saliency_command,
    stale_schedule,
)

TRAINING_ACTIVE_SALIENCY_REASON = (
    "Wait for training to finish before configuring saliency."
)


STALE_SALIENCY_MESSAGE = (
    "Training or evaluation state changed during saliency recomputation. "
    "No saliency changes were applied; retry after training is idle."
)


SALIENCY_OOM_MESSAGE = (
    "Not enough GPU memory to recompute saliency. Existing evaluation results "
    "were kept. Reduce the selected saliency methods or sample count, then retry."
)


def _configure_eegnet(service):
    service.study.training_manager.apply_configuration(
        model_holder=ModelHolder(EEGNet, {}),
        training_option=_valid_training_option(),
    )


@pytest.fixture
def service():
    with closing(ApplicationService()) as app:
        yield app


@pytest.fixture
def eegnet(service):
    _configure_eegnet(service)
    return service


@pytest.fixture
def recomputation(tmp_path):
    scenario = _saliency_recompute_service(tmp_path)
    with closing(scenario[0]):
        yield scenario


def _evaluated_plan(tmp_path, name):
    plan = tiny_cpu_plan(tmp_path, name)
    [run] = plan.get_plans()
    run.epoch = plan.option.epoch
    run.eval_record = prediction_record(
        np.array([0, 1]), np.array([[0.8, 0.2], [0.1, 0.9]]), split="test"
    )
    assert run.is_finished()
    return plan


def test_publication_reads_each_plan_once_for_evaluation_and_history(
    service, tmp_path, monkeypatch
):
    plans = [_evaluated_plan(tmp_path, name) for name in ("A", "B")]
    run = plans[1].get_plans()[0]
    run.evaluation_records = {"test": run.eval_record}
    run.class_weighting = {"weights": [2.0]}
    service.study.training_manager.trainer = Trainer(plans)
    holders = MagicMock(wraps=service.training_runtime.training_plan_holders)
    monkeypatch.setattr(service.training_runtime, "training_plan_holders", holders)
    reads = [MagicMock(wraps=plan.get_plans) for plan in plans]
    for plan, read in zip(plans, reads, strict=True):
        monkeypatch.setattr(plan, "get_plans", read)

    state = service.get_state()
    publication = service.get_view_publication()
    assert publication.usable
    assert state.evaluation.finished_runs == 2
    first, second = publication.training_history
    assert first["identity"] == {"plan_index": 0, "run_index": 0}
    assert second["identity"] == {"plan_index": 1, "run_index": 0}
    assert first["metrics"]["test"]["accuracy"] == []
    assert second["metrics"]["test"]["accuracy"] == [100.0]
    run.class_weighting["weights"].clear()
    second["metrics"]["test"]["accuracy"].clear()
    committed = service.get_view_publication().training_history[1]
    assert committed["class_weighting"] == {"weights": [2.0]}
    assert committed["metrics"]["test"]["accuracy"] == [100.0]
    holders.assert_called_once_with()
    for read in reads:
        read.assert_called_once_with()


def test_evaluate_command_returns_typed_service_backed_summary(service, tmp_path):
    service.study.training_manager.trainer = Trainer(
        [_evaluated_plan(tmp_path, "Plan A")]
    )

    result = service.execute(EvaluateCommand())

    assert result.ok is True
    assert not hasattr(service, "evaluation")
    assert result.command_name == "evaluate"
    assert result.diagnostics["payload_type"] == "evaluation_summary"
    assert result.diagnostics["evaluation_publication_generation"] == (
        service.get_view_publication().generation
    )
    assert result.diagnostics["available"] is True
    assert result.diagnostics["plan_count"] == 1
    assert result.diagnostics["plans"] == [expected_plan()]
    assert "plan_objects" not in result.diagnostics
    assert result.diagnostics["training_read_verified"] is True
    assert isinstance(result.diagnostics["training_read_generation"], int)
    assert result.state.last_error is None


def test_model_summary_preserves_cpu_model_and_releases_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise the installed torchinfo on CPU-only CI as well as on GPU hosts.
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    model = torch.nn.Sequential(
        torch.nn.BatchNorm1d(2), torch.nn.Flatten(), torch.nn.Linear(32, 2)
    )
    model[0].eval()
    model_ref = weakref.ref(model)
    dataset = analysis_dataset()
    rng = torch.get_rng_state()
    result = build_prepared_evaluation_model_summary(
        EvaluationModelSummaryPreparation(
            identity=EvaluationSummaryIdentity(
                plan=EvaluationPlanIdentity(plan_index=0)
            ),
            selected_plan=None,
            dataset=dataset,
            model_instance=model,
        )
    )
    assert "Total params: 70" in result.text
    assert model.training and not model[0].training
    assert next(model.parameters()).device.type == "cpu"
    assert torch.get_rng_state().equal(rng)
    del model
    gc.collect()
    assert model_ref() is None


@pytest.fixture
def summary_study(tmp_path: Path):
    plan = _evaluated_plan(tmp_path, "Plan A")
    study = Study()
    study.training_manager.trainer = Trainer([plan])
    service = ApplicationService(study)
    command = EvaluateCommand(
        summary_identity=EvaluationSummaryIdentity(
            plan=EvaluationPlanIdentity(plan_index=0)
        )
    )
    try:
        yield service, command, plan
    finally:
        service.close()


def test_model_summary_shutdown_cancel_is_terminal_and_retryable(
    monkeypatch: pytest.MonkeyPatch,
    summary_study,
) -> None:
    service, command, _ = summary_study
    summary_started = Event()
    release_summary = Event()
    summary_calls = 0

    def blocked_summary(*_args: Any, **_kwargs: Any) -> str:
        nonlocal summary_calls
        summary_calls += 1
        if summary_calls == 1:
            summary_started.set()
            assert release_summary.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return "Model summary"

    monkeypatch.setattr("torchinfo.summary", blocked_summary)
    operation = service.begin_owned_operation(command)
    before = service.get_view_publication()
    with _paused_command(
        service,
        command,
        operation,
        started=summary_started,
        release=release_summary,
        name="model-summary-shutdown-cancel",
    ) as results:
        assert service.get_owned_operation(operation.operation_id).stage == (
            "Building detailed model summary"
        )

        assert_unlocked(service)
        started_at = time.monotonic()
        stop_result = service.execute(StopTrainingCommand())
        stop_elapsed = time.monotonic() - started_at
        assert stop_elapsed < 0.1
        assert stop_result.ok

        cancel_promptly(service, operation)
        started_at = time.monotonic()
        service.request_shutdown_fence()
        fence_elapsed = time.monotonic() - started_at

    assert fence_elapsed < 0.1
    assert len(results) == 1
    cancelled = results[0]
    assert cancelled.error_type is ErrorType.CANCELLED
    assert cancelled.diagnostics["operation_cancelled"] is True
    assert "model_summary" not in cancelled.diagnostics
    assert service.get_view_publication() == before
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.CANCELLED
    )

    assert service.release_shutdown_fence()
    retried = retry_after_cancel(service, command)
    assert retried.diagnostics["model_summary"]["text"] == "Model summary"
    assert summary_calls == 2


def test_model_summary_model_construction_does_not_hold_command_lock(
    monkeypatch: pytest.MonkeyPatch,
    summary_study,
) -> None:
    model = torch.nn.Identity()
    constructor_started = Event()
    release_constructor = Event()

    def build_model(_args: dict[str, int]) -> Any:
        constructor_started.set()
        assert release_constructor.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return model

    service, command, plan = summary_study
    monkeypatch.setattr(plan.model_holder, "get_model", build_model)
    monkeypatch.setattr("torchinfo.summary", lambda *_args, **_kwargs: "Summary")
    operation = service.begin_owned_operation(command)
    with _paused_command(
        service,
        command,
        operation,
        started=constructor_started,
        release=release_constructor,
        name="model-summary-construction-lock-boundary",
    ) as results:
        assert_unlocked(service)

    assert len(results) == 1
    assert results[0].ok
    assert results[0].diagnostics["model_summary"]["text"] == "Summary"


def test_replaced_summary_target_takes_priority_over_inspection_error(
    monkeypatch, summary_study
):
    service, command, _ = summary_study

    def replace_then_fail(preparation):
        preparation.selected_plan.model_holder = SimpleNamespace()
        raise RuntimeError("obsolete inspection error")

    monkeypatch.setattr(
        "XBrainLab.backend.application.analysis_service.build_prepared_evaluation_model_summary",
        replace_then_fail,
    )
    result = service.execute(command)

    assert result.error_type is ErrorType.PRECONDITION
    assert result.diagnostics["stale_evaluation_summary"]
    assert "obsolete inspection error" not in str(result.to_dict())
    assert service.get_state().last_error is None


@pytest.mark.parametrize("failure", ["generation", "catalog"])
def test_model_summary_requires_a_consistent_final_catalog(
    failure, monkeypatch, summary_study
):
    service, command, _ = summary_study
    monkeypatch.setattr("torchinfo.summary", lambda *_args, **_kwargs: "Summary")
    catalog = service.analysis._build_evaluation_catalog

    def interrupted_catalog(command, plans):
        if failure == "catalog":
            raise RuntimeError("Failed to read /private/subjects/secret.fif")
        value = catalog(command, plans)
        trainer = service.study.training_manager.trainer
        trainer.set_interrupt()
        trainer.clear_interrupt()
        return value

    with monkeypatch.context() as patch:
        patch.setattr(
            service.analysis, "_build_evaluation_catalog", interrupted_catalog
        )
        result = service.execute(command)

    assert result.failed
    assert result.diagnostics["state_preserved"]
    assert "model_summary" not in result.diagnostics
    assert service.get_state().last_error is None
    if failure == "generation":
        assert result.diagnostics["training_state_changed"]
        assert result.diagnostics["retryable"]
    else:
        assert result.diagnostics["read_only_query"]
        assert result.error_type is ErrorType.INTERNAL
        assert "/private/subjects" not in result.message
    assert service.execute(command).diagnostics["model_summary"]["text"] == "Summary"


@pytest.mark.parametrize(
    "query", ["evaluate", "model_summary", "visualize", "training_history"]
)
@pytest.mark.parametrize("during", ["policy", "read"])
def test_query_rejects_training_generation_change(
    service, query, during, tmp_path, monkeypatch
):
    trainer = Trainer([])
    service.study.training_manager.trainer = trainer
    if query in {"model_summary", "evaluate"}:
        trainer.add_training_plan_holders([_evaluated_plan(tmp_path, "Plan A")])
    if query == "training_history":
        command = QueryStateCommand(query="training_history")
        owner, method = service.state_snapshot, "training_history"
    elif query == "model_summary":
        command = EvaluateCommand(
            summary_identity=EvaluationSummaryIdentity(
                plan=EvaluationPlanIdentity(plan_index=0)
            )
        )
        owner, method = service.analysis, "prepare_evaluate"
    elif query == "evaluate":
        command = EvaluateCommand()
        owner, method = service.analysis, "handle_evaluate"
    else:
        service.study.data_manager.epoch_data = _positive_epoch_data()
        _configure_eegnet(service)
        command = VisualizeCommand(view="summary")
        owner, method = service.analysis, "handle_visualize"
    if during == "policy":
        owner, method = service, "_ensure_command_allowed"
    read = getattr(owner, method)

    def advance_training(*args, **kwargs):
        result = read(*args, **kwargs)
        trainer.set_interrupt()
        trainer.clear_interrupt()
        return result

    monkeypatch.setattr(owner, method, advance_training)
    result = service.execute(command)
    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.recoverable is True
    assert result.diagnostics["training_state_changed"] is True


def test_reentrant_command_cannot_relabel_a_completed_catalog(
    service, tmp_path, monkeypatch
):
    service.study.training_manager.trainer = Trainer(
        [_evaluated_plan(tmp_path, "Original")]
    )
    service.get_state()
    initial = service.get_view_publication()
    evaluate = service.analysis.handle_evaluate

    def evaluate_then_scan(command):
        catalog = evaluate(command)
        # A nested write publishes a new error without changing the trainer.
        service.execute(ScanSourceCommand(source_path=str(tmp_path / "missing.fif")))
        return catalog

    monkeypatch.setattr(service.analysis, "handle_evaluate", evaluate_then_scan)
    result = service.execute(EvaluateCommand())
    current = service.get_view_publication()

    assert current.generation > initial.generation
    assert current.state.last_error is not None
    assert result.ok and result.state == initial.state
    assert result.diagnostics["evaluation_publication_generation"] == initial.generation


def test_evaluation_catalog_keeps_the_generation_read_under_command_lock(
    service,
    tmp_path,
) -> None:
    """A later mutation must not relabel an older Evaluation catalog."""
    service.study.training_manager.trainer = Trainer(
        [_evaluated_plan(tmp_path, "Old plan")]
    )

    delivered = Event()
    resume = Event()
    before_generation = service.get_view_publication().generation

    def pause_first_delivery(_publication):
        if not delivered.is_set():
            delivered.set()
            assert resume.wait(timeout=THREAD_WATCHDOG_SECONDS)

    service.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, pause_first_delivery)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(service.execute, EvaluateCommand())
        try:
            assert delivered.wait(timeout=THREAD_WATCHDOG_SECONDS)
            clear_result = service.execute(ClearTrainingHistoryCommand(confirmed=True))
            after_generation = service.get_view_publication().generation
        finally:
            resume.set()
        evaluate_result = future.result(timeout=THREAD_WATCHDOG_SECONDS)

    assert clear_result.ok is True
    assert after_generation > before_generation
    assert evaluate_result.ok is True
    assert evaluate_result.diagnostics["plans"][0]["name"] == "Old plan"
    catalog_generation = evaluate_result.diagnostics[
        "evaluation_publication_generation"
    ]
    assert before_generation <= catalog_generation < after_generation


def test_visualize_and_saliency_commands_return_typed_query_payloads(service):
    service.study.data_manager.epoch_data = _positive_epoch_data()
    _configure_eegnet(service)

    visualize = service.execute(VisualizeCommand(view="summary"))
    saliency = service.execute(SaliencyCommand())

    assert visualize.ok is True
    assert visualize.command_name == "visualize"
    assert visualize.diagnostics["payload_type"] == "visualization_summary"
    assert visualize.diagnostics["visualization_publication_generation"] == (
        service.get_view_publication().generation
    )
    assert visualize.diagnostics["available"] is True
    assert "available_views" in visualize.diagnostics
    assert saliency.ok is True
    assert saliency.command_name == "saliency"
    assert saliency.diagnostics["payload_type"] == "saliency_summary"
    assert saliency.diagnostics["action"] == "query"
    assert saliency.diagnostics["saliency_configured"] is False


@pytest.mark.parametrize(
    ("command", "method"),
    [
        (SaliencyCommand(params={"method": "Gradient"}), "Gradient"),
        (
            SaliencyCommand(
                method="SmoothGrad",
                params={"nt_samples": 2, "nt_samples_batch_size": 1, "stdevs": 1.0},
            ),
            "SmoothGrad",
        ),
    ],
)
def test_saliency_configuration_commits_exact_parameters(eegnet, command, method):
    result = eegnet.execute(command)
    assert result.ok is True
    assert result.changed_state.visualization_changed is True
    assert result.diagnostics["action"] == "configure"
    assert result.diagnostics["saliency_configured"] is True
    assert result.diagnostics["saliency_available"] is False
    assert result.diagnostics["requested_method"] == method
    params = result.diagnostics["params"]
    assert params == result.state.visualization.saliency_params
    assert params["_methods"] == [method]
    assert {"SmoothGrad", "SmoothGrad_Squared", "VarGrad"}.issubset(params)
    assert params["SmoothGrad_Squared"] == {
        "nt_samples": 5,
        "nt_samples_batch_size": None,
        "stdevs": 1.0,
    }
    if method == "SmoothGrad":
        assert params["SmoothGrad"] == {
            "nt_samples": 2,
            "nt_samples_batch_size": 1,
            "stdevs": 1.0,
        }


@pytest.mark.parametrize("persistent", [False, True])
def test_manual_saliency_configuration_retries_failed_view_delivery_once(
    eegnet, persistent
):
    error = RuntimeError("visualization observer failure")
    observer = MagicMock(side_effect=[error, error if persistent else None])
    eegnet.visualization.subscribe("saliency_changed", observer)
    result = eegnet.execute(SaliencyCommand(params={"method": "Gradient"}))
    assert result.ok is True
    assert observer.call_count == 2
    if persistent:
        assert result.diagnostics["view_notification_retry_attempted"] is True
        assert result.diagnostics["view_notification_delivered"] is False
        assert (
            "rejected both delivery attempts"
            in result.diagnostics["view_refresh_error"]
        )


def test_second_saliency_edit_is_rejected_before_queued_notifications(
    eegnet, monkeypatch
):
    started, release = Event(), Event()
    apply = eegnet.study.training_manager.set_saliency_params

    def paused(params):
        started.set()
        assert release.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return apply(params)

    monkeypatch.setattr(eegnet.study.training_manager, "set_saliency_params", paused)
    command = SaliencyCommand(params={"method": "Gradient"})
    with _paused_command(
        eegnet,
        command,
        eegnet.begin_owned_operation(command),
        started=started,
        release=release,
    ) as results:
        conflict = eegnet.execute(command)
        assert conflict.error_type is ErrorType.PRECONDITION
        assert conflict.diagnostics["application_busy"]
        assert eegnet.execute(QueryStateCommand()).state == conflict.state

    assert results[0].ok
    assert eegnet.execute(command).ok


def test_saliency_schedule_rejection_is_a_failed_command_result(eegnet):
    with stale_schedule("retired-trainer") as target:
        result = eegnet.execute(recommended_saliency_command())
    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.recoverable is True
    assert_stale_schedule(target, result.message, result.diagnostics)
    assert (
        eegnet.study.training_manager.get_post_training_saliency_status()
        == target.schedule_outcome.status
    )


@contextmanager
def _pause_saliency(service):
    """Hold the real calculation until the caller checks admission or cancellation."""
    started, release, finished = Event(), Event(), Event()
    compute = attribution.evaluate_with_saliency

    def evaluate(*args, **kwargs):
        started.set()
        try:
            assert release.wait(THREAD_WATCHDOG_SECONDS)
            return compute(*args, **kwargs)
        finally:
            finished.set()

    with patch.object(attribution, "evaluate_with_saliency", evaluate):
        try:
            yield started, release, finished
        finally:
            release.set()
            assert service.wait_for_background_tasks(timeout=THREAD_WATCHDOG_SECONDS)
            assert service.owned_work.wait_for_idle(timeout=THREAD_WATCHDOG_SECONDS)


def test_explicit_saliency_compute_runs_outside_shared_command_lock(recomputation):
    service, trainer, *_ = recomputation
    _mark_training_completed(trainer)
    with _pause_saliency(service) as (started, _, _):
        result = service.execute(recommended_saliency_command())
        assert result.ok and result.diagnostics["action"] == "schedule"
        assert started.wait(THREAD_WATCHDOG_SECONDS)
        assert_unlocked(service)
    assert service.training_runtime.saliency_status().phase is (
        PostTrainingSaliencyPhase.SUCCEEDED
    )


@pytest.mark.parametrize("bulk", [False, True])
def test_explicit_saliency_operation_cancel_is_immediate_and_terminal(
    bulk, recomputation
):
    service, trainer, _, record, old_eval_record = recomputation
    _mark_training_completed(trainer)
    command = recommended_saliency_command()
    operation = service.begin_owned_operation(command)
    queued = service.begin_owned_operation(command)
    with ThreadPoolExecutor(max_workers=1) as worker, _pause_saliency(service) as pause:
        started, release_compute, compute_finished = pause
        result = service.execute(command, operation_id=operation.operation_id)
        assert result.ok and result.diagnostics["operation_phase"] == "running"
        assert started.wait(THREAD_WATCHDOG_SECONDS)
        generation = service.training_runtime.saliency_status().generation
        configuration = service.execute(ConfigureTrainingCommand(model_name="EEGNet"))
        assert configuration.error_type is ErrorType.PRECONDITION
        assert "Saliency" in configuration.message
        assert service.execute(SaliencyCommand()).ok
        service.training_runtime.cancel_saliency_job(expected_generation=generation - 1)
        assert service.training_runtime.saliency_status().generation == generation
        with pytest.raises(PreconditionError, match="Saliency"):
            service.begin_owned_operation(command)
        assert service.cancel_owned_operation(queued.operation_id)
        assert (
            service.execute(command, operation_id=queued.operation_id).error_type
            is ErrorType.CANCELLED
        )
        assert not service.training_runtime.saliency_status().phase.terminal

        if bulk:
            cancelled_ids = worker.submit(service.cancel_all_owned_operations)
            assert operation.operation_id in cancelled_ids.result(
                THREAD_WATCHDOG_SECONDS
            )
        else:
            single = worker.submit(
                service.cancel_owned_operation, operation.operation_id
            )
            assert single.result(THREAD_WATCHDOG_SECONDS) is True
        assert not release_compute.is_set()
        assert not compute_finished.is_set()
        snapshot = service.get_owned_operation(operation.operation_id)
        assert snapshot.phase is OwnedWorkPhase.CANCELLING
        assert snapshot.cancel_requested is True
        cancelled = service.training_runtime.saliency_status()
        for request in (command, ConfigureTrainingCommand(model_name="EEGNet")):
            rejected = service.execute(request)
            assert rejected.diagnostics["application_busy"]
            assert service.training_runtime.saliency_status() == cancelled
        summary = service.execute(SaliencyCommand())
        assert summary.ok and not summary.diagnostics["configure_available"]
        assert summary.diagnostics["configure_reasons"] == [rejected.message]

    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.CANCELLED
    )
    assert record.eval_record is old_eval_record
    assert service.execute(SaliencyCommand()).diagnostics["configure_available"]


def test_saliency_configuration_is_blocked_while_training_but_query_remains_usable(
    service,
):
    study = service.study
    plan = _RecoveryBlockingPlan()
    trainer = Trainer([cast(TrainingPlanHolder, plan)])
    study.training_manager.trainer = trainer
    trainer.run(interact=True)
    assert plan.started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    service.get_state()

    try:
        assert not service.get_capabilities().get(CommandName.NEW_SESSION).available
        reset = service.execute(NewSessionCommand(confirmed=True))
        assert reset.error_type is ErrorType.PRECONDITION
        assert trainer.is_running()
        policy = service.get_capabilities().get(CommandName.SALIENCY)
        configured = service.execute(SaliencyCommand(method="Gradient"))
        queried = service.execute(SaliencyCommand())
    finally:
        trainer.stop(wait_timeout=THREAD_WATCHDOG_SECONDS)

    assert policy.available is False
    assert policy.reasons == [TRAINING_ACTIVE_SALIENCY_REASON]
    assert configured.failed is True
    assert configured.error_type == ErrorType.PRECONDITION
    assert configured.recoverable is True
    assert configured.message == TRAINING_ACTIVE_SALIENCY_REASON
    assert study.training_manager.saliency_params is None
    assert queried.ok is True
    assert queried.diagnostics["action"] == "query"
    assert queried.diagnostics["configure_available"] is False
    assert queried.diagnostics["configure_reasons"] == [TRAINING_ACTIVE_SALIENCY_REASON]


@pytest.mark.parametrize("stage", ["no-target", "tracked", "untracked", "publish"])
def test_saliency_stale_prepare_returns_retryable_precondition_without_commit(
    monkeypatch, stage, recomputation
):
    service, trainer, holder, record, old_eval_record = recomputation
    manager = service.study.training_manager
    old_manager_params = manager.saliency_params
    old_holder_params = holder.saliency_params
    epochs = holder.dataset.get_epoch_data()
    test_mask = holder.dataset.test_mask
    labels = epochs.get_label_list_by_mask(test_mask)
    # Keep split and predictions fixed so only the record identity goes stale.
    newer_eval_record = prediction_record(labels, np.eye(2)[labels], split="test")
    prepared_eval_record = EvalRecord(
        labels,
        np.eye(2)[labels],
        {
            index: np.ones_like(epochs.get_data()[test_mask][labels == index])
            for index in (0, 1)
        },
        {},
        {},
        {},
        {},
        evaluation_split="test",
    )
    generation_before = trainer.get_state_generation()
    observed = []

    def replace_evaluation():
        if stage == "tracked":
            record.set_evaluation_records(
                {"test": newer_eval_record}, primary_split="test"
            )
        else:
            record.eval_record = newer_eval_record
        observed.append(trainer.get_state_generation())

    def invalidate_target(*args, **kwargs):
        replace_evaluation()
        return None, None

    @contextmanager
    def invalidate_before_publish(*args, **kwargs):
        replace_evaluation()
        yield True

    def evaluate(*args, **kwargs):
        if stage in ("tracked", "untracked"):
            replace_evaluation()
        return prepared_eval_record

    if stage == "no-target":
        monkeypatch.setattr(holder, "get_eval_pair", invalidate_target)
    elif stage == "publish":
        monkeypatch.setattr(
            trainer._state_tracker, "mutation_if_current", invalidate_before_publish
        )
    monkeypatch.setattr(attribution, "evaluate_with_saliency", evaluate)

    result = service.execute(SaliencyCommand(method="Gradient"))
    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.recoverable is True
    assert result.message == STALE_SALIENCY_MESSAGE
    assert result.diagnostics["retryable"] is True
    assert result.diagnostics["stale_saliency_update"] is True
    assert result.diagnostics["state_preserved"] is True
    assert result.changed_state.error_changed is True
    assert result.changed_state.evaluation_changed is False
    assert result.changed_state.visualization_changed is False
    assert manager.saliency_params is old_manager_params
    assert holder.saliency_params is old_holder_params
    assert record.eval_record is newer_eval_record
    assert record.eval_record is not old_eval_record
    assert record.eval_record is not prepared_eval_record
    assert observed == [generation_before + (2 if stage == "tracked" else 0)]
    assert trainer.get_state_generation() == observed[0]


@pytest.mark.parametrize("oom", [False, True], ids=["kernel", "cuda-oom"])
def test_saliency_failure_preserves_existing_evaluation_and_settings(
    oom, recomputation
):
    service, trainer, holder, record, old_eval_record = recomputation
    manager = service.study.training_manager
    old_manager_params = manager.saliency_params
    old_holder_params = holder.saliency_params
    generation_before = trainer.get_state_generation()
    error = (
        torch.cuda.OutOfMemoryError("CUDA out of memory in saliency")
        if oom
        else RuntimeError("saliency kernel failed")
    )
    with (
        patch.object(attribution, "evaluate_with_saliency", side_effect=error),
        patch("XBrainLab.backend.training.manager.release_cuda_cache") as release_cache,
    ):
        result = service.execute(SaliencyCommand(method="Gradient"))
    assert result.failed is True
    assert result.recoverable is oom
    assert manager.saliency_params is old_manager_params
    assert holder.saliency_params is old_holder_params
    assert record.eval_record is old_eval_record
    assert trainer.get_state_generation() == generation_before
    if oom:
        assert result.error_type == ErrorType.VISUALIZATION
        assert result.message == SALIENCY_OOM_MESSAGE
        assert result.diagnostics["retryable"] is True
        assert result.diagnostics["resource"] == "cuda_memory"
        assert result.diagnostics["operation"] == "saliency_recomputation"
        assert result.diagnostics["state_preserved"] is True
        assert result.changed_state.error_changed is True
        assert result.changed_state.evaluation_changed is False
        assert result.changed_state.visualization_changed is False
        release_cache.assert_called_once_with(torch)
    else:
        assert result.error_type is ErrorType.INTERNAL
        assert result.message == "saliency kernel failed"
        assert result.diagnostics["exception_type"] == "RuntimeError"
        assert "stale_saliency_update" not in result.diagnostics
        release_cache.assert_not_called()


def test_oversized_saliency_is_rejected_before_evaluator(
    monkeypatch: pytest.MonkeyPatch, recomputation
) -> None:
    service, _trainer, holder, _record, _old_eval_record = recomputation
    holder.dataset = analysis_dataset((64, 128, 4096))
    # Resource admission must work from metadata before samples are available.
    epoch = holder.dataset.get_epoch_data()
    epoch.data = SimpleNamespace(shape=epoch.data.shape, nbytes=epoch.data.nbytes)
    stub_system_ram(monkeypatch, available=2 * 1024**3, total=4 * 1024**3)

    with patch.object(
        attribution,
        "evaluate_with_saliency",
        side_effect=AssertionError("evaluator crossed saliency admission"),
    ) as evaluator:
        result = service.execute(
            SaliencyCommand(
                method="SmoothGrad",
                params={"nt_samples": 512},
            )
        )

    assert result.failed
    assert result.error_type == ErrorType.PRECONDITION
    assert result.recoverable
    assert "saliency" in result.message.lower()
    assert "ram" in result.message.lower()
    assert result.diagnostics["resource_preflight"]["risk_level"] == "blocking"
    evaluator.assert_not_called()


def test_reconfiguring_saliency_marks_visualization_changed(eegnet):
    for samples in (2, 7):
        result = eegnet.execute(
            SaliencyCommand(method="SmoothGrad", params={"nt_samples": samples})
        )
        assert result.ok is True
        assert result.changed_state.visualization_changed is True
        assert (
            result.state.visualization.saliency_params["SmoothGrad"]["nt_samples"]
            == samples
        )


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("IntegratedGradients", None),
        ("Gradient", {"nt_samples": 2}),
    ],
)
def test_saliency_command_returns_typed_validation_failure_for_unsupported_request(
    eegnet,
    method: str,
    params: dict[str, object] | None,
) -> None:
    result = eegnet.execute(SaliencyCommand(method=method, params=params))

    assert result.failed is True
    assert result.error_type == ErrorType.VALIDATION
    assert result.state.visualization.saliency_configured is False
    assert result.state.visualization.saliency_params == {}


@pytest.mark.parametrize(
    ("name", "command"),
    [
        (CommandName.EVALUATE, EvaluateCommand()),
        (
            CommandName.CLEAR_TRAINING_HISTORY,
            ClearTrainingHistoryCommand(confirmed=True),
        ),
    ],
)
def test_empty_training_history_blocks_command(service, name, command):
    service.study.training_manager.trainer = Trainer([])
    assert service.get_capabilities().get(name).available is False
    result = service.execute(command)
    assert result.failed is True
    assert result.error_type == ErrorType.PRECONDITION


@pytest.mark.parametrize("earlier_success", [False, True])
def test_evaluation_depends_on_finished_history(earlier_success):
    count = 2 if earlier_success else 1
    training = TrainingStateSnapshot()
    if earlier_success:
        training = TrainingStateSnapshot(
            has_trainer=True,
            finished_run_count=1,
            terminal_outcome=TrainingTerminalOutcome(
                state=TrainingOutcomeState.FAILED, detail="later run failed"
            ),
        )
    state = replace(
        ApplicationStateSnapshot.empty(),
        pipeline_stage="trained" if earlier_success else "dataset_ready",
        evaluation=EvaluationStateSnapshot(
            available=earlier_success,
            total_plans=count,
            total_runs=count,
            finished_runs=int(earlier_success),
            metrics_available=earlier_success,
        ),
        training=training,
        active_training=ActiveTrainingSnapshot(has_trainer=True),
    )
    capability = build_capability_policy(state).get(CommandName.EVALUATE)
    assert capability.available is earlier_success
    if not earlier_success:
        assert capability.reasons == [
            "Complete at least one training run before evaluating results."
        ]


def test_reentrant_saliency_summary_uses_the_state_being_returned(recomputation):
    service, *_ = recomputation
    seen = []
    service.training.subscribe(
        "training_updated", lambda *_: seen.append(service.execute(SaliencyCommand()))
    )
    assert service.execute(ClearTrainingHistoryCommand(confirmed=True)).ok
    assert seen
    for result in seen:
        assert result.ok
        assert (
            result.diagnostics["finished_run_count"]
            == result.state.evaluation.finished_runs
            == 0
        )


def test_reentrant_reader_on_same_study_does_not_publish_pending_history_clear(
    tmp_path,
):
    writer, *_ = _saliency_recompute_service(tmp_path)
    reader = ApplicationService(writer.study)
    before = reader.get_view_publication()
    seen = []

    def inspect(*_):
        live = reader.get_state()
        published = reader.publication_lifecycle.publish_training_terminal_state()
        seen.append((live, reader.get_view_publication(), published))

    writer.training.subscribe("training_updated", inspect)
    try:
        assert before.state.evaluation.finished_runs == 1
        assert writer.execute(ClearTrainingHistoryCommand(confirmed=True)).ok
        assert seen
        for live, view, published in seen:
            assert live.evaluation.finished_runs == 0
            assert view == before
            assert not published
        assert reader.get_state().evaluation.finished_runs == 0
        assert reader.get_view_publication().generation > before.generation
    finally:
        reader.close()
        writer.close()
