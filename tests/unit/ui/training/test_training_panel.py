import sys
from copy import deepcopy
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtWidgets import QApplication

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
from XBrainLab.ui.application_capabilities import TRAINING_PROGRESS_UPDATED_EVENT
from XBrainLab.ui.panels.training.panel import TrainingPanel

app = QApplication.instance() or QApplication(sys.argv)


def _typed_training_ports(history_query=None):
    ports = Observable()
    ports.get_view_publication = MagicMock(
        return_value=ApplicationViewPublication(
            generation=1,
            revision=1,
            state=ApplicationStateSnapshot.empty(),
            capabilities=CapabilityPolicy(
                {
                    CommandName.TRAIN.value: CommandCapability(
                        command_name=CommandName.TRAIN.value,
                        enabled=False,
                        reasons=["Training is not ready."],
                    )
                }
            ),
            verified=True,
            stale=False,
        )
    )
    ports.query_training_history = history_query or MagicMock()
    ports.query_training_state = MagicMock(return_value=None)
    ports.execute = MagicMock(return_value=None)
    return ports


def _panel(ports):
    return TrainingPanel(
        query_port=ports,
        publication_port=ports,
        action_port=ports,
        transient_port=ports,
    )


def _history_row(*, status="Running", epochs=(0.7,), run_index=0):
    return {
        "identity": {"plan_index": 0, "run_index": run_index},
        "group_name": "Group 1",
        "run_name": str(run_index + 1),
        "model_name": "EEGNet",
        "status": status,
        "epoch": len(epochs),
        "max_epochs": len(epochs),
        "is_active": status == "Running",
        "is_current_run": status == "Running",
        "metrics": {
            "train": {"accuracy": list(epochs), "loss": [1 - value for value in epochs]}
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


def test_history_button_tracks_its_own_decision_and_publication_loss(qtbot):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    initial = ports.get_view_publication()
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
        ports.get_view_publication.return_value = publication
        assert panel._on_application_view_publication_changed(publication)
        qtbot.waitUntil(lambda rev=revision: panel._last_application_revision == rev)
        assert panel.sidebar.btn_clear.isEnabled() is expected
        assert not panel.sidebar.btn_start.isEnabled()


def test_training_panel_acknowledges_unrelated_publication_without_redraw(qtbot):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    initial = ports.get_view_publication()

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


def test_training_panel_reads_history_from_matching_publication(qtbot):
    query_history = MagicMock(side_effect=AssertionError("must not read mutable state"))
    ports = _typed_training_ports(query_history)
    panel = _panel(ports)
    qtbot.addWidget(panel)
    publication = replace(
        ports.get_view_publication(),
        training_history=(
            {
                "identity": {"plan_index": 0, "run_index": 0},
                "group_name": "Group 1",
                "run_name": "1",
                "model_name": "EEGNet",
                "status": "Completed",
                "epoch": 1,
                "max_epochs": 1,
                "is_active": False,
                "is_current_run": False,
                "metrics": {"train": {"accuracy": [0.75], "loss": [0.5]}},
            },
        ),
    )
    ports.get_view_publication.return_value = publication
    panel._application_view_publication = publication

    rows = panel._history_for_render()

    assert rows is not None
    assert rows[0]["status"] == "Completed"
    query_history.assert_not_called()


def test_training_panel_queries_history_at_matching_generation(qtbot):
    ports = _typed_training_ports(
        MagicMock(
            return_value=CommandResult.success_result(
                "history",
                "history",
                {},
                changed_state=ChangedState(),
                diagnostics={"payload_type": "training_history", "rows": []},
            )
        )
    )
    panel = _panel(ports)
    qtbot.addWidget(panel)

    assert panel._history_for_render() == []
    ports.query_training_history.assert_called_once_with(
        expected_publication_generation=1
    )


def test_training_panel_progress_event_refreshes_without_controller(qtbot):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    ports.get_view_publication.return_value = replace(
        ports.get_view_publication(),
        training_history=(_history_row(epochs=(0.7, 0.8)),),
    )

    ports.notify(TRAINING_PROGRESS_UPDATED_EVENT)
    qtbot.waitUntil(lambda: "Training epoch 2:" in panel.log_text.toPlainText())
    assert panel.tab_acc.train_vals == [0.7, 0.8]
    assert panel.log_text.toPlainText().count("Training epoch 1:") == 1


def test_training_panel_renders_running_and_terminal_publication(qtbot):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    initial = ports.get_view_publication()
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
    qtbot,
):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    initial = ports.get_view_publication()
    row = _history_row(epochs=(0.7, 0.8))
    published = replace(initial, training_history=(deepcopy(row),))
    ports.get_view_publication.return_value = published
    panel._application_view_publication = published
    panel.update_loop()
    before_log = panel.log_text.toPlainText()
    assert panel.history_table.rowCount() == 1
    assert panel.tab_acc.train_vals == [0.7, 0.8]

    unavailable = replace(published, generation=2, revision=2, training_history=None)
    ports.get_view_publication.return_value = unavailable
    panel._application_view_publication = unavailable
    ports.query_training_history = MagicMock(
        return_value=CommandResult.failure_result(
            "history",
            "unavailable",
            None,
            ChangedState(),
            ErrorType.PRECONDITION,
            True,
        )
    )
    panel.update_loop()
    assert panel.history_table.rowCount() == 1
    assert panel.tab_acc.train_vals == [0.7, 0.8]
    assert panel.log_text.toPlainText() == before_log

    recovered_row = _history_row(status="Completed", epochs=(0.7, 0.8, 0.9))
    ports.query_training_history.return_value = CommandResult.success_result(
        "history",
        "history",
        {},
        ChangedState(),
        diagnostics={"payload_type": "training_history", "rows": [recovered_row]},
    )
    panel.update_loop()
    assert panel.history_table.item(0, 3).text() == "Completed"
    assert panel.tab_acc.train_vals == [0.7, 0.8, 0.9]


def test_training_panel_clears_render_only_for_a_verified_empty_history(qtbot):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    publication = replace(
        ports.get_view_publication(), training_history=(deepcopy(_history_row()),)
    )
    ports.get_view_publication.return_value = publication
    panel._application_view_publication = publication
    panel.update_loop()
    assert panel.history_table.rowCount() == 1

    empty = replace(publication, generation=2, revision=2, training_history=())
    ports.get_view_publication.return_value = empty
    panel._application_view_publication = empty
    panel.update_loop()
    assert panel.history_table.rowCount() == 0
    assert panel.current_plotting_identity is None
    assert panel.tab_acc.train_vals == []


def test_training_panel_preserves_manual_history_selection_across_publication_updates(
    qtbot,
):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    initial = ports.get_view_publication()
    old = {
        "identity": {"plan_index": 0, "run_index": 0},
        "group_name": "Group 1",
        "run_name": "1",
        "model_name": "EEGNet",
        "status": "Completed",
        "epoch": 2,
        "max_epochs": 2,
        "is_active": False,
        "is_current_run": False,
        "metrics": {"train": {"accuracy": [0.7, 0.8], "loss": [0.6, 0.5]}},
    }
    active = {
        "identity": {"plan_index": 0, "run_index": 1},
        "group_name": "Group 1",
        "run_name": "2",
        "model_name": "EEGNet",
        "status": "Running",
        "epoch": 1,
        "max_epochs": 3,
        "is_active": True,
        "is_current_run": True,
        "metrics": {"train": {"accuracy": [0.75], "loss": [0.55]}},
    }
    publication = replace(initial, training_history=(old, active))
    ports.get_view_publication.return_value = publication
    panel._application_view_publication = publication
    panel.update_loop()
    assert panel.current_plotting_identity == (0, 1)
    panel.on_history_selection_changed({"plan_index": 0, "run_index": 0})
    assert panel.current_plotting_identity == (0, 0)

    active["metrics"]["train"]["accuracy"].append(0.81)
    refreshed = replace(
        publication, generation=2, revision=2, training_history=(old, active)
    )
    ports.get_view_publication.return_value = refreshed
    panel._application_view_publication = refreshed
    panel.update_loop()
    assert panel.current_plotting_identity == (0, 0)
    assert panel.tab_acc.train_vals == [0.7, 0.8]


def test_training_panel_close_releases_metric_canvases(qtbot):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    panel.show()
    canvases = [panel.tab_acc.canvas, panel.tab_loss.canvas]
    for canvas in canvases:
        canvas._draw_pending = True

    panel.close()
    qtbot.wait(0)

    assert panel.tab_acc.canvas is None
    assert panel.tab_loss.canvas is None
    assert all(canvas._draw_pending is False for canvas in canvases)


def test_training_panel_delayed_transient_tick_keeps_terminal_render_idempotent(qtbot):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    initial = ports.get_view_publication()
    completed_row = _history_row(status="Completed", epochs=(0.7,))
    terminal = replace(
        initial,
        generation=2,
        revision=2,
        state=replace(
            initial.state,
            training=replace(
                initial.state.training,
                is_running=False,
                terminal_outcome=TrainingTerminalOutcome(
                    TrainingOutcomeState.COMPLETED
                ),
            ),
        ),
        training_history=(deepcopy(completed_row),),
    )
    ports.get_view_publication.return_value = terminal
    panel._application_view_publication = terminal
    panel._render_training_publication(terminal)
    panel.update_loop()
    before_log = panel.log_text.toPlainText()
    before_identity = panel.current_plotting_identity

    ports.notify(TRAINING_PROGRESS_UPDATED_EVENT)
    qtbot.waitUntil(lambda: panel.log_text.toPlainText() == before_log)
    assert panel.current_plotting_identity == before_identity
    assert panel.sidebar.btn_stop.isEnabled() is False


def test_training_panel_terminal_fallback_only_applies_while_history_is_unavailable(
    qtbot,
):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    running = replace(ports.get_view_publication(), training_history=(_history_row(),))
    ports.get_view_publication.return_value = running
    panel.update_loop()
    terminal = replace(
        running,
        generation=2,
        revision=2,
        state=replace(
            running.state,
            training=replace(
                running.state.training,
                terminal_outcome=TrainingTerminalOutcome(
                    TrainingOutcomeState.FAILED, detail="Final artifact export failed"
                ),
            ),
        ),
        training_history=None,
    )
    ports.get_view_publication.return_value = terminal
    ports.query_training_history.return_value = CommandResult.failure_result(
        "history",
        "busy",
        None,
        ChangedState(),
        ErrorType.PRECONDITION,
        True,
    )
    panel.update_panel()

    assert panel.history_table.item(0, 3).text() == "Failed"
    assert "Final artifact export failed" in panel.log_text.toPlainText()
    assert panel.tab_acc.train_vals == [0.7]
    panel.close()


@pytest.mark.parametrize("previous_status", ["Completed early", "Completed", "Pending"])
def test_training_panel_terminal_fallback_does_not_guess_a_noncurrent_row(
    qtbot, previous_status
):
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    previous = replace(
        ports.get_view_publication(),
        training_history=(_history_row(status=previous_status),),
    )
    ports.get_view_publication.return_value = previous
    panel.update_loop()
    terminal = replace(
        previous,
        generation=2,
        revision=2,
        state=replace(
            previous.state,
            training=replace(
                previous.state.training,
                terminal_outcome=TrainingTerminalOutcome(
                    TrainingOutcomeState.FAILED, detail="New attempt failed"
                ),
            ),
        ),
        training_history=None,
    )
    ports.get_view_publication.return_value = terminal
    ports.query_training_history.return_value = CommandResult.failure_result(
        "history",
        "busy",
        None,
        ChangedState(),
        ErrorType.PRECONDITION,
        True,
    )
    panel.update_panel()

    assert panel.history_table.item(0, 3).text() == previous_status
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
    qtbot, selection, outcome, message
):
    pinned_history = selection == "historical"
    ports = _typed_training_ports()
    panel = _panel(ports)
    qtbot.addWidget(panel)
    old = _history_row(status="Completed early", epochs=(0.6,), run_index=0)
    old["status_detail"] = "Earlier run stopped early at epoch 1."
    active = _history_row(status="Running", epochs=(), run_index=1)
    initial = ports.get_view_publication()
    running = replace(
        initial,
        state=replace(
            initial.state, training=replace(initial.state.training, is_running=True)
        ),
        training_history=(old, active),
    )
    ports.get_view_publication.return_value = running
    panel.update_panel()
    if selection != "automatic":
        panel.on_history_selection_changed(
            old["identity"] if pinned_history else active["identity"]
        )
    pending = _history_row(status="Pending", epochs=(), run_index=1)
    terminal = replace(
        running,
        generation=2,
        revision=2,
        state=replace(
            running.state,
            training=replace(
                running.state.training,
                is_running=False,
                terminal_outcome=TrainingTerminalOutcome(
                    outcome,
                    detail="Failed before epoch one"
                    if outcome is TrainingOutcomeState.FAILED
                    else None,
                ),
            ),
        ),
        training_history=(old, pending),
    )
    ports.get_view_publication.return_value = terminal
    panel.update_panel()
    if not pinned_history:
        assert message in panel.log_text.toPlainText()
    panel.update_loop()
    assert (message in panel.log_text.toPlainText()) is (not pinned_history)
    # Repainting the terminal publication must preserve the selected history.
    panel.update_panel()
    log = panel.log_text.toPlainText()
    assert panel.history_table.item(0, 3).text() == "Completed early"
    assert panel.history_table.item(1, 3).text() == "Pending"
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
