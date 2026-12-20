"""Application view publications, training transitions and queued render retries."""

from dataclasses import replace

from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationViewPublication,
)
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.state import (
    ActiveTrainingSnapshot,
    ApplicationStateSnapshot,
    TrainingStateSnapshot,
)
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.ui.async_command_runner import QtApplicationCommandRunner


def detached_publication(*, generation=1, revision=1, state=None, verified=True):
    if state is None:
        state = ApplicationStateSnapshot.empty()
    return ApplicationViewPublication(
        generation=generation,
        revision=revision,
        state=state,
        capabilities=build_capability_policy(state),
        verified=verified,
    )


def training_states(run: TrainingRunIdentity, terminal: TrainingTerminalOutcome):
    finished = int(terminal.state is TrainingOutcomeState.COMPLETED)
    running = replace(
        ApplicationStateSnapshot.empty(),
        pipeline_stage="training",
        training=TrainingStateSnapshot(
            has_trainer=True,
            is_running=True,
            finished_run_count=0,
            terminal_outcome=TrainingTerminalOutcome(
                state=TrainingOutcomeState.RUNNING,
                run=run,
            ),
        ),
        active_training=ActiveTrainingSnapshot(
            has_trainer=True,
            is_running=True,
            finished_run_count=0,
        ),
    )
    after = replace(
        running,
        pipeline_stage="trained" if finished else "dataset_ready",
        training=replace(
            running.training,
            is_running=False,
            finished_run_count=finished,
            terminal_outcome=terminal,
        ),
        active_training=replace(
            running.active_training,
            is_running=False,
            finished_run_count=finished,
        ),
    )
    return running, after


class PublicationPort(Observable):
    def __init__(self, publication: ApplicationViewPublication) -> None:
        super().__init__()
        self.publication = publication
        self.unsubscribe_calls = 0

    def get_view_publication(self) -> ApplicationViewPublication:
        return self.publication

    def publish(self, publication: ApplicationViewPublication) -> None:
        self.publication = publication
        self.notify(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, publication)

    def unsubscribe(self, event_name, callback) -> None:
        self.unsubscribe_calls += 1
        super().unsubscribe(event_name, callback)


def hold_command_queue(monkeypatch):
    """Keep admission, busy target and callback wiring real. Pause at worker startup."""
    commands = []

    def hold(runner):
        commands.append(runner)
        return True

    monkeypatch.setattr(QtApplicationCommandRunner, "start", hold)
    return commands


def check_render_retry(qtbot, panel, publish, revision, scenario, *, updates=1):
    """Inject a failed update, then observe retries and the committed revision."""
    ledger = panel._application_render_ledger
    initial = ledger.last_rendered_revision
    assert scenario in {"transient", "rearm", "exhausted", "cleanup"}
    attempts = []
    update = panel.update_panel

    def render():
        current = panel._application_view_publication.revision
        attempts.append(current)
        if current == revision and (scenario != "transient" or len(attempts) == 1):
            raise RuntimeError("render failed")
        update()

    panel.update_panel = render
    publish(revision)
    if scenario == "transient":
        qtbot.waitUntil(lambda: ledger.last_rendered_revision == revision)
        assert attempts == [revision] * (1 + updates), attempts
    else:
        failures = [revision] * (3 if scenario == "exhausted" else 1)
        qtbot.waitUntil(lambda: attempts == failures)
        if scenario == "exhausted":
            qtbot.wait(100)
            assert attempts == failures
        assert ledger.last_rendered_revision == initial
        assert getattr(panel, "_last_application_revision", initial) == initial
        assert ledger.pending_publication.revision == revision
        assert ledger.timer.isActive()
        if scenario == "cleanup":
            panel.cleanup()
            qtbot.wait(100)
            assert attempts == failures
            assert ledger.last_rendered_revision == initial
        else:
            publish(revision + 1)
            qtbot.waitUntil(lambda: ledger.last_rendered_revision == revision + 1)
            assert attempts == failures + [revision + 1] * updates, attempts
    assert ledger.pending_publication is None
    assert not ledger.timer.isActive()
    return ledger.last_rendered_revision
