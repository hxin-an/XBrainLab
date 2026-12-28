from __future__ import annotations

from dataclasses import replace
from threading import Event
from typing import Never
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import QTimer

from tests.unit.ui.publication_support import (
    PublicationPort,
    check_render_retry,
    detached_publication,
)
from tests.unit.ui.visualization.render_view_spy import (
    covered_classes,
    observe_render_view,
    record_render_requests,
    render_publication,
    two_fold_saliency_choice,
)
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
    SaliencyRunCoverageSnapshot,
    VisualizationStateSnapshot,
)
from XBrainLab.backend.application.view_publication import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationViewPublication,
)
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionSession,
    InteractionCompletionStatus,
    InteractionOutcome,
    bind_interaction_completion,
)
from XBrainLab.ui.panels.visualization.panel import VisualizationPanel


def _publication(
    generation=4,
    *,
    visualization_marker=None,
    progress_message=None,
    irrelevant_summary=None,
    last_error=None,
    visualization=None,
) -> ApplicationViewPublication:
    initial = ApplicationStateSnapshot.empty()
    marker = generation if visualization_marker is None else visualization_marker
    state = replace(
        initial,
        training=replace(initial.training, progress_message=progress_message),
        visualization=visualization or VisualizationStateSnapshot(channel_count=marker),
        interpretation=replace(initial.interpretation, summary=irrelevant_summary),
        last_error=last_error,
    )
    return detached_publication(generation=generation, revision=generation, state=state)


def _single_run(generation):
    return _publication(
        generation,
        visualization=VisualizationStateSnapshot(
            saliency_coverage=[SaliencyRunCoverageSnapshot(plan_index=0, run_index=0)]
        ),
    )


class _VisualizationApplicationPort(PublicationPort):
    def __init__(self) -> None:
        super().__init__(_publication(4))
        self.publication_after_visualize: ApplicationViewPublication | None = None
        self.notify_after_visualize = False
        self.superseded_outcome = "success"
        self.visualization_diagnostics_by_generation: dict[int, dict[str, object]] = {}
        self.visualize_gate = Event()
        self.visualize_gate.set()
        self.visualize_entered = Event()
        self.result_after_notification_gate: Event | None = None
        self.commands: list[Command] = []

    def hold_read(self):
        self.visualize_entered.clear()
        self.visualize_gate.clear()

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
        self.visualize_entered.set()
        assert self.visualize_gate.wait(timeout=2), "Catalog read was not released"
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
    render_map=False,
) -> VisualizationPanel:
    service = get_application_service()
    service._execute_command = port.execute
    if render_map:
        service.get_view_publication = port.get_view_publication
        service.saliency_render.publish = render_publication
    panel = VisualizationPanel(
        query_port=service if render_map else port,
        publication_port=port,
        action_port=service,
    )
    if render_map:
        observe_render_view(panel.tab_map)

    panel.destroyed.connect(lambda *_: service.close())
    qtbot.addWidget(panel)
    return panel


@pytest.fixture
def port():
    catalog = _VisualizationApplicationPort()
    yield catalog
    # Release any active reader on failed GUI assertions, too.
    catalog.visualize_gate.set()
    if catalog.result_after_notification_gate is not None:
        catalog.result_after_notification_gate.set()


@pytest.fixture
def primed_panel(port, qtbot):
    panel = _panel(qtbot, port)
    panel.update_panel()
    qtbot.waitUntil(lambda: panel.last_application_query is not None)
    return panel


@pytest.mark.parametrize("busy_reads", [1, 10])
def test_catalog_contention_after_refresh_is_bounded(port, qtbot, busy_reads):
    """A busy snapshot must not erase results or keep requesting forever."""
    from XBrainLab.backend.application.results import rejected_precondition

    execute = port.execute
    calls = []

    def read(command, **kwargs):
        calls.append(command)
        if 1 < len(calls) <= busy_reads + 1:
            return rejected_precondition(
                command_name=command.name.value,
                message="Study is busy",
                state=port.publication.state,
                diagnostics={"application_busy": True, "state_preserved": True},
            )
        return execute(command, **kwargs)

    port.execute = read
    port.publication = _single_run(4)
    panel = _panel(qtbot, port)
    panel.update_panel()
    qtbot.waitUntil(
        lambda: panel.run_combo.count() == 1
        and panel.last_application_query is not None
    )
    first = panel.last_application_query
    panel.mark_refresh_dirty()
    panel.update_panel()
    qtbot.waitUntil(
        lambda: panel.last_application_query is not None
        and panel.last_application_query is not first
        and len(calls) >= 2
    )
    assert all(isinstance(command, VisualizeCommand) for command in calls)
    if busy_reads == 1:
        assert panel.last_application_query.success
        assert panel.run_combo.currentText() == "Run 1"
        assert len(calls) == 3
    else:
        assert panel.last_application_query.failed
        assert panel.tab_map.error_label.text() == "Study is busy"
        assert panel.tab_spectro.error_label.text() == "Study is busy"
        assert not panel.run_combo.isEnabled()
        assert not panel.saliency_settings_btn.isEnabled()
        assert panel.saliency_action_bar.isHidden()
        assert not panel.compute_saliency_btn.isEnabled()
        assert not panel.method_combo.isEnabled()
        assert not panel.sidebar.btn_saliency.isEnabled()
        qtbot.wait(100)
        assert len(calls) == 4
        busy_reads = 0
        panel.update_panel()
        qtbot.waitUntil(lambda: panel.last_application_query.success, timeout=1500)
        assert panel.run_combo.currentText() == "Run 1"
        assert panel.run_combo.isEnabled()
        assert panel.sidebar.btn_saliency.isEnabled()
        assert panel.saliency_settings_btn.isEnabled()
        assert len(calls) == 5


def test_inline_failure_refreshes_the_new_catalog_before_committing(
    port, primed_panel, qtbot
):
    panel = primed_panel
    assert panel.last_application_query is not None
    assert (
        panel.last_application_query.diagnostics["visualization_publication_generation"]
        == 4
    )

    port.publication = _publication(5)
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


def test_delayed_notification_cannot_discard_current_saliency_settings(port, qtbot):
    panel = _panel(qtbot, port)
    port.publish(_single_run(6))
    panel.update_panel()
    qtbot.waitUntil(lambda: panel.saliency_settings_generation() == 6)
    settings = {"methods": ["Gradient"]}
    assert panel.stage_saliency_params(settings, reviewed_generation=6)
    settings["methods"].clear()

    port.notify(
        APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        _publication(5),
    )

    assert panel._staged_saliency is not None
    assert panel._staged_saliency.generation == 6
    assert not panel._saliency_settings_review_required
    qtbot.waitUntil(lambda: panel._last_application_revision == 6)
    assert panel._application_view_publication == port.publication
    assert panel.saliency_settings_generation() == 6
    assert panel.pending_saliency_params == {"methods": ["Gradient"]}
    assert panel.saliency_action_title.text() == "Saliency settings ready"
    assert not panel._saliency_settings_review_required


def test_visualization_redelivery_during_summary_render_settles_once(
    port, qtbot
) -> None:
    """A repeated pending revision cannot invalidate its own accepted summary."""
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
    port,
    primed_panel,
    qtbot,
) -> None:
    panel = primed_panel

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
    port, primed_panel, qtbot, redeliver
) -> None:
    panel = primed_panel
    qtbot.waitUntil(
        lambda: panel._application_render_ledger.last_rendered_revision == 4
        and application_command_registry().active_count(panel) == 0
    )
    port.commands.clear()
    port.publish(_publication(5))
    if redeliver:
        port.notify(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, port.publication)
        port.notify(
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
            _publication(3),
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
    port,
    qtbot,
) -> None:
    """Do not retain P1's Fold Set placeholder after P2 published saliency."""
    panel = _panel(qtbot, port)
    port.publication_after_visualize = _publication(5)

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
    port, qtbot, has_results
) -> None:
    """A held summary query must not occupy the Qt event loop."""
    port.publication = (
        _single_run(4)
        if has_results
        else _publication(4, visualization=VisualizationStateSnapshot())
    )
    panel = _panel(qtbot, port)
    panel.update_panel()
    qtbot.waitUntil(lambda: panel.last_application_query is not None)
    panel.refresh_combos()
    port.hold_read()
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


def test_visualization_cleanup_ignores_a_late_summary_callback(port, qtbot) -> None:
    """Closing a panel fences its held summary-query callback."""
    port.hold_read()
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
def test_one_saliency_action_can_share_the_opening_catalog(port, qtbot, finish) -> None:
    """Assistant may arrive while navigation is still reading this same catalog."""
    port.hold_read()
    port.publication = _single_run(4)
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
    port, qtbot, opening, change_before_reply
) -> None:
    """A stale catalog read must fail its handoff before its compute callback."""
    port.hold_read()
    panel = _panel(qtbot, port)
    terminals = []
    session = InteractionCompletionSession(
        request_id="saliency-catalog-stale",
        command_name="saliency",
        on_terminal=terminals.append,
    )

    def compute_after_catalog():
        pytest.fail("Stale catalog resumed saliency computation")

    if opening:
        panel.update_panel()
        qtbot.waitUntil(port.visualize_entered.is_set)
    with bind_interaction_completion(session):
        assert panel._refresh_application_query(
            view="summary",
            on_ready=compute_after_catalog,
        )
    qtbot.waitUntil(port.visualize_entered.is_set, timeout=500)
    changed = _single_run(5)
    if change_before_reply:
        port.publication = changed
    else:
        port.publication_after_visualize = changed
        port.notify_after_visualize = True
    port.visualize_gate.set()

    qtbot.waitUntil(lambda: bool(terminals), timeout=3_000)
    assert terminals[-1].status is InteractionCompletionStatus.FAILED
    assert not any(isinstance(command, SaliencyCommand) for command in port.commands)
    assert panel._application_view_publication is not None
    assert panel._application_view_publication.generation == 5


@pytest.mark.parametrize("refresh_method", ("on_update", "update_panel"))
@pytest.mark.parametrize(
    "refuse", [True, False], ids=["start-refusal", "worker-failure"]
)
def test_visualization_summary_failure_settles_once_publicly(
    port, qtbot, monkeypatch, refresh_method, refuse
):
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
    port,
    qtbot,
    refresh_method,
    superseded_outcome,
) -> None:
    """A selected Fold Set automatically renders P2, never P1's placeholder."""
    renderable = two_fold_saliency_choice(event_code=0)
    placeholder = {**renderable, "methods": [], "classes": []}
    coverage = covered_classes(("left", 0, 0))
    p2 = _publication(
        5,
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
    for generation, choices in ((4, []), (5, [renderable])):
        port.visualization_diagnostics_by_generation[generation] = {
            "evaluation_cross_fold_choices": [placeholder],
            "saliency_cross_fold_choices": choices,
            "available_views": ["Saliency Map"],
            "plot_views_available": True,
        }
    panel = _panel(qtbot, port, render_map=True)
    requests = record_render_requests(panel)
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

    with patch.object(ledger, "_render_publication", render_before_releasing_result):
        try:
            getattr(panel, refresh_method)()
            qtbot.waitUntil(
                lambda: (
                    panel.last_application_query is not None
                    and panel.last_application_query.diagnostics.get(
                        "visualization_publication_generation"
                    )
                    == 5
                    and bool(panel.tab_map.frames)
                    and panel.native_render_work_idle()
                ),
                timeout=3000,
            )
        finally:
            result_gate.set()

    assert render_attempts_before_result == [5]
    assert panel.run_combo.currentData() == selected
    [request] = requests
    assert panel.tab_map.frames[0].publication.request == request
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
def test_visualization_ignores_irrelevant_application_revision(
    port, primed_panel, qtbot, change
):
    panel = primed_panel
    panel.update_panel = MagicMock()
    port.publish(_publication(5, visualization_marker=4, **change))
    qtbot.wait(25)
    panel.update_panel.assert_not_called()
    assert panel._application_render_ledger.last_rendered_revision == 5


def test_visualization_cleanup_cancels_queued_publication_refresh(
    port, primed_panel, qtbot
) -> None:
    panel = primed_panel
    panel.update_panel = MagicMock()
    port.publish(_publication(5))
    assert panel._application_render_ledger.timer.isActive()
    panel.cleanup()
    panel.cleanup()
    qtbot.wait(25)

    assert not panel._application_render_ledger.timer.isActive()
    assert port.unsubscribe_calls == 1
    panel.update_panel.assert_not_called()


@pytest.mark.parametrize("scenario", ["transient", "exhausted", "cleanup"])
def test_visualization_render_retry(port, primed_panel, qtbot, scenario):
    panel = primed_panel
    assert panel._application_render_ledger.last_rendered_revision == 4

    def publish(revision):
        port.publish(_publication(revision))

    # One update starts the summary query. Its callback renders the accepted data.
    port.commands.clear()
    committed = check_render_retry(qtbot, panel, publish, 5, scenario, updates=2)
    assert len(port.commands) == (0 if scenario == "cleanup" else 1)
    assert panel.last_application_query is not None
    assert (
        panel.last_application_query.diagnostics["visualization_publication_generation"]
        == committed
    )
