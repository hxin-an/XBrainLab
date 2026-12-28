from __future__ import annotations

import logging
from dataclasses import replace
from threading import Event
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QSignalBlocker

from tests.unit.ui.evaluation_results import EvaluationResults, detached_render
from tests.unit.ui.publication_support import check_render_retry, detached_publication
from XBrainLab.backend.application import (
    ApplicationError,
)
from XBrainLab.backend.application.commands import EvaluateCommand
from XBrainLab.backend.application.evaluation_render import (
    EvaluationPlanIdentity,
    EvaluationSummaryIdentity,
)
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    ErrorSnapshot,
)
from XBrainLab.backend.application.view_publication import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
)
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyStatus,
    TrainingOutcomeState,
    TrainingReadBoundary,
    TrainingRunIdentity,
    TrainingStateToken,
    TrainingTerminalOutcome,
)
from XBrainLab.ui.panels.evaluation.panel import EvaluationPanel


def _publication(
    generation=4,
    *,
    revision=None,
    evaluation_marker=None,
    split_specification_fingerprint="split-specification-sha256",
    split_epoch_revision=3,
    trainer_identity="evaluation-publication-refresh",
    training_boundary_generation=0,
    last_error=None,
    post_training_saliency=None,
    **training_changes,
):
    """Keep data identity stable across updates unless a test changes it."""
    state = ApplicationStateSnapshot.empty()
    if post_training_saliency is not None:
        state = replace(
            state,
            visualization=replace(
                state.visualization, post_training_saliency=post_training_saliency
            ),
        )
    state = replace(
        state,
        dataset=replace(
            state.dataset,
            split_specification_fingerprint=split_specification_fingerprint,
            split_epoch_revision=split_epoch_revision,
        ),
        training=replace(state.training, **training_changes),
        evaluation=replace(
            state.evaluation,
            total_runs=generation if evaluation_marker is None else evaluation_marker,
        ),
        last_error=last_error,
    )
    return replace(
        detached_publication(
            generation=generation,
            revision=generation if revision is None else revision,
            state=state,
        ),
        training_boundary=TrainingReadBoundary(
            trainer_identity=trainer_identity,
            token=TrainingStateToken(
                generation=training_boundary_generation, stable=True
            ),
        ),
    )


def _empty_panel(qtbot, *, initial=None, update=True):
    def reject_render(_request):
        raise AssertionError("An empty run catalog must not request chart data.")

    port = EvaluationResults(
        initial or _publication(), render=reject_render, empty_plan=True
    )
    panel = port.panel()
    qtbot.addWidget(panel)
    if update:
        panel.update_panel()
    return port, panel


def _current_render(port):
    """Use the same split and trainer identity as the published catalog."""

    def render(request):
        current = port.publication
        dataset = current.state.dataset
        return replace(
            detached_render(request),
            training_boundary=current.training_boundary,
            split_specification_fingerprint=dataset.split_specification_fingerprint,
            split_epoch_revision=dataset.split_epoch_revision,
        )

    return render


def test_reopening_evaluation_after_read_contention_recovers_same_revision(qtbot):
    from XBrainLab.backend.application.results import rejected_precondition

    port, panel = _empty_panel(qtbot, update=False)
    port.query = lambda command: rejected_precondition(
        command_name=command.name.value,
        message="Study is busy",
        state=port.publication.state,
        diagnostics={"application_busy": True, "state_preserved": True},
    )
    panel.update_panel()
    assert panel._evaluation_error == "Study is busy"
    port.query = None
    panel.update_panel()
    assert panel._evaluation_error is None
    assert panel._evaluation_summary is not None
    assert port.commands == [EvaluateCommand(), EvaluateCommand()]


def test_evaluation_renders_from_explicit_application_ports(qtbot) -> None:
    port, panel = _empty_panel(qtbot)

    assert port.commands.count(EvaluateCommand()) == 1
    assert panel._application_view_publication == port.publication
    assert panel.model_combo.count() == 0
    assert panel.model_combo.isEnabled() is False
    assert panel.run_combo.count() == 0


def test_evaluation_fails_closed_without_application_ports(qtbot) -> None:
    panel = EvaluationPanel()
    qtbot.addWidget(panel)

    panel.update_panel()

    assert panel._evaluation_summary is None
    assert panel._evaluation_error == (
        "Evaluation results are temporarily unavailable."
    )
    assert panel.model_combo.count() == 0


def test_evaluation_render_request_fails_closed_without_publication(qtbot) -> None:
    port, panel = _empty_panel(qtbot)
    panel._application_view_publication = None
    panel._application_generation = port.publication.generation

    assert panel._render_for_selection(EvaluationPlanIdentity(0), split="test") is None


def _track_updates(panel, port):
    renders: list[int] = []
    original_update = panel.update_panel

    def counted_update() -> None:
        renders.append(port.publication.revision)
        original_update()

    panel.update_panel = counted_update
    return renders


@pytest.mark.parametrize(
    "redeliver", [False, True], ids=["single", "duplicate-and-stale"]
)
@pytest.mark.parametrize("available", [False, True], ids=["empty", "available"])
def test_evaluation_renders_once_for_one_new_application_revision(
    qtbot, redeliver, available
):
    port, panel = _empty_panel(qtbot)
    qtbot.waitUntil(panel.evaluation_background_work_idle)
    assert port.commands.count(EvaluateCommand()) == 1
    renders = _track_updates(panel, port)
    port.catalog["available"] = available
    port.publish(_publication(5))
    if redeliver:
        port.publish(port.publication)
        port.notify(
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
            _publication(4, revision=3),
        )
    assert renders == []
    assert port.commands.count(EvaluateCommand()) == 1
    qtbot.waitUntil(lambda: renders == [5])
    assert port.commands.count(EvaluateCommand()) == 2
    if not available:
        assert panel.model_combo.count() == 0


def _assert_unchanged_evaluation(qtbot, initial=None, **changes):
    port, panel = _empty_panel(qtbot, initial=initial)
    renders = _track_updates(panel, port)
    port.publish(_publication(5, evaluation_marker=4, **changes))
    qtbot.wait(25)
    assert renders == []
    assert panel._last_application_revision == 5
    assert panel._application_generation == 5
    return port, panel


def test_evaluation_ignores_new_revision_when_only_last_error_changes(
    qtbot,
) -> None:
    port, panel = _assert_unchanged_evaluation(
        qtbot,
        last_error=ErrorSnapshot(
            error_type="TrainingError",
            message="Private backend failure detail.",
        ),
    )

    port.render = _current_render(port)
    render = panel._render_for_selection(
        EvaluationPlanIdentity(plan_index=0),
        split="test",
    )

    assert render is None
    qtbot.waitUntil(panel.evaluation_background_work_idle)
    assert [request.publication_generation for request in port.requests] == [5]


def test_evaluation_ignores_progress_only_application_revision(qtbot) -> None:
    initial = _publication(
        4,
        evaluation_marker=4,
        is_running=True,
        progress_message="Epoch 11 of 40",
        trainer_identity="trainer-1",
        training_boundary_generation=2,
    )
    _assert_unchanged_evaluation(
        qtbot,
        initial,
        is_running=True,
        progress_message="Epoch 12 of 40",
        trainer_identity="trainer-1",
        training_boundary_generation=4,
    )


@pytest.mark.parametrize(
    "change",
    [
        {"split_specification_fingerprint": "other-split"},
        {"split_epoch_revision": 4},
        {"model_params": {"dropout": 0.5}},
        {"training_boundary_generation": 4},
        {"trainer_identity": "trainer-2"},
        {
            "terminal_outcome": TrainingTerminalOutcome(
                state=TrainingOutcomeState.FAILED, detail="Safe terminal detail."
            )
        },
    ],
)
def test_evaluation_reloads_catalog_for_split_or_training_change(qtbot, change):
    port, panel = _empty_panel(qtbot)
    newer = _publication(5, evaluation_marker=4, **change)
    port.publish(newer)
    qtbot.waitUntil(lambda: panel._last_application_revision == 5)
    assert port.commands.count(EvaluateCommand()) == 2


def test_evaluation_defers_catalog_refresh_while_saliency_mutates_record(qtbot) -> None:
    run = TrainingRunIdentity(trainer_id="trainer-1", run_id=1)
    running = PostTrainingSaliencyStatus.pending(
        generation=1,
        run=run,
        training_generation=2,
        methods=("Gradient",),
    ).transition(
        generation=1,
        phase=PostTrainingSaliencyPhase.RUNNING,
    )
    initial = _publication(
        4,
        evaluation_marker=4,
        trainer_identity=run.trainer_id,
        training_boundary_generation=2,
        post_training_saliency=running,
    )
    port, panel = _empty_panel(qtbot, initial=initial)

    renders: list[int] = []
    panel.update_panel = lambda: renders.append(port.publication.revision)
    port.publish(
        _publication(
            5,
            evaluation_marker=4,
            trainer_identity=run.trainer_id,
            training_boundary_generation=4,
            post_training_saliency=running,
        )
    )
    qtbot.wait(25)

    assert renders == []
    assert panel._last_application_revision == 5

    succeeded = running.transition(
        generation=1,
        phase=PostTrainingSaliencyPhase.SUCCEEDED,
    )
    port.publish(
        _publication(
            6,
            evaluation_marker=4,
            trainer_identity=run.trainer_id,
            training_boundary_generation=5,
            post_training_saliency=succeeded,
        )
    )

    qtbot.waitUntil(lambda: renders == [6])


def test_evaluation_coalesces_multiple_semantic_revisions_to_the_latest(qtbot) -> None:
    port, panel = _empty_panel(qtbot)

    renders = _track_updates(panel, port)
    port.publish(_publication(5))
    port.publish(_publication(6))
    port.notify(
        APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        _publication(5),
    )

    assert panel._application_view_publication == port.publication
    assert renders == []
    qtbot.waitUntil(lambda: renders == [6])
    assert port.commands.count(EvaluateCommand()) == 2
    assert panel._last_application_revision == 6
    assert panel._application_generation == 6


def test_evaluation_model_summary_request_uses_latest_semantic_no_op_generation(
    qtbot,
) -> None:
    port, panel = _empty_panel(qtbot)
    port.publication = _publication(
        5,
        evaluation_marker=4,
        last_error=ErrorSnapshot(error_type="TrainingError", message="Private detail"),
    )
    port.notify(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, port.publication)

    started = panel._refresh_application_query_async(
        summary_identity=EvaluationSummaryIdentity(
            plan=EvaluationPlanIdentity(plan_index=0),
        ),
    )

    assert started is True
    qtbot.waitUntil(
        lambda: port.generations == [4, 5]
        and not port.service.owned_work.active_snapshots()
    )
    assert port.generations == [4, 5]


def test_evaluation_keeps_transient_progress_out_of_render_refresh(qtbot) -> None:
    port, panel = _empty_panel(qtbot, update=False)
    panel.update_panel = lambda: pytest.fail("unexpected refresh")

    port.notify("training_updated")

    assert not panel._application_render_ledger.timer.isActive()


def test_evaluation_close_unsubscribes_publication_safely(qtbot) -> None:
    port, panel = _empty_panel(qtbot, update=False)
    panel.update_panel = lambda: pytest.fail("unexpected refresh")

    panel.close()
    panel.cleanup()
    port.publish(_publication(5))

    assert port.unsubscribe_calls == 1


def test_evaluation_cleanup_cancels_queued_publication_refresh(qtbot) -> None:
    port, panel = _empty_panel(qtbot)
    panel.update_panel = lambda: pytest.fail("unexpected refresh")
    panel.matrix_widget.cleanup = MagicMock(wraps=panel.matrix_widget.cleanup)
    panel.bar_chart.cleanup = MagicMock(wraps=panel.bar_chart.cleanup)
    port.publish(_publication(5))
    assert panel._application_render_ledger.timer.isActive()
    panel.cleanup()
    qtbot.wait(25)

    assert not panel._application_render_ledger.timer.isActive()
    panel.matrix_widget.cleanup.assert_called_once_with()
    panel.bar_chart.cleanup.assert_called_once_with()


@pytest.mark.parametrize("scenario", ["transient", "exhausted", "cleanup"])
def test_evaluation_render_retry(qtbot, scenario):
    port, panel = _empty_panel(qtbot)
    assert panel._application_render_ledger.last_rendered_revision == 4

    def publish(revision):
        port.publish(_publication(revision))

    committed = check_render_retry(qtbot, panel, publish, 5, scenario)
    assert panel._last_application_revision == committed


def _summary_panel(qtbot):
    port = EvaluationResults(second_run_finished=True)
    panel = port.panel()
    qtbot.addWidget(panel)
    panel.update_panel()
    qtbot.waitUntil(panel.evaluation_background_work_idle)
    assert panel.run_combo.currentText() == "Run 1"
    assert panel.run_combo.findText("Summary") >= 0
    return port, panel


@pytest.mark.parametrize(
    "diagnostics, worker_failure",
    [
        ({"evaluation_render_stale": True, "retryable": True}, False),
        ({"evaluation_render_stale": True}, True),
        ({"retryable": True}, True),
        (None, True),
    ],
)
def test_evaluation_stale_reporting_preserves_real_worker_failure_boundary(
    qtbot,
    caplog,
    diagnostics,
    worker_failure,
) -> None:
    port, panel = _summary_panel(qtbot)
    attempts = 0

    def stale_render(_request):
        nonlocal attempts
        attempts += 1
        if diagnostics is None:
            raise RuntimeError("unexpected Evaluation render failure")
        raise ApplicationError(
            "Evaluation results changed while render data was being read.",
            diagnostics=diagnostics,
        )

    port.render = stale_render
    caplog.set_level(logging.ERROR)
    worker_logger = logging.getLogger("XBrainLab.ui.core.worker")
    panel_logger = logging.getLogger("XBrainLab.ui.panels.evaluation.panel")
    worker_logger.addHandler(caplog.handler)
    panel_logger.addHandler(caplog.handler)
    try:
        panel.run_combo.setCurrentText("Summary")
        qtbot.waitUntil(panel.evaluation_background_work_idle)
    finally:
        worker_logger.removeHandler(caplog.handler)
        panel_logger.removeHandler(caplog.handler)

    assert attempts == 1
    worker_errors = [
        record
        for record in caplog.records
        if record.name == "XBrainLab.ui.core.worker"
        and record.levelno >= logging.ERROR
        and "Worker task failed" in record.getMessage()
    ]
    assert bool(worker_errors) is worker_failure
    assert panel.no_data_label.text() == (
        "The Evaluation result could not be loaded. Refresh Evaluation and try again."
        if worker_failure
        else "Evaluation results changed while render data was being read."
    )
    panel_errors = [
        record
        for record in caplog.records
        if "Evaluation render publication failed" in record.getMessage()
    ]
    assert bool(panel_errors) is worker_failure

    # A later explicit refresh can load a current result, without an automatic retry.
    port.render = _current_render(port)
    selection = panel.run_combo.currentData()
    assert selection == EvaluationPlanIdentity(0)
    assert panel._render_for_selection(selection, split="test") is None
    qtbot.waitUntil(panel.evaluation_background_work_idle)
    assert attempts == 1
    assert panel._evaluation_render is not None
    assert panel._evaluation_render.request.selection == selection


@pytest.mark.parametrize("invalidate", ["selection", "shutdown"])
def test_delayed_expected_stale_result_cannot_replace_current_panel(qtbot, invalidate):
    port, panel = _summary_panel(qtbot)
    started, release = Event(), Event()

    def delayed_stale(_request):
        started.set()
        assert release.wait(5), "Test did not release the owned render worker"
        raise ApplicationError(
            "Old render became stale",
            diagnostics={"evaluation_render_stale": True, "retryable": True},
        )

    port.render = delayed_stale
    try:
        panel.run_combo.setCurrentText("Summary")
        qtbot.waitUntil(started.is_set)
        if invalidate == "selection":
            # Isolate late delivery without requesting a replacement render.
            with QSignalBlocker(panel.run_combo):
                panel.run_combo.setCurrentText("Run 2")
            assert panel.run_combo.currentText() == "Run 2"
        else:
            panel.begin_evaluation_render_shutdown()
        current_message = panel.no_data_label.text()
        current_render = panel._evaluation_render
    finally:
        release.set()
        qtbot.waitUntil(panel.evaluation_background_work_idle)

    assert panel.no_data_label.text() == current_message
    assert panel._evaluation_render is current_render


def test_evaluation_publication_ledger_does_not_wait_for_detached_chart_render(
    qtbot,
) -> None:
    port, panel = _empty_panel(qtbot)
    port.publish(_publication(5))
    qtbot.waitUntil(lambda: panel._last_application_revision == 5)

    assert panel._application_render_ledger.pending_publication is None


def test_evaluation_cleanup_does_not_retry_stale_render(
    qtbot,
) -> None:
    port, panel = _summary_panel(qtbot)
    attempts = 0

    def always_stale(_request):
        nonlocal attempts
        attempts += 1
        raise ApplicationError(
            "Evaluation results changed while render data was being read.",
            diagnostics={
                "evaluation_render_stale": True,
                "retryable": True,
            },
        )

    port.render = always_stale

    panel.run_combo.setCurrentText("Summary")
    qtbot.waitUntil(panel.evaluation_background_work_idle)
    panel.cleanup()
    qtbot.wait(100)

    assert attempts == 1
