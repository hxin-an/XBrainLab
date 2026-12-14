from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from PyQt6.QtWidgets import QWidget

from tests.unit.ui.publication_support import PublicationPort, check_render_retry
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ErrorType,
    QueryStateCommand,
    get_application_service,
)
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.results import ChangedState, CommandResult
from XBrainLab.backend.study import Study
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.ui.application_capabilities import (
    execute_application_command,
)
from XBrainLab.ui.application_publication_renderer import (
    is_valid_application_view_publication,
)
from XBrainLab.ui.panels.dataset.panel import DatasetPanel
from XBrainLab.ui.panels.preprocess.panel import PreprocessPanel
from XBrainLab.ui.panels.training.panel import TrainingPanel


class _PublicationPort(PublicationPort):
    def __init__(self):
        baseline = get_application_service(Study()).get_view_publication()
        super().__init__(
            replace(
                baseline,
                generation=baseline.generation + 1,
                revision=baseline.revision + 1,
            )
        )


_PRIMARY_PANEL_KINDS = ("dataset", "preprocess", "training")


def _make_primary_panel(panel_kind: str, port: _PublicationPort) -> Any:
    if panel_kind == "dataset":
        return DatasetPanel(
            publication_port=port,
        )
    if panel_kind == "preprocess":
        return PreprocessPanel(publication_port=port)
    if panel_kind == "training":
        return TrainingPanel(
            query_port=port,
            publication_port=port,
            action_port=port,
            transient_port=port,
        )
    raise AssertionError(f"Unknown primary panel kind: {panel_kind}")


def _publish_revision(port: _PublicationPort, revision: int) -> None:
    port.publish(replace(port.publication, revision=revision))


def test_application_view_publication_validator_has_structural_contract() -> None:
    """Revision shape admission is shared; queue ordering remains panel-owned."""
    baseline = _PublicationPort().publication
    stale_revision = max(1, baseline.revision - 1)

    assert is_valid_application_view_publication(baseline) is True
    for revision in (baseline.revision, stale_revision):
        assert (
            is_valid_application_view_publication(replace(baseline, revision=revision))
            is True
        )
    for invalid in (True, 0, -1, "1"):
        assert (
            is_valid_application_view_publication(replace(baseline, revision=invalid))
            is False
        )
    assert is_valid_application_view_publication(object()) is False


@pytest.fixture(params=_PRIMARY_PANEL_KINDS)
def primary_panel(qtbot, request):
    port = _PublicationPort()
    panel = _make_primary_panel(request.param, port)
    qtbot.addWidget(panel)
    return panel, port


def test_primary_panel_commits_revision_only_after_render_succeeds(
    qtbot,
    primary_panel,
) -> None:
    panel, port = primary_panel
    revision = port.publication.revision + 2
    rendered_ledger_during_render: list[int] = []
    panel.update_panel = lambda: rendered_ledger_during_render.append(
        panel._last_application_revision
    )

    # Retain the no-publication observation window for every primary panel.
    qtbot.wait(25)
    assert rendered_ledger_during_render == []

    _publish_revision(port, revision)

    assert panel._last_application_revision == 0
    assert rendered_ledger_during_render == []
    qtbot.waitUntil(lambda: rendered_ledger_during_render == [0])
    assert panel._last_application_revision == revision


@pytest.mark.parametrize("scenario", ["transient", "exhausted", "rearm", "cleanup"])
def test_primary_panel_render_retry(qtbot, primary_panel, scenario):
    panel, port = primary_panel
    panel.update_panel = MagicMock(return_value=None)
    assert panel._application_render_ledger.last_rendered_revision == 0
    committed = check_render_retry(
        qtbot,
        panel,
        lambda revision: _publish_revision(port, revision),
        port.publication.revision + 2,
        scenario,
    )
    assert panel._last_application_revision == committed


def test_primary_panel_coalesces_pending_revisions_to_newest(
    qtbot,
    primary_panel,
) -> None:
    panel, port = primary_panel
    first_revision = port.publication.revision + 2
    newest_revision = first_revision + 1
    renders: list[int] = []
    panel.update_panel = lambda: renders.append(
        panel._application_view_publication.revision
    )

    _publish_revision(port, first_revision)
    _publish_revision(port, newest_revision)
    _publish_revision(port, newest_revision)
    port.notify(
        APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        replace(port.publication, revision=first_revision),
    )
    if isinstance(panel, TrainingPanel):
        assert panel._application_view_publication == port.publication

    assert renders == []
    qtbot.waitUntil(lambda: renders == [newest_revision])
    assert panel._last_application_revision == newest_revision
    assert panel._application_render_ledger.pending_publication is None


def test_primary_panel_cleanup_cancels_pending_revision_without_render(
    qtbot,
    primary_panel,
) -> None:
    panel, port = primary_panel
    revision = port.publication.revision + 2
    panel.update_panel = MagicMock()

    _publish_revision(port, revision)
    panel.cleanup()
    qtbot.wait(25)

    panel.update_panel.assert_not_called()
    assert panel._last_application_revision == 0
    assert panel._application_render_ledger.pending_publication is None


def test_primary_panel_does_not_redraw_successful_duplicate_or_stale_revision(
    qtbot,
    primary_panel,
) -> None:
    panel, port = primary_panel
    revision = port.publication.revision + 3
    renders: list[int] = []
    panel.update_panel = lambda: renders.append(
        panel._application_view_publication.revision
    )

    _publish_revision(port, revision)
    qtbot.waitUntil(lambda: renders == [revision])

    _publish_revision(port, revision)
    _publish_revision(port, revision - 1)
    qtbot.wait(25)

    assert renders == [revision]
    assert panel._last_application_revision == revision


@pytest.mark.parametrize(
    ("diagnostics", "message"),
    [
        ({}, None),
        (
            {"application_busy": True},
            "Application state is changing. Retry this query shortly.",
        ),
        (
            {"stale_publication": True},
            "Workflow state changed while this confirmed action was pending.",
        ),
    ],
    ids=["unavailable", "busy", "stale"],
)
def test_dataset_query_failure_retries_without_reporting_empty_data(
    qtbot, caplog, monkeypatch, diagnostics, message
):
    port = _PublicationPort()
    panel = DatasetPanel(publication_port=port)
    qtbot.addWidget(panel)
    revision = port.publication.revision + 2
    result = CommandResult.failure_result(
        command_name="query_state",
        message=message or "query unavailable",
        state=None,
        changed_state=ChangedState(),
        error_type=ErrorType.RUNTIME,
        recoverable=bool(message),
        diagnostics=diagnostics,
    )
    if message:
        panel.table.setRowCount(1)
        panel.data_surface.setCurrentWidget(panel.table)
    caplog.set_level(logging.ERROR)
    execute = MagicMock(return_value=result)
    monkeypatch.setattr(
        "XBrainLab.ui.panels.dataset.panel.execute_application_command", execute
    )
    _publish_revision(port, revision)
    qtbot.waitUntil(lambda: execute.call_count >= 1)
    assert panel._last_application_revision == 0
    pending = panel._application_render_ledger.pending_publication
    assert pending is not None
    assert pending.revision == revision
    if message:
        assert panel.data_surface.currentWidget() is panel.table
        assert panel.table.rowCount() == 1
        assert "Dataset data-list query failed" not in caplog.text
        assert "Dataset application publication render failed" not in caplog.text
    else:
        assert panel.data_surface.currentWidget() is panel.empty_state
        assert panel.empty_state_title.text() == "Dataset view unavailable"

    execute.return_value = CommandResult.success_result(
        command_name="query_state",
        message="ok",
        state=None,
        changed_state=ChangedState(),
        diagnostics={"raw_rows": []},
    )
    qtbot.waitUntil(lambda: panel._last_application_revision == revision)
    assert panel._application_render_ledger.pending_publication is None
    assert panel.empty_state_title.text() == "No EEG data loaded"


def test_preprocess_render_uses_queued_publication_for_filtering_readiness(
    qtbot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient live read cannot override the revision being rendered."""
    port = _PublicationPort()
    panel = PreprocessPanel(publication_port=port)
    qtbot.addWidget(panel)
    ready_state = replace(
        port.publication.state,
        active_dataset=replace(
            port.publication.state.active_dataset,
            has_raw_data=True,
            has_preprocessed_data=True,
        ),
    )
    ready = replace(
        port.publication,
        state=ready_state,
        capabilities=build_capability_policy(ready_state),
        generation=port.publication.generation + 1,
        revision=port.publication.revision + 1,
    )
    transient = replace(
        ready,
        verified=False,
        stale=True,
        refresh_error="background montage publication is committing",
    )
    monkeypatch.setattr(
        "XBrainLab.ui.panels.preprocess.sidebar.get_application_view_publication",
        lambda _context: transient,
    )

    def read_render():
        if retry:
            raise RuntimeError("forced render retry")

    retry = False
    monkeypatch.setattr(panel, "_query_render_publication", read_render)

    port.publish(ready)

    qtbot.waitUntil(lambda: panel._last_application_revision == ready.revision)
    assert panel.sidebar.btn_filter.isEnabled() is True

    panel.sidebar.set_busy(True)
    assert panel.sidebar.btn_filter.isEnabled() is False
    panel.sidebar.set_busy(False)

    assert panel.sidebar.btn_filter.isEnabled() is True

    pending_ready = replace(ready, revision=ready.revision + 1)
    retry = True
    port.publish(pending_ready)
    qtbot.waitUntil(
        lambda: (
            panel._application_render_ledger.pending_publication is not None
            and panel._application_render_ledger.pending_publication.revision
            == pending_ready.revision
            and panel.sidebar.btn_filter.isEnabled()
        )
    )

    panel.sidebar.set_busy(True)
    panel.sidebar.set_busy(False)

    assert panel.sidebar.btn_filter.isEnabled() is True
    assert panel._last_application_revision == ready.revision


def test_training_state_render_uses_publication_while_progress_stays_transient(
    qtbot,
) -> None:
    port = _PublicationPort()
    transient_port = Observable()
    panel = TrainingPanel(
        query_port=MagicMock(),
        publication_port=port,
        action_port=MagicMock(),
        transient_port=transient_port,
    )
    qtbot.addWidget(panel)
    renders: list[int] = []
    port.publication = replace(port.publication, training_history=())
    cast(Any, panel).update_panel = lambda: renders.append(port.publication.revision)
    panel.history_table.setRowCount(1)
    initial_revision = panel._last_application_revision
    initial_start_enabled = panel.sidebar.btn_start.isEnabled()
    initial_stop_enabled = panel.sidebar.btn_stop.isEnabled()

    transient_port.notify("training_updated")
    qtbot.waitUntil(lambda: panel.history_table.rowCount() == 0)
    assert renders == []
    assert panel._rendered_training_running is None
    assert panel._last_application_revision == initial_revision
    assert panel._application_render_ledger.pending_publication is None
    assert panel.sidebar.btn_start.isEnabled() is initial_start_enabled
    assert panel.sidebar.btn_stop.isEnabled() is initial_stop_enabled

    port.notify(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, port.publication)

    assert renders == []
    qtbot.waitUntil(lambda: renders == [port.publication.revision])


def test_sync_product_command_result_does_not_refresh_workflow_panels(qtbot) -> None:
    context = QWidget()
    qtbot.addWidget(context)
    updates = SimpleNamespace(dataset=0, preprocess=0, training=0, info=0)

    class _Panel:
        def __init__(self, name: str) -> None:
            self._name = name

        def mark_refresh_dirty(self) -> None:
            pass

        def update_panel(self) -> None:
            setattr(updates, self._name, getattr(updates, self._name) + 1)

    main_window = SimpleNamespace(
        study=Study(),
        stack=object(),
        dataset_panel=_Panel("dataset"),
        preprocess_panel=_Panel("preprocess"),
        training_panel=_Panel("training"),
        evaluation_panel=None,
        visualization_panel=None,
        info_service=SimpleNamespace(
            render_publication=lambda _: setattr(updates, "info", updates.info + 1)
        ),
    )
    cast(Any, context).main_window = main_window
    result = CommandResult.success_result(
        command_name="query_state",
        message="State changed.",
        state=None,
        changed_state=ChangedState(raw_changed=True),
    )
    runtime = MagicMock()
    runtime.execute.return_value = result

    observed = execute_application_command(
        context,
        QueryStateCommand(),
        runtime=runtime,
    )

    assert observed is result
    assert updates == SimpleNamespace(dataset=0, preprocess=0, training=0, info=0)
