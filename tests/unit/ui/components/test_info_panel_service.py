import ast
import weakref
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from PyQt6 import sip

from tests.unit.ui.panel_support import table_item
from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.backend.study import Study
from XBrainLab.ui.components.info_panel import AggregateInfoPanel
from XBrainLab.ui.components.info_panel_service import InfoPanelService


@pytest.fixture
def service():
    return InfoPanelService()


@pytest.fixture
def publication():
    with closing(ApplicationService(Study())) as app:
        return app.get_view_publication()


@pytest.mark.parametrize(
    "empty,accepted",
    [
        ({"stale": True}, True),
        ({"data_summary_rows": None}, True),
        ({"data_summary_rows": ()}, True),
        ({"data_summary_rows": ({"sampling_frequency": 10**500},)}, False),
    ],
)
def test_publication_updates_all_panels_and_replays_only_the_summary(
    service, qtbot, empty, accepted, publication
):
    publication = replace(
        publication, data_summary_rows=({"is_raw": True, "n_channels": 22},)
    )

    def register():
        panel = AggregateInfoPanel()
        qtbot.addWidget(panel)
        service.register(panel)
        return panel

    early = register()
    assert not early.has_data
    assert service.render_publication(publication)
    late = register()
    for panel in (early, late):
        assert panel.has_data
        assert table_item(panel.table, panel.row_map["Channels"], 1).text() == "22"
    assert service.render_publication(replace(publication, **empty)) is accepted
    panels = early, late, register()
    for panel in panels:
        assert not panel.has_data
        assert table_item(panel.table, panel.row_map["EEG files"], 1).text() == "-"
    assert service.render_publication(publication)
    assert all(panel.has_data for panel in panels)


def test_deleted_panel_does_not_prevent_another_from_rendering(
    service, qtbot, publication
):
    removed = AggregateInfoPanel()
    live = AggregateInfoPanel()
    qtbot.addWidget(live)
    service.register(removed)
    service.register(live)
    sip.delete(removed)
    assert service.render_publication(
        replace(publication, data_summary_rows=({"is_raw": True},))
    )
    assert live.has_data and removed not in service._listeners


def test_product_info_publication_has_one_owner_and_no_state_query_fallback():
    repo_root = Path(__file__).resolve().parents[4]
    main_window_source = (repo_root / "XBrainLab/ui/main_window.py").read_text(
        encoding="utf-8"
    )
    info_service_source = (
        repo_root / "XBrainLab/ui/components/info_panel_service.py"
    ).read_text(encoding="utf-8")

    main_tree = ast.parse(main_window_source)
    info_tree = ast.parse(info_service_source)
    class_names = [
        node.name
        for tree in (main_tree, info_tree)
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    ]
    publication_owner_classes = [
        node.name
        for tree in (main_tree, info_tree)
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        and {"register", "render_publication"}.issubset(
            {child.name for child in node.body if isinstance(child, ast.FunctionDef)}
        )
    ]
    data_list_queries = [
        node
        for tree in (main_tree, info_tree)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "QueryStateCommand"
        and any(
            keyword.arg == "query"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "data_lists"
            for keyword in node.keywords
        )
    ]
    product_owner_assignments = [
        node
        for node in ast.walk(main_tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
            and target.attr == "info_service"
            for target in node.targets
        )
    ]
    info_names = {node.id for node in ast.walk(info_tree) if isinstance(node, ast.Name)}

    assert class_names.count("InfoPanelService") == 1
    assert "_StartupInfoPanelService" not in class_names
    assert publication_owner_classes == ["InfoPanelService"]
    assert len(product_owner_assignments) == 1
    assert data_list_queries == []
    assert {
        "execute_application_command",
        "get_controller_for_compatibility_context",
        "QtObserverBridge",
    }.isdisjoint(info_names)


def test_weak_ref_cleanup(service):
    """Test that service doesn't hold strong refs to panels."""

    class MockPanel:
        def render_summary(self, values):
            pass

    panel = MockPanel()
    service.register(panel)
    reference = weakref.ref(panel)
    assert panel in service._listeners

    del panel
    assert reference() is None
    assert not service._listeners


@pytest.mark.parametrize(
    "relative_path",
    [
        "XBrainLab/ui/components/info_panel_service.py",
        "XBrainLab/ui/dialogs/dataset/data_splitting_dialog.py",
        "XBrainLab/ui/panels/dataset/sidebar.py",
    ],
)
def test_product_ui_runtime_contracts_do_not_import_unittest_mock(
    relative_path: str,
) -> None:
    repo_root = Path(__file__).resolve().parents[4]

    source = (repo_root / relative_path).read_text(encoding="utf-8")

    assert "unittest.mock" not in source
