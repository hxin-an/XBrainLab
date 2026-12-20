from __future__ import annotations

from dataclasses import replace
from threading import Event
from typing import Never
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QWidget

from tests.unit.ui.publication_support import PublicationPort, check_render_retry
from XBrainLab.backend.application import (
    ErrorType,
    SaliencyCommand,
    SaliencyCrossFoldIdentity,
    VisualizeCommand,
    get_application_service,
)
from XBrainLab.backend.application.commands import Command
from XBrainLab.backend.application.results import ChangedState, CommandResult
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    ErrorSnapshot,
    PreparedCommandBoundary,
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
    SaliencyRunCoverageSnapshot,
    VisualizationStateSnapshot,
)
from XBrainLab.backend.application.view_publication import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationViewPublication,
    ApplicationViewStore,
)
from XBrainLab.backend.training.state import TrainingReadBoundary
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionSession,
    InteractionCompletionStatus,
    InteractionOutcome,
    bind_interaction_completion,
)
from XBrainLab.ui.panels.visualization.panel import VisualizationPanel


def _publication(
    *,
    generation: int,
    revision: int,
    visualization_marker: int | None = None,
    progress_message: str | None = None,
    irrelevant_summary: str | None = None,
    last_error: ErrorSnapshot | None = None,
    visualization: VisualizationStateSnapshot | None = None,
) -> ApplicationViewPublication:
    initial = ApplicationViewStore(
        ApplicationStateSnapshot.empty(),
        TrainingReadBoundary.no_trainer(),
    ).read()
    marker = generation if visualization_marker is None else visualization_marker
    state = replace(
        initial.state,
        training=replace(
            initial.state.training,
            progress_message=progress_message,
        ),
        visualization=(
            visualization
            if visualization is not None
            else replace(initial.state.visualization, channel_count=marker)
        ),
        interpretation=replace(
            initial.state.interpretation,
            summary=irrelevant_summary,
        ),
        last_error=last_error,
    )
    return replace(
        initial,
        generation=generation,
        revision=revision,
        state=state,
    )


class _VisualizationApplicationPort(PublicationPort):
    def __init__(self) -> None:
        super().__init__(_publication(generation=4, revision=4))
        self.publication_after_visualize: ApplicationViewPublication | None = None
        self.notify_after_visualize = False
        self.superseded_outcome = "success"
        self.visualization_diagnostics_by_generation: dict[int, dict[str, object]] = {}
        self.visualize_gate: Event | None = None
        self.visualize_entered: Event | None = None
        self.result_after_notification_gate: Event | None = None
        self.commands: list[Command] = []

    def execute(
        self,
        command: Command,
        *,
        expected_publication_generation: int | None = None,
        reviewed_preprocess_boundary: PreparedCommandBoundary | None = None,
        operation_id: str | None = None,
    ) -> CommandResult:
        assert reviewed_preprocess_boundary is None
        assert expected_publication_generation is None or isinstance(
            expected_publication_generation,
            int,
        )
        self.commands.append(command)
        assert isinstance(command, VisualizeCommand)
        if self.visualize_gate is not None:
            if self.visualize_entered is not None:
                self.visualize_entered.set()
            self.visualize_gate.wait(timeout=2)
        result_publication = self.publication
        diagnostics = {
            "payload_type": "visualization_summary",
            "available": True,
            "available_views": ["montage setup"],
            "plot_views_available": False,
            "visualization_publication_generation": result_publication.generation,
        }
        diagnostics.update(
            self.visualization_diagnostics_by_generation.get(
                result_publication.generation,
                {},
            )
        )
        if self.publication_after_visualize is not None:
            self.publication = self.publication_after_visualize
            self.publication_after_visualize = None
            if self.notify_after_visualize:
                self.notify(
                    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
                    self.publication,
                )
                if self.result_after_notification_gate is not None:
                    assert self.result_after_notification_gate.wait(timeout=2), (
                        "P2's GUI render did not release the held P1 result."
                    )
            if self.superseded_outcome == "exception":
                raise RuntimeError("P1 failed after P2")
            if self.superseded_outcome == "rejection":
                return CommandResult.failure_result(
                    command.name.value,
                    "P1 failed after P2",
                    result_publication.state,
                    ChangedState(),
                    ErrorType.PRECONDITION,
                    True,
                )
        return CommandResult.success_result(
            command_name=command.name.value,
            message="Visualization summary ready.",
            state=result_publication.state,
            changed_state=ChangedState(),
            diagnostics=diagnostics,
        )

    def _unexpected_render(self, *args: object, **kwargs: object) -> Never:
        raise AssertionError("An empty run catalog must not request render data.")

    fail_owned_operation = cancel_owned_operation = _unexpected_render
    begin_saliency_render = _unexpected_render
    prepare_saliency_render_variants = _unexpected_render
    finish_saliency_render = _unexpected_render
    enter_saliency_render_commit = _unexpected_render


def _panel(
    qtbot,
    port: _VisualizationApplicationPort,
    *,
    parent: QWidget | None = None,
) -> VisualizationPanel:
    service = get_application_service()
    service._execute_command = port.execute
    panel = VisualizationPanel(
        parent=parent, query_port=port, publication_port=port, action_port=service
    )
    panel.destroyed.connect(lambda *_: service.close())
    qtbot.addWidget(panel)
    return panel


def _prime_panel(panel: VisualizationPanel, qtbot) -> None:
    panel.update_panel()
    qtbot.waitUntil(lambda: panel.last_application_query is not None)


def test_inline_failure_refreshes_the_new_catalog_before_committing(qtbot):
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)
    _prime_panel(panel, qtbot)
    assert panel.last_application_query is not None
    assert (
        panel.last_application_query.diagnostics["visualization_publication_generation"]
        == 4
    )

    port.publication = _publication(generation=5, revision=5)
    with (
        patch.object(
            panel,
            "_refresh_explanation_context",
            side_effect=RuntimeError("update failed"),
        ),
        pytest.raises(RuntimeError, match="update failed"),
    ):
        panel._on_application_view_publication_changed(port.publication)

    qtbot.waitUntil(lambda: panel._last_application_revision == 5)
    assert panel.last_application_query is not None
    assert (
        panel.last_application_query.diagnostics["visualization_publication_generation"]
        == 5
    )


def test_delayed_notification_cannot_discard_current_saliency_settings(qtbot):
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)
    port.publish(_publication(generation=6, revision=6))
    panel._pending_saliency_generation = 6

    port.notify(
        APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        _publication(generation=5, revision=5),
    )

    assert panel._pending_saliency_generation == 6
    assert not panel._saliency_settings_review_required
    qtbot.waitUntil(lambda: panel._last_application_revision == 6)
    assert panel._application_view_publication == port.publication


def test_visualization_redelivery_during_summary_render_settles_once(qtbot) -> None:
    """A repeated pending revision cannot invalidate its own accepted summary."""
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)
    update_info = panel.update_info

    def redeliver_during_refresh() -> None:
        update_info()
        port.notify(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, port.publication)

    with patch.object(panel, "update_info", redeliver_during_refresh):
        port.notify(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, port.publication)
        qtbot.waitUntil(
            lambda: panel._application_render_ledger.last_rendered_revision
            == port.publication.revision
            and application_command_registry().active_count(panel) == 0,
        )

    assert sum(isinstance(command, VisualizeCommand) for command in port.commands) == 1
    assert not any(isinstance(command, SaliencyCommand) for command in port.commands)
    assert panel.last_application_query is not None
    assert not panel._application_summary_dirty
    assert panel._application_render_ledger.pending_publication is None


def test_visualization_renders_from_explicit_application_ports(
    qtbot,
) -> None:
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)
    _prime_panel(panel, qtbot)

    assert panel.last_application_query is not None
    assert panel.last_application_query.success
    assert (
        panel.last_application_query.diagnostics["visualization_publication_generation"]
        == port.publication.generation
    )


@pytest.mark.parametrize(
    "redeliver", [False, True], ids=["single", "duplicate-and-stale"]
)
def test_visualization_renders_once_for_one_new_application_revision(
    qtbot, redeliver
) -> None:
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)
    _prime_panel(panel, qtbot)
    qtbot.waitUntil(
        lambda: panel._application_render_ledger.last_rendered_revision == 4
        and application_command_registry().active_count(panel) == 0
    )
    port.commands.clear()
    port.publish(_publication(generation=5, revision=5))
    if redeliver:
        port.notify(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, port.publication)
        port.notify(
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
            _publication(generation=3, revision=3),
        )

    # A mocked update_panel never acknowledges the revision, so it measures
    # timer retries instead of the one completed render.
    assert panel._application_render_ledger.last_rendered_revision == 4
    qtbot.waitUntil(
        lambda: panel._application_render_ledger.last_rendered_revision == 5
        and application_command_registry().active_count(panel) == 0
    )
    assert panel._application_render_ledger.pending_publication is None
    assert not panel._application_render_ledger.timer.isActive()
    query = panel.last_application_query
    assert query is not None
    assert query.diagnostics["visualization_publication_generation"] == 5
    assert sum(isinstance(command, VisualizeCommand) for command in port.commands) == 1
    assert not any(isinstance(command, SaliencyCommand) for command in port.commands)


def test_visualization_discards_a_summary_crossed_by_terminal_publication(
    qtbot,
) -> None:
    """Do not retain P1's Fold Set placeholder after P2 published saliency."""
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)
    port.publication_after_visualize = _publication(generation=5, revision=5)

    panel._refresh_application_query(view="Saliency Map")
    assert panel.last_application_query is None
    assert panel._application_summary_dirty is True
    qtbot.waitUntil(
        lambda: (
            panel._application_view_publication is not None
            and panel._application_view_publication.generation == 5
        )
    )
    accepted = panel._application_view_publication
    assert accepted is not None
    assert accepted.generation == 5

    # The next normal panel refresh reads P2, rather than offering P1's stale
    # cross-fold placeholder as an incomplete result that needs recomputation.
    panel._refresh_application_query(view="Saliency Map")
    qtbot.waitUntil(lambda: panel.last_application_query is not None)
    query = panel.last_application_query
    assert query is not None
    assert query.diagnostics["visualization_publication_generation"] == 5


@pytest.mark.parametrize("has_results", [False, True])
def test_visualization_summary_query_keeps_qt_and_selectors_responsive(
    qtbot, has_results
) -> None:
    """A held summary query must not occupy the Qt event loop."""
    port = _VisualizationApplicationPort()
    port.publication = _publication(
        generation=4,
        revision=4,
        visualization=VisualizationStateSnapshot(
            saliency_coverage=[SaliencyRunCoverageSnapshot(plan_index=0, run_index=0)]
            if has_results
            else [],
        ),
    )
    panel = _panel(qtbot, port)
    with patch.object(panel, "on_update"):
        _prime_panel(panel, qtbot)
        panel.refresh_combos()
    port.visualize_gate = Event()
    port.visualize_entered = Event()
    ticks: list[bool] = []

    panel._refresh_application_query(view="Saliency Map")
    qtbot.waitUntil(port.visualize_entered.is_set, timeout=500)
    QTimer.singleShot(0, lambda: ticks.append(True))
    qtbot.waitUntil(lambda: bool(ticks), timeout=500)
    assert not port.visualize_gate.is_set()
    assert application_command_registry().active_count(panel) > 0
    assert panel.plan_combo.count() == int(has_results)
    assert panel.plan_combo.isEnabled() is has_results
    assert panel.run_combo.isEnabled()
    port.visualize_gate.set()
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)


def test_visualization_cleanup_ignores_a_late_summary_callback(qtbot) -> None:
    """Closing a panel fences its held summary-query callback."""
    port = _VisualizationApplicationPort()
    port.visualize_gate = Event()
    port.visualize_entered = Event()
    panel = _panel(qtbot, port)

    panel._refresh_application_query(view="Saliency Map")
    qtbot.waitUntil(port.visualize_entered.is_set, timeout=500)
    panel.cleanup()
    port.visualize_gate.set()
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
    assert panel.last_application_query is None


@pytest.mark.parametrize(
    "finish", ["ready", "cancel", "cancel-bound", "cleanup", "shutdown", "error"]
)
def test_one_saliency_action_can_share_the_opening_catalog(qtbot, finish) -> None:
    """Assistant may arrive while navigation is still reading this same catalog."""
    port = _VisualizationApplicationPort()
    port.visualize_gate = Event()
    port.visualize_entered = Event()
    port.publication = _publication(
        generation=4,
        revision=4,
        visualization=VisualizationStateSnapshot(
            saliency_coverage=[SaliencyRunCoverageSnapshot(plan_index=0, run_index=0)]
        ),
    )
    panel = _panel(qtbot, port)
    terminals = []
    resumed = []
    session = InteractionCompletionSession(
        request_id="saliency-opening-catalog",
        command_name="saliency",
        on_terminal=terminals.append,
    )

    def compute():
        resumed.append(panel.saliency_settings_generation())
        return InteractionOutcome.completed("Computed")

    if finish == "cancel-bound":
        with bind_interaction_completion(session):
            panel.update_panel()
    else:
        panel.update_panel()
    try:
        qtbot.waitUntil(port.visualize_entered.is_set)
        with bind_interaction_completion(session):
            assert panel._refresh_application_query(view="summary", on_ready=compute)
        assert session.has_scheduled_command
        assert not panel._refresh_application_query(
            view="summary",
            on_ready=lambda: pytest.fail("Second action overwrote first"),
        )
        assert application_command_registry().active_count(panel) == 1
        assert not terminals
        if finish.startswith("cancel"):
            session.cancel("User cancelled")
        elif finish == "cleanup":
            panel.cleanup()
        elif finish == "shutdown":
            panel.begin_native_render_shutdown()
        elif finish == "error":
            port.publication_after_visualize = port.publication
            port.superseded_outcome = "exception"
    finally:
        port.visualize_gate.set()
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
    assert port.commands == [VisualizeCommand(view="summary")]
    assert resumed == ([4] if finish == "ready" else [])
    (terminal,) = terminals
    if finish.startswith("cancel"):
        assert terminal.status is InteractionCompletionStatus.CANCELLED
        assert panel.last_application_query is not None
        assert panel.last_application_query.success
    elif finish == "error":
        assert terminal.status is InteractionCompletionStatus.FAILED
        assert terminal.message == "The asynchronous UI command failed."
    elif finish in {"cleanup", "shutdown"}:
        assert terminal.status is InteractionCompletionStatus.FAILED
    else:
        assert terminal.status is InteractionCompletionStatus.COMPLETED


@pytest.mark.parametrize("opening", [False, True])
@pytest.mark.parametrize("change_before_reply", [False, True])
def test_action_owned_summary_stale_result_never_starts_saliency(
    qtbot, opening, change_before_reply
) -> None:
    """A stale catalog read must fail its handoff before its compute callback."""
    port = _VisualizationApplicationPort()
    port.visualize_gate = Event()
    port.visualize_entered = Event()
    panel = _panel(qtbot, port)
    terminals = []
    session = InteractionCompletionSession(
        request_id="saliency-catalog-stale",
        command_name="saliency",
        on_terminal=terminals.append,
    )
    compute_after_catalog = MagicMock(
        return_value=InteractionOutcome.accepted("Saliency computation started.")
    )

    if opening:
        panel.update_panel()
        qtbot.waitUntil(port.visualize_entered.is_set)
    with bind_interaction_completion(session):
        assert panel._refresh_application_query(
            view="summary",
            on_ready=compute_after_catalog,
        )
    qtbot.waitUntil(port.visualize_entered.is_set, timeout=500)
    changed = _publication(
        generation=5,
        revision=5,
        visualization=VisualizationStateSnapshot(
            saliency_coverage=[SaliencyRunCoverageSnapshot(plan_index=0, run_index=0)]
        ),
    )
    if change_before_reply:
        port.publication = changed
    else:
        port.publication_after_visualize = changed
        port.notify_after_visualize = True
    port.visualize_gate.set()

    qtbot.waitUntil(lambda: bool(terminals), timeout=3_000)
    assert terminals[-1].status is InteractionCompletionStatus.FAILED
    compute_after_catalog.assert_not_called()
    assert not any(isinstance(command, SaliencyCommand) for command in port.commands)
    assert panel._application_view_publication is not None
    assert panel._application_view_publication.generation == 5


@pytest.mark.parametrize("refresh_method", ("on_update", "update_panel"))
@pytest.mark.parametrize(
    "refuse", [True, False], ids=["start-refusal", "worker-failure"]
)
def test_visualization_summary_failure_settles_once_publicly(
    qtbot, monkeypatch, refresh_method, refuse
):
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)

    def fail(_panel, _command, *, on_error, **_kwargs):
        if refuse:
            return False
        QTimer.singleShot(
            0,
            lambda: on_error((RuntimeError, RuntimeError("held read failed"), "trace")),
        )
        return True

    execute = MagicMock(side_effect=fail)
    monkeypatch.setattr(
        "XBrainLab.ui.panels.visualization.panel.execute_application_command_async",
        execute,
    )
    getattr(panel, refresh_method)()
    if not refuse:
        qtbot.waitUntil(
            lambda: panel.last_application_query is not None
            and panel.last_application_query.failed
            and panel._application_summary_dirty is False
        )
    assert panel.last_application_query is not None
    assert panel.last_application_query.failed
    assert panel._application_summary_dirty is False
    assert panel.tabs.currentWidget() is panel.tab_map
    assert not panel.tab_map.error_label.isHidden()
    assert panel.tab_map.error_label.text() == panel.last_application_query.message
    qtbot.wait(100)
    execute.assert_called_once()


@pytest.mark.parametrize("refresh_method", ("on_update", "update_panel"))
@pytest.mark.parametrize("superseded_outcome", ["success", "exception", "rejection"])
def test_visualization_retries_cross_fold_summary_after_terminal_publication(
    qtbot,
    refresh_method,
    superseded_outcome,
) -> None:
    """A selected Fold Set automatically renders P2, never P1's placeholder."""
    members = [
        {"plan_index": 0, "run_index": 0},
        {"plan_index": 1, "run_index": 0},
    ]
    placeholder = {
        "identity": {"members": members},
        "display_name": "All Folds",
        "run_label": "Run 1 (Summary)",
        "methods": [],
        "classes": [],
    }
    renderable = {
        **placeholder,
        "methods": ["Gradient"],
        "classes": [
            {
                "class_index": 0,
                "display_name": "left",
                "event_code": 0,
                "store_key": 0,
            },
        ],
    }
    coverage = SaliencyMethodCoverageSnapshot(
        method="Gradient",
        available=True,
        complete=True,
        classes=[
            SaliencyClassCoverageSnapshot(
                class_index=0,
                display_name="left",
                event_code=0,
                store_key=0,
                available=True,
            ),
        ],
    )
    p2 = _publication(
        generation=5,
        revision=5,
        visualization=VisualizationStateSnapshot(
            saliency_available=True,
            saliency_coverage=[
                SaliencyRunCoverageSnapshot(
                    plan_index=index,
                    run_index=0,
                    model_name="EEGNet",
                    methods=[coverage],
                )
                for index in range(2)
            ],
        ),
    )
    port = _VisualizationApplicationPort()
    port.visualization_diagnostics_by_generation[4] = {
        "evaluation_cross_fold_choices": [placeholder],
        "saliency_cross_fold_choices": [],
        "available_views": ["Saliency Map"],
        "plot_views_available": True,
    }
    port.visualization_diagnostics_by_generation[5] = {
        "evaluation_cross_fold_choices": [placeholder],
        "saliency_cross_fold_choices": [renderable],
        "available_views": ["Saliency Map"],
        "plot_views_available": True,
    }
    panel = _panel(qtbot, port)
    panel.update_panel()
    qtbot.waitUntil(lambda: panel.run_combo.currentData() is not None)
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
    selected = panel.run_combo.currentData()
    assert isinstance(selected, SaliencyCrossFoldIdentity)

    port.superseded_outcome = superseded_outcome
    port.publication_after_visualize = p2
    port.notify_after_visualize = True
    result_gate = Event()
    port.result_after_notification_gate = result_gate
    panel._application_summary_dirty = True
    requested = MagicMock()
    ledger = panel._application_render_ledger
    render_publication = ledger._render_publication
    render_attempts_before_result: list[int] = []

    def render_before_releasing_result(publication):
        result = render_publication(publication)
        if publication.generation == 5 and not render_attempts_before_result:
            assert not result_gate.is_set()
            render_attempts_before_result.append(publication.generation)
            # Release on the next GUI turn, after the real ledger has handled
            # this callback's status. Do not wait for a commit: fixed code must
            # defer P2 while its summary is still pending.
            QTimer.singleShot(0, result_gate.set)
        return result

    with (
        patch.object(panel, "_request_saliency_render", requested),
        patch.object(ledger, "_render_publication", render_before_releasing_result),
    ):
        try:
            getattr(panel, refresh_method)()
            qtbot.waitUntil(
                lambda: (
                    panel.last_application_query is not None
                    and panel.last_application_query.diagnostics.get(
                        "visualization_publication_generation"
                    )
                    == 5
                    and requested.called
                ),
                timeout=3000,
            )
        finally:
            result_gate.set()

    assert render_attempts_before_result == [5]
    assert panel.run_combo.currentData() == selected
    request = requested.call_args.args[0]
    assert request.run == selected
    assert request.publication_generation == 5


@pytest.mark.parametrize(
    "change",
    [
        {
            "irrelevant_summary": "A Data Import-only change.",
            "last_error": ErrorSnapshot(
                error_type="ImportError", message="A private import diagnostic."
            ),
        },
        {"progress_message": "Epoch 12 of 40"},
    ],
    ids=["import", "progress"],
)
def test_visualization_ignores_irrelevant_application_revision(qtbot, change):
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)
    _prime_panel(panel, qtbot)
    panel.update_panel = MagicMock()
    port.publish(
        _publication(generation=5, revision=5, visualization_marker=4, **change)
    )
    qtbot.wait(25)
    panel.update_panel.assert_not_called()
    assert panel._application_render_ledger.last_rendered_revision == 5


def test_visualization_cleanup_cancels_queued_publication_refresh(qtbot) -> None:
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)
    _prime_panel(panel, qtbot)
    panel.update_panel = MagicMock()
    port.publish(_publication(generation=5, revision=5))
    assert panel._application_render_ledger.timer.isActive()
    panel.cleanup()
    panel.cleanup()
    qtbot.wait(25)

    assert not panel._application_render_ledger.timer.isActive()
    assert port.unsubscribe_calls == 1
    panel.update_panel.assert_not_called()


@pytest.mark.parametrize("scenario", ["transient", "exhausted", "cleanup"])
def test_visualization_render_retry(qtbot, scenario):
    port = _VisualizationApplicationPort()
    panel = _panel(qtbot, port)
    _prime_panel(panel, qtbot)
    assert panel._application_render_ledger.last_rendered_revision == 4

    def publish(revision):
        port.publish(_publication(generation=revision, revision=revision))

    # One update starts the summary query. Its callback renders the accepted data.
    port.commands.clear()
    committed = check_render_retry(qtbot, panel, publish, 5, scenario, updates=2)
    assert len(port.commands) == (0 if scenario == "cleanup" else 1)
    assert panel.last_application_query is not None
    assert (
        panel.last_application_query.diagnostics["visualization_publication_generation"]
        == committed
    )
