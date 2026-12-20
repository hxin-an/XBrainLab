from copy import deepcopy
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.ui.panel_support import table_item
from tests.unit.ui.publication_support import PublicationPort
from XBrainLab.backend.application import (
    ApplicationStateSnapshot,
    ApplicationViewPublication,
    CapabilityPolicy,
    CommandCapability,
    CommandName,
    ErrorType,
)
from XBrainLab.backend.application.results import ChangedState, CommandResult
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.ui.application_capabilities import (
    TRAINING_PROGRESS_UPDATED_EVENT,
    TrainingQueryPort,
)
from XBrainLab.ui.panels.training.panel import TrainingPanel


@pytest.fixture
def training_panel(qtbot):
    train = CommandName.TRAIN.value
    publication = ApplicationViewPublication(
        generation=1,
        state=ApplicationStateSnapshot.empty(),
        capabilities=CapabilityPolicy(
            {
                train: CommandCapability(
                    command_name=train,
                    enabled=False,
                    reasons=["Training is not ready."],
                )
            }
        ),
    )
    port = PublicationPort(publication)
    query = MagicMock(spec_set=TrainingQueryPort)
    panel = TrainingPanel(query_port=query, publication_port=port, transient_port=port)
    qtbot.addWidget(panel)
    return panel, port, query.query_training_history


def _history_failure(message):
    return CommandResult.failure_result(
        "history",
        message,
        None,
        ChangedState(),
        ErrorType.PRECONDITION,
        True,
    )


def _history_result(*rows):
    return CommandResult.success_result(
        "history",
        "history",
        {},
        ChangedState(),
        diagnostics={"payload_type": "training_history", "rows": list(rows)},
    )


def _terminal(publication, history, outcome, detail=None):
    training = replace(
        publication.state.training,
        is_running=False,
        terminal_outcome=TrainingTerminalOutcome(outcome, detail=detail),
    )
    return replace(
        publication,
        generation=2,
        revision=2,
        state=replace(publication.state, training=training),
        training_history=history,
    )


def _fail_without_history(training_panel, previous, detail):
    panel, ports, query = training_panel
    ports.publication = previous
    panel.update_loop()
    ports.publication = _terminal(previous, None, TrainingOutcomeState.FAILED, detail)
    query.return_value = _history_failure("busy")
    panel.update_panel()


def _history_row(
    *, status="Running", epochs=(0.7,), run_index=0, losses=None, max_epochs=None
):
    return {
        "identity": {"plan_index": 0, "run_index": run_index},
        "group_name": "Group 1",
        "run_name": str(run_index + 1),
        "model_name": "EEGNet",
        "status": status,
        "epoch": len(epochs),
        "max_epochs": len(epochs) if max_epochs is None else max_epochs,
        "is_active": status == "Running",
        "is_current_run": status == "Running",
        "metrics": {
            "train": {
                "accuracy": list(epochs),
                "loss": [1 - value for value in epochs]
                if losses is None
                else list(losses),
            }
        },
    }


def test_training_history_requires_a_publication(qtbot):
    query = MagicMock()
    panel = TrainingPanel(
        query_port=query,
        publication_port=None,
        action_port=MagicMock(),
        transient_port=Observable(),
    )
    qtbot.addWidget(panel)

    assert panel._history_for_render() is None
    query.query_training_history.assert_not_called()


def test_history_button_tracks_its_own_decision_and_publication_loss(
    qtbot, training_panel
):
    panel, ports, _ = training_panel
    initial = ports.publication
    clear = CommandName.CLEAR_TRAINING_HISTORY.value
    for revision, (included, verified, expected) in enumerate(
        [
            (True, True, True),
            (False, True, False),
            (True, True, True),
            (True, False, False),
        ],
        start=1,
    ):
        decisions = dict(initial.capabilities.capabilities)
        if included:
            decisions[clear] = CommandCapability(command_name=clear, enabled=True)
        publication = replace(
            initial,
            revision=revision,
            capabilities=CapabilityPolicy(decisions),
            verified=verified,
        )
        ports.publication = publication
        assert panel._on_application_view_publication_changed(publication)
        qtbot.waitUntil(lambda rev=revision: panel._last_application_revision == rev)
        assert panel.sidebar.btn_clear.isEnabled() is expected
        assert not panel.sidebar.btn_start.isEnabled()


def test_inline_controls_supersede_an_unrendered_history_update(training_panel):
    panel, ports, _ = training_panel
    initial = replace(ports.publication, training_history=())
    ports.publication = initial
    panel.update_panel()
    assert not panel.sidebar.btn_start.isEnabled()
    train = CommandName.TRAIN.value
    ready = replace(
        initial,
        revision=3,
        capabilities=CapabilityPolicy({train: CommandCapability(train, True)}),
    )
    ports.publish(replace(ready, revision=2, training_history=(_history_row(),)))
    assert not panel.sidebar.btn_start.isEnabled()
    ports.publish(ready)
    assert panel._last_application_revision == 3
    assert panel.sidebar.btn_start.isEnabled()
    assert panel.history_table.rowCount() == 0


def test_training_panel_acknowledges_unrelated_publication_without_redraw(
    qtbot, training_panel
):
    panel, ports, _ = training_panel
    initial = ports.publication

    with patch.object(panel, "update_panel") as update_panel:
        assert panel._on_application_view_publication_changed(initial)
        qtbot.waitUntil(lambda: panel._last_application_revision == 1)
        assert update_panel.call_count == 1
        update_panel.reset_mock()

        unrelated = replace(
            initial,
            generation=2,
            revision=2,
            state=replace(
                initial.state,
                visualization=replace(
                    initial.state.visualization, saliency_configured=True
                ),
            ),
        )
        assert panel._on_application_view_publication_changed(unrelated)
        qtbot.waitUntil(lambda: panel._last_application_revision == 2)
        update_panel.assert_not_called()


def test_direct_refresh_uses_one_publication_for_controls_history_and_commit(
    training_panel,
):
    panel, ports, query = training_panel
    first = replace(ports.publication, training_history=(_history_row(),))
    next_revision = _terminal(first, (), TrainingOutcomeState.COMPLETED)
    with patch.object(
        ports, "get_view_publication", side_effect=[first, next_revision]
    ):
        panel.update_panel()
        assert table_item(panel.history_table, 0, 3).text() == "Running"
        assert panel._last_application_revision == first.revision
        panel.update_panel()
        assert panel.history_table.rowCount() == 0
        assert panel._last_application_revision == next_revision.revision
    query.assert_not_called()


def test_training_panel_reads_history_from_matching_publication(training_panel):
    panel, ports, query_history = training_panel
    query_history.side_effect = AssertionError("must not read mutable state")
    publication = replace(
        ports.publication,
        training_history=(
            _history_row(status="Completed", epochs=(0.75,), losses=(0.5,)),
        ),
    )
    ports.publication = publication
    panel._application_view_publication = publication

    rows = panel._history_for_render()

    assert rows is not None
    assert rows[0]["status"] == "Completed"
    query_history.assert_not_called()


def test_training_panel_queries_history_at_matching_generation(training_panel):
    panel, _, query = training_panel
    query.return_value = _history_result()
    assert panel._history_for_render() == []
    query.assert_called_once_with(expected_publication_generation=1)


def test_training_panel_progress_event_refreshes_without_controller(
    qtbot, training_panel
):
    panel, ports, _ = training_panel
    ports.publication = replace(
        ports.publication,
        training_history=(_history_row(epochs=(0.7, 0.8)),),
    )

    ports.notify(TRAINING_PROGRESS_UPDATED_EVENT)
    qtbot.waitUntil(lambda: "Training epoch 2:" in panel.log_text.toPlainText())
    assert panel.tab_acc.train_vals == [0.7, 0.8]
    assert panel.log_text.toPlainText().count("Training epoch 1:") == 1


def test_training_panel_renders_running_and_terminal_publication(training_panel):
    panel, ports, _ = training_panel
    initial = ports.publication
    started = replace(
        initial,
        state=replace(
            initial.state, training=replace(initial.state.training, is_running=True)
        ),
    )
    panel._render_training_publication(started)
    assert panel.sidebar.btn_stop.isEnabled()

    completed = replace(
        started,
        state=replace(
            started.state,
            training=replace(
                started.state.training,
                is_running=False,
                terminal_outcome=TrainingTerminalOutcome(
                    TrainingOutcomeState.COMPLETED
                ),
            ),
        ),
    )
    panel._render_training_publication(completed)
    assert not panel.sidebar.btn_stop.isEnabled()


def test_training_panel_preserves_rendered_history_plots_and_logs_until_query_recovers(
    training_panel,
):
    panel, ports, query = training_panel
    initial = ports.publication
    row = _history_row(epochs=(0.7, 0.8))
    published = replace(initial, training_history=(deepcopy(row),))
    ports.publication = published
    panel._application_view_publication = published
    panel.update_loop()
    before_log = panel.log_text.toPlainText()
    assert panel.history_table.rowCount() == 1
    assert panel.tab_acc.train_vals == [0.7, 0.8]

    unavailable = replace(published, generation=2, revision=2, training_history=None)
    ports.publication = unavailable
    panel._application_view_publication = unavailable
    query.return_value = _history_failure("unavailable")
    panel.update_loop()
    assert panel.history_table.rowCount() == 1
    assert panel.tab_acc.train_vals == [0.7, 0.8]
    assert panel.log_text.toPlainText() == before_log

    recovered_row = _history_row(status="Completed", epochs=(0.7, 0.8, 0.9))
    query.return_value = _history_result(recovered_row)
    panel.update_loop()
    assert table_item(panel.history_table, 0, 3).text() == "Completed"
    assert panel.tab_acc.train_vals == [0.7, 0.8, 0.9]


def test_training_panel_clears_render_only_for_a_verified_empty_history(training_panel):
    panel, ports, _ = training_panel
    publication = replace(
        ports.publication, training_history=(deepcopy(_history_row()),)
    )
    ports.publication = publication
    panel._application_view_publication = publication
    panel.update_loop()
    assert panel.history_table.rowCount() == 1

    empty = replace(publication, generation=2, revision=2, training_history=())
    ports.publication = empty
    panel._application_view_publication = empty
    panel.update_loop()
    assert panel.history_table.rowCount() == 0
    assert panel.current_plotting_identity is None
    assert panel.tab_acc.train_vals == []


def test_training_panel_preserves_manual_history_selection_across_publication_updates(
    training_panel,
):
    panel, ports, _ = training_panel
    initial = ports.publication
    old = _history_row(status="Completed", epochs=(0.7, 0.8), losses=(0.6, 0.5))
    active = _history_row(run_index=1, epochs=(0.75,), losses=(0.55,), max_epochs=3)
    publication = replace(initial, training_history=(old, active))
    ports.publication = publication
    panel._application_view_publication = publication
    panel.update_loop()
    assert panel.current_plotting_identity == (0, 1)
    panel.on_history_selection_changed({"plan_index": 0, "run_index": 0})
    assert panel.current_plotting_identity == (0, 0)

    active["metrics"]["train"]["accuracy"].append(0.81)
    refreshed = replace(
        publication, generation=2, revision=2, training_history=(old, active)
    )
    ports.publication = refreshed
    panel._application_view_publication = refreshed
    panel.update_loop()
    assert panel.current_plotting_identity == (0, 0)
    assert panel.tab_acc.train_vals == [0.7, 0.8]


def test_log_only_updates_preserve_plots_and_changed_series_redraw(
    qtbot, training_panel
):
    panel, ports, _ = training_panel
    row = _history_row(epochs=(0.7, 0.8))
    row["metrics"]["validation"] = {"loss": [0.5, None], "auc": [None, None]}

    def publish(revision):
        ports.publication = replace(
            ports.publication,
            revision=revision,
            generation=revision,
            training_history=(deepcopy(row),),
        )
        assert panel._on_application_view_publication_changed(ports.publication)
        qtbot.waitUntil(lambda: panel._last_application_revision == revision)

    publish(1)
    original = panel.tab_loss.val_vals
    assert original == [0.5, None]

    row["metrics"]["validation"]["auc"][0] = 0.93
    publish(2)
    assert "auc=0.93" in panel.log_text.toPlainText()
    assert panel.tab_loss.val_vals is original

    row["metrics"]["validation"]["loss"][0] = 0.4
    publish(3)
    assert panel.tab_loss.val_vals == [0.4, None]
    assert panel.current_plotting_identity == (0, 0)


def test_training_panel_close_releases_metric_canvases(qtbot, training_panel):
    panel, _, _ = training_panel
    panel.show()
    accuracy, loss = panel.tab_acc.canvas, panel.tab_loss.canvas
    assert accuracy is not None and loss is not None
    canvases = (accuracy, loss)
    for canvas in canvases:
        canvas._draw_pending = True

    panel.close()
    qtbot.wait(0)

    assert panel.tab_acc.canvas is None
    assert panel.tab_loss.canvas is None
    assert all(canvas._draw_pending is False for canvas in canvases)


def test_training_panel_delayed_transient_tick_keeps_terminal_render_idempotent(
    qtbot, training_panel
):
    panel, ports, _ = training_panel
    initial = ports.publication
    completed_row = _history_row(status="Completed", epochs=(0.7,))
    terminal = _terminal(
        initial, (deepcopy(completed_row),), TrainingOutcomeState.COMPLETED
    )
    ports.publication = terminal
    panel._application_view_publication = terminal
    panel._render_training_publication(terminal)
    panel.update_loop()
    before_log = panel.log_text.toPlainText()
    before_identity = panel.current_plotting_identity

    with patch.object(
        panel, "_history_for_render", wraps=panel._history_for_render
    ) as read:
        ports.notify(TRAINING_PROGRESS_UPDATED_EVENT)
        qtbot.waitUntil(lambda: read.called)
    assert panel.log_text.toPlainText() == before_log
    assert panel.current_plotting_identity == before_identity
    assert panel.sidebar.btn_stop.isEnabled() is False


@pytest.mark.parametrize("embedded", [True, False], ids=["published", "queried"])
def test_history_fallback_preserves_detached_metrics(training_panel, embedded):
    panel, ports, query = training_panel
    row = _history_row()
    if embedded:
        ports.publication = replace(ports.publication, training_history=(row,))
    else:
        query.return_value = _history_result(row)
    panel.update_panel()

    row["metrics"]["train"]["accuracy"][0] = 0.19
    ports.publication = _terminal(
        ports.publication, None, TrainingOutcomeState.CANCELLED
    )
    query.return_value = _history_failure("busy")
    panel.update_panel()

    assert table_item(panel.history_table, 0, 3).text() == "Stopped"
    assert table_item(panel.history_table, 0, 6).text() == "0.70%"
    assert panel.tab_acc.train_vals == [0.7]
    assert row["status"] == "Running"


def test_training_panel_terminal_fallback_only_applies_while_history_is_unavailable(
    training_panel,
):
    panel, ports, _ = training_panel
    running = replace(ports.publication, training_history=(_history_row(),))
    _fail_without_history(training_panel, running, "Final artifact export failed")

    assert table_item(panel.history_table, 0, 3).text() == "Failed"
    assert "Final artifact export failed" in panel.log_text.toPlainText()
    assert panel.tab_acc.train_vals == [0.7]
    panel.close()


@pytest.mark.parametrize("previous_status", ["Completed early", "Completed", "Pending"])
def test_training_panel_terminal_fallback_does_not_guess_a_noncurrent_row(
    training_panel, previous_status
):
    panel, ports, _ = training_panel
    previous = replace(
        ports.publication,
        training_history=(_history_row(status=previous_status),),
    )
    _fail_without_history(training_panel, previous, "New attempt failed")

    assert table_item(panel.history_table, 0, 3).text() == previous_status
    assert panel._last_verified_history_rows[0]["status"] == previous_status
    panel.close()


@pytest.mark.parametrize("selection", ["automatic", "historical", "current"])
@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (TrainingOutcomeState.CANCELLED, "Training stopped before completion."),
        (TrainingOutcomeState.FAILED, "Training failed: Failed before epoch one"),
    ],
)
def test_zero_epoch_terminal_log_preserves_row_truth_and_historical_selection(
    training_panel, selection, outcome, message
):
    pinned_history = selection == "historical"
    panel, ports, _ = training_panel
    old = _history_row(status="Completed early", epochs=(0.6,), run_index=0)
    old["status_detail"] = "Earlier run stopped early at epoch 1."
    active = _history_row(status="Running", epochs=(), run_index=1)
    initial = ports.publication
    running = replace(
        initial,
        state=replace(
            initial.state, training=replace(initial.state.training, is_running=True)
        ),
        training_history=(old, active),
    )
    ports.publication = running
    panel.update_panel()
    if selection != "automatic":
        panel.on_history_selection_changed(
            old["identity"] if pinned_history else active["identity"]
        )
    pending = _history_row(status="Pending", epochs=(), run_index=1)
    terminal = _terminal(
        running,
        (old, pending),
        outcome,
        "Failed before epoch one" if outcome is TrainingOutcomeState.FAILED else None,
    )
    ports.publication = terminal
    panel.update_panel()
    if not pinned_history:
        assert message in panel.log_text.toPlainText()
    panel.update_loop()
    assert (message in panel.log_text.toPlainText()) is (not pinned_history)
    # Repainting the terminal publication must preserve the selected history.
    panel.update_panel()
    log = panel.log_text.toPlainText()
    assert table_item(panel.history_table, 0, 3).text() == "Completed early"
    assert table_item(panel.history_table, 1, 3).text() == "Pending"
    assert panel.current_plotting_identity == (0, 0 if pinned_history else 1)
    if pinned_history:
        assert old["status_detail"] in log
        assert message not in log
        assert panel.tab_acc.train_vals == [0.6]
    else:
        assert log.count(message) == 1
        assert panel.tab_acc.train_vals == []
        panel.on_history_selection_changed(old["identity"])
        panel.update_loop()
        assert old["status_detail"] in panel.log_text.toPlainText()
        assert message not in panel.log_text.toPlainText()
    panel.close()
