import hashlib
import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import numpy as np
import pytest
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PIL import Image
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from scripts.validation import (
    capture_visualization_render_walkthrough as capture_script,
)
from scripts.validation.capture_artifacts import (
    capture_widget_scope,
    source_identity_digest,
)
from scripts.validation.capture_visualization_render_walkthrough import (
    ROOT,
    _artifact_path,
    _capture_matplotlib_window,
    _compose_native_framebuffer,
    _compute_saliency_for_capture,
    _control_label_pair_gaps,
    _explanation_context_from_panel,
    _matplotlib_layout_evidence,
    _prepare_tiny_trained_state,
    _provenance_context_matches,
    _read_screenshot,
    _runtime_claims,
    _screenshot_record,
    _screenshot_region_evidence,
    _three_d_runtime_contract,
    _visible_label_text,
    _wait_for_3d_capture_terminal_state,
    _wait_for_saliency_render,
    stable_artifact_payload,
    validate_visualization_render_payload,
)
from XBrainLab.backend.application import (
    ApplicationStateSnapshot,
    ApplyMontageCommand,
    SaliencyCommand,
    TrainCommand,
)
from XBrainLab.backend.application.montage_capability import (
    montage_geometry_capabilities,
)
from XBrainLab.ui.interaction_outcome import InteractionOutcome


@pytest.fixture
def exception_hook():
    original = capture_script.sys.excepthook
    try:
        yield original
    finally:
        capture_script.sys.excepthook = original


@pytest.mark.parametrize("unexpected", [False, True])
def test_failed_training_preparation_releases_real_service_and_exception_hook(
    qapp, tmp_path, monkeypatch, unexpected, observe_services, exception_hook
) -> None:
    services = observe_services(capture_script)
    monkeypatch.setattr(capture_script, "collect_source_identity", lambda *_a, **_k: {})
    if unexpected:

        def fail_preparation(*_args):
            raise OSError("preparation failed")

        monkeypatch.setattr(
            capture_script, "prepare_training_dataset_ready_state", fail_preparation
        )

    def capture():
        return capture_script.run_visualization_render_walkthrough(
            qapp,
            tmp_path,
            tmp_path / "training",
            1,
            source_path=tmp_path / "missing.fif",
        )

    if unexpected:
        with pytest.raises(OSError, match="preparation failed"):
            capture()
    else:
        payload = capture()
        assert payload["status"] == "failed"
        assert payload["failure_reason"] == "Dataset preparation failed."
    assert services and all(service.is_closed for service in services)
    assert capture_script.sys.excepthook is exception_hook


def test_failed_capture_after_confirmed_training_leaves_subsequent_dialogs_alone(
    qapp, qtbot, tmp_path, monkeypatch
):
    """Inspect real training commands, then interrupt capture after showing the window."""
    commands = []

    def train(app, service, *args):
        with patch.object(service, "execute", wraps=service.execute) as execute:
            trained = _prepare_tiny_trained_state(app, service, *args)
        commands.extend(call.args[0] for call in execute.call_args_list)
        return trained

    def fail_layout(*_args):
        raise RuntimeError("layout failed")

    monkeypatch.setattr(capture_script, "_prepare_tiny_trained_state", train)
    monkeypatch.setattr(
        capture_script, "settle_window_geometry_for_capture", fail_layout
    )
    source = capture_script.write_training_ready_raw_fif(tmp_path / "test_raw.fif")
    with pytest.raises(RuntimeError, match="layout failed"):
        capture_script.run_visualization_render_walkthrough(
            qapp, tmp_path, tmp_path / "training", 60, source_path=source
        )

    saliency = next(
        command for command in commands if isinstance(command, SaliencyCommand)
    )
    assert saliency.method == "Gradient"
    assert saliency.params == {}
    assert isinstance(commands[-1], TrainCommand)
    assert commands[-1].confirmed is True
    assert commands[-1].interactive is False
    montage = next(
        command for command in commands if isinstance(command, ApplyMontageCommand)
    )
    supports_topographic, supports_three_dimensional = montage_geometry_capabilities(
        tuple(tuple(position) for position in montage.positions),
        coordinate_dimension=3,
    )
    assert supports_topographic is True
    assert supports_three_dimensional is True

    dialog = QMessageBox()
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.wait(200)
    assert dialog.isVisible()


def test_main_output_failure_preserves_exception_hook(tmp_path, exception_hook):
    output = tmp_path / "not-a-directory"
    output.write_text("existing caller data", encoding="utf-8")
    with pytest.raises(FileExistsError):
        capture_script.main(["--output-dir", str(output)])
    assert capture_script.sys.excepthook is exception_hook
    assert output.read_text(encoding="utf-8") == "existing caller data"


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(("status", "exit_code"), [("passed", 0), ("failed", 1)])
def test_main_preserves_training_directory_on_rerun(
    tmp_path, monkeypatch, qapp, existing, status, exit_code
) -> None:
    training_dir = tmp_path / "training outputs 測試"
    previous = training_dir / "unrelated" / "keep.bin"
    if existing:
        previous.parent.mkdir(parents=True)
        previous.write_bytes(b"caller-owned data")
    output_dir = tmp_path / "capture artifacts"
    produced = training_dir / "earlier-run.bin"
    sources = []

    def capture(app, output, training, timeout, *, source_path=None):
        assert source_path is not None, "Each capture must own its EEG source"
        assert source_path.is_file()
        assert app is qapp
        assert output == output_dir
        assert training == training_dir
        assert training.is_dir()
        assert timeout == 3
        if existing:
            assert previous.read_bytes() == b"caller-owned data"
        if sources:
            assert produced.read_bytes() == b"previous capture output"
        produced.write_bytes(b"previous capture output")
        sources.append(source_path)
        return {
            "status": status,
            "dataset_preparation": {"ok": True},
            "elapsed_seconds": 0.0,
        }

    monkeypatch.setattr(capture_script, "run_visualization_render_walkthrough", capture)
    argv = [
        "--output-dir",
        str(output_dir),
        "--training-output-dir",
        str(training_dir),
        "--timeout-seconds",
        "3",
    ]
    for _ in range(2):
        assert capture_script.main(argv) == exit_code
        artifact = json.loads((output_dir / capture_script.JSON_ARTIFACT).read_text())
        assert artifact["status"] == status
    assert len(sources) == 2
    assert sources[0] != sources[1]
    assert all(not source.parent.exists() for source in sources)


def test_capture_saliency_uses_explicit_panel_action_and_waits_for_terminal(
    qapp,
) -> None:
    button = QWidget()
    button.setProperty("operationPhase", "idle")

    class Panel:
        compute_calls = 0
        compute_saliency_btn = button

        def compute_saliency(self):
            self.compute_calls += 1
            QTimer.singleShot(
                10,
                lambda: button.setProperty("operationPhase", "completed"),
            )
            return InteractionOutcome.accepted("Saliency computation started.")

    class Service:
        # The panel can finish before the saliency publication arrives.
        completed_polls = 0

        def get_state(self):
            if button.property("operationPhase") == "completed":
                self.completed_polls += 1
            state = ApplicationStateSnapshot.empty()
            return replace(
                state,
                visualization=replace(
                    state.visualization, saliency_available=self.completed_polls >= 2
                ),
            )

    panel = Panel()
    evidence = _compute_saliency_for_capture(qapp, panel, Service(), timeout_seconds=1)

    assert panel.compute_calls == 1
    assert evidence == {
        "ok": True,
        "action_status": "accepted",
        "action_message": "Saliency computation started.",
        "operation_phase": "completed",
        "saliency_available": True,
    }


def test_explanation_context_comes_from_information_control(qapp) -> None:
    expected = "A01T.gdf +2 files · Fold 1 · Run 1 · True class · Mean over EEG epochs"
    tabs = QTabWidget()
    tabs.setToolTip(expected)
    panel = SimpleNamespace(tabs=tabs)

    assert _explanation_context_from_panel(panel) == expected


def test_visualization_provenance_contract_requires_result_identity() -> None:
    aggregation = "True class · Mean over EEG epochs"
    for prefix, valid in (
        ("A01T.gdf +2 files · Fold 1 · Run 1 · ", True),
        ("A01T.gdf +2 files · Fold 1 (Subject-0-1) · Run 1 · ", True),
        ("", False),
        ("Fold 1 · Run 1 · ", False),
        ("A01T.gdf +2 files · Fold 0 · Run 1 · ", False),
        ("A01T.gdf +2 files · Fold 1 () · Run 1 · ", False),
        ("A01T.gdf +2 files · Fold 1 (Subject-0-1) stale · Run 1 · ", False),
    ):
        assert (
            _provenance_context_matches(prefix + aggregation, aggregation) is valid
        ), prefix


@pytest.fixture
def render_panel(qapp):
    view = cast(Any, QWidget())
    view.active_render_generation = 2
    view.canvas = QLabel(view)
    view.canvas.show()
    view.error_label = QLabel("Rendering saliency...", view)
    view.error_label.hide()
    view.native_render_work_idle = lambda: True

    tabs = QTabWidget()
    tabs.addTab(view, "Saliency Map")
    tabs.show()

    def refresh(index):
        # The panel coalesces duplicate requests until the terminal callback.
        if tabs.widget(index) not in panel._native_render_bindings:
            view.active_render_generation += 1

    panel = SimpleNamespace(
        tabs=tabs,
        _native_render_bindings={},
        on_tab_changed=refresh,
    )
    yield panel, view
    tabs.close()


def test_capture_refreshes_only_after_existing_render_finishes(qapp, render_panel):
    panel, view = render_panel
    panel._native_render_bindings[view] = object()
    QTimer.singleShot(10, panel._native_render_bindings.clear)

    assert _wait_for_saliency_render(qapp, panel, 0, timeout_ms=1000)
    assert view.active_render_generation == 3


@pytest.mark.parametrize("pending", ["previous", "worker", "stale", "hidden"])
def test_capture_rejects_unfinished_or_stale_render(qapp, render_panel, pending):
    panel, view = render_panel
    if pending == "previous":
        panel._native_render_bindings[view] = object()
    elif pending == "worker":
        view.native_render_work_idle = lambda: False
    elif pending == "stale":
        panel.on_tab_changed = lambda index: None
    else:
        panel.tabs.setCurrentIndex(panel.tabs.addTab(QWidget(), "Other"))
    assert not _wait_for_saliency_render(qapp, panel, 0, timeout_ms=20)


@pytest.mark.parametrize("busy", [True, False])
def test_capture_deadline_includes_event_delivery(render_panel, monkeypatch, busy):
    panel, view = render_panel
    if busy:
        panel._native_render_bindings[view] = object()

    def finish():
        panel._native_render_bindings.clear()
        clock.monotonic = lambda: 2.0

    clock = SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda _: None)
    monkeypatch.setattr(capture_script, "time", clock)
    app = cast(Any, SimpleNamespace(processEvents=finish))
    assert not _wait_for_saliency_render(app, panel, 0, timeout_ms=1000)
    assert view.active_render_generation == (2 if busy else 3)


def test_capture_waits_for_worker_despite_visible_canvas(qapp, render_panel):
    panel, view = render_panel
    view.native_render_work_idle = lambda: False

    def finish():
        view.native_render_work_idle = lambda: True

    QTimer.singleShot(10, finish)
    assert _wait_for_saliency_render(qapp, panel, 0, timeout_ms=1000)
    assert view.native_render_work_idle()


@pytest.mark.parametrize(
    "loading_message",
    [
        "Rendering saliency...",
        "Loading saliency visualization...",
        "Preparing the All Folds saliency summary...",
    ],
)
def test_capture_waits_for_loading_text_to_be_hidden(
    qapp, render_panel, loading_message
):
    panel, view = render_panel
    view.error_label.setText(loading_message)
    view.error_label.show()
    QTimer.singleShot(10, view.error_label.hide)
    assert _wait_for_saliency_render(qapp, panel, 0, timeout_ms=1000)
    assert view.error_label.isHidden()


def test_wait_for_3d_capture_observes_runtime_probe_terminal_state(qapp) -> None:
    widget = cast(Any, QWidget())
    label = QLabel("Checking 3D runtime...", widget)
    label.show()
    widget._runtime_probe_worker = object()
    widget._engine_worker = None
    widget.plotter_widget = None

    def finish_probe() -> None:
        widget._runtime_probe_worker = None
        label.setText(
            "3D rendering requires an interactive OpenGL desktop session. "
            "Use the desktop launcher, or switch to Saliency Map, Spectrogram, "
            "or Topographic Map in this headless environment."
        )

    # The product probe may take longer than the former fixed 500 ms delay.
    QTimer.singleShot(650, finish_probe)

    terminal = _wait_for_3d_capture_terminal_state(
        qapp,
        widget,
        timeout_ms=2000,
    )

    assert terminal["settled"] is True
    assert terminal["outcome"] == "blocked"


def test_three_d_runtime_contract_blocks_noninteractive_platforms() -> None:
    for platform_name, environment in (
        ("offscreen", {}),
        ("minimal", {}),
        ("xcb", {"PYVISTA_OFF_SCREEN": "true"}),
    ):
        contract = _three_d_runtime_contract(
            platform_name=platform_name,
            environment=environment,
        )

        assert contract["expected_outcome"] == "blocked"
        assert contract["interactive_display"] is False


def test_three_d_runtime_contract_requires_interactive_render_on_xcb() -> None:
    contract = _three_d_runtime_contract(
        platform_name="xcb",
        environment={"DISPLAY": ":99", "PYVISTA_OFF_SCREEN": "0"},
    )

    assert contract["expected_outcome"] == "rendered"
    assert contract["interactive_display"] is True
    assert contract["qt_platform"] == "xcb"
    assert contract["capture_method"] == "vtk_framebuffer_composite"


def test_native_framebuffer_composite_places_render_in_plotter_geometry() -> None:
    image = Image.new("RGB", (200, 120), (24, 28, 32))
    framebuffer = np.zeros((30, 40, 3), dtype=np.uint8)
    framebuffer[:, :, 0] = 180
    framebuffer[:, :, 1] = 70
    framebuffer[:, :, 2] = 45

    _compose_native_framebuffer(
        image,
        framebuffer,
        region_geometry={"x": 20, "y": 10, "width": 80, "height": 60},
        window_size={"width": 200, "height": 120},
    )

    assert image.getpixel((10, 10)) == (24, 28, 32)
    assert image.getpixel((60, 40)) == (180, 70, 45)


@pytest.fixture
def capture_canvas(qapp):
    """Render the same distinct RGB surface through the real QtAgg backend."""
    return FigureCanvasQTAgg(Figure(figsize=(2, 2), dpi=80, facecolor="#b4462d"))


@pytest.mark.parametrize("fallback", [False, True])
def test_matplotlib_window_capture_composes_canvas_without_losing_shell(
    qapp,
    tmp_path,
    fallback,
    capture_canvas,
    monkeypatch,
) -> None:
    window = QMainWindow()
    content = QWidget()
    layout = QVBoxLayout(content)
    header = QLabel("Visualization shell")
    header.setStyleSheet("background: rgb(40, 45, 50); color: white;")
    header.setFixedHeight(30)
    canvas = capture_canvas
    # A widget grab includes this child, but an Agg framebuffer cannot.
    overlay = QWidget(canvas)
    overlay.setGeometry(20, 20, 140, 120)
    overlay.setStyleSheet("background: rgb(160, 80, 55);")
    if fallback:

        def released():
            raise RuntimeError("renderer was released")

        monkeypatch.setattr(canvas, "buffer_rgba", released)
    canvas.setMinimumSize(160, 160)
    footer = QLabel("Application status")
    footer.setStyleSheet("background: rgb(35, 40, 45); color: white;")
    footer.setFixedHeight(30)
    layout.addWidget(header)
    layout.addWidget(canvas, 1)
    layout.addWidget(footer)
    window.setCentralWidget(content)
    window.resize(240, 280)
    window.show()
    qapp.processEvents()
    geometry = capture_script._widget_geometry(canvas, window)
    screenshot = tmp_path / "matplotlib-window.png"

    capture_code = _capture_matplotlib_window(
        window,
        canvas,
        screenshot,
        canvas_geometry=geometry,
    )

    assert capture_code == 0
    assert canvas.isVisible()
    with Image.open(screenshot) as image:
        expected = (160, 80, 55) if fallback else (180, 70, 45)
        assert image.getpixel((120, 120)) == expected
        assert image.getpixel((20, 15)) != expected


@pytest.mark.parametrize("fault", ["none", "missing_scrollbar", "shell_error"])
def test_matplotlib_window_capture_preserves_scroll_area_canvas(
    qapp, tmp_path, monkeypatch, fault, capture_canvas
) -> None:
    canvas = capture_canvas
    window = QMainWindow()
    content = QWidget()
    layout = QHBoxLayout(content)
    scroll_area = QScrollArea()
    scroll_area.setWidgetResizable(False)
    canvas.setFixedSize(460, 380)
    scroll_area.setWidget(canvas)
    sidebar = QLabel("Sidebar")
    sidebar.setStyleSheet("background: rgb(20, 150, 40); color: white;")
    sidebar.setFixedWidth(90)
    layout.addWidget(scroll_area, 1)
    layout.addWidget(sidebar)
    window.setCentralWidget(content)
    window.resize(340, 240)
    window.show()
    qapp.processEvents()
    horizontal = scroll_area.horizontalScrollBar()
    vertical = scroll_area.verticalScrollBar()
    assert horizontal is not None and vertical is not None
    horizontal.setValue(33)
    vertical.setValue(47)
    assert (horizontal.value(), vertical.value()) == (33, 47)
    geometry = capture_script._widget_geometry(canvas, window)
    screenshot = tmp_path / "scrollable-matplotlib-window.png"

    captured_scroll = []
    capture_window = capture_script._grab_window

    def observe_capture(*args, **kwargs):
        assert scroll_area.widget() is canvas
        assert not canvas.isVisible()
        captured_scroll.append((horizontal.value(), vertical.value()))
        if fault == "shell_error":
            raise RuntimeError("lost capture surface")
        return capture_window(*args, **kwargs)

    monkeypatch.setattr(capture_script, "_grab_window", observe_capture)
    if fault == "missing_scrollbar":
        monkeypatch.setattr(scroll_area, "horizontalScrollBar", lambda: None)
    capture_code = _capture_matplotlib_window(
        window,
        canvas,
        screenshot,
        canvas_geometry=geometry,
    )

    assert captured_scroll == ([] if fault == "missing_scrollbar" else [(33, 47)])
    assert capture_code == (0 if fault == "none" else 3)
    assert (horizontal.value(), vertical.value()) == (33, 47)
    assert scroll_area.widget() is canvas
    assert canvas.isVisible()
    assert not canvas.sizePolicy().retainSizeWhenHidden()
    if fault != "none":
        assert not screenshot.exists()
        return
    with Image.open(screenshot) as image:
        assert image.getpixel((geometry["x"] + 10, geometry["y"] + 10)) == (180, 70, 45)
        pixel = image.getpixel((300, 120))
        assert isinstance(pixel, tuple) and len(pixel) == 3
        red, green, blue = pixel
        assert green > blue > red


@pytest.mark.parametrize("platform_name", ["xcb", "windows", "cocoa"])
def test_three_d_artifact_claims_follow_the_actual_runtime(platform_name) -> None:
    blocked = _three_d_runtime_contract(
        platform_name="offscreen",
        environment={"QT_QPA_PLATFORM": "offscreen"},
    )
    interactive = _three_d_runtime_contract(
        platform_name=platform_name,
        environment={"QT_QPA_PLATFORM": platform_name},
    )

    blocked_metadata, blocked_boundary = _runtime_claims(blocked)
    interactive_metadata, interactive_boundary = _runtime_claims(interactive)

    assert "offscreen" in blocked_metadata["environment"]
    assert "3D blocked state" in blocked_metadata["supports"]
    assert "interactive 3D render" in blocked_metadata["does_not_support"]
    assert platform_name in interactive_metadata["environment"]
    assert "interactive 3D render" in interactive_metadata["supports"]
    assert "interactive 3D render" not in interactive_metadata["does_not_support"]
    assert any("blocked reason" in item for item in blocked_boundary["supports"])
    assert any(
        "interactive 3D rendering" in item for item in interactive_boundary["supports"]
    )
    assert any(
        f"Qt {platform_name}" in item for item in interactive_boundary["supports"]
    )


class _Plotter(QWidget):
    """Real widget geometry with a controlled VTK publication boundary."""

    def __init__(self, parent: QWidget, *, rendered: bool):
        super().__init__(parent)
        self.rendered = rendered
        self.host = cast(Any, parent)
        self.frames = []
        self.observed = []

        def size():
            return self.width(), self.height()

        self.render_window = SimpleNamespace(
            GetActualSize=size,
            GetSize=size,
            GetNeverRendered=lambda: int(not self.rendered),
        )
        actors = SimpleNamespace(GetNumberOfItems=lambda: 2 if self.rendered else 0)
        self.renderer = SimpleNamespace(
            GetActors=lambda: actors,
            GetLastRenderTimeInSeconds=lambda: 0.01 if self.rendered else 0.0,
        )

    def render(self, *args: Any, **kwargs: Any) -> None:
        # Qt supplies a paint target. PyVista also provides a no-argument render.
        if args or kwargs:
            super().render(*args, **kwargs)

    def screenshot(self, *, return_img):
        assert return_img
        self.frames.append((self.window().width(), self.host.plotter_widget))
        pixels = np.full((80, 80, 3), (50, 100, 180), dtype=np.uint8)
        pixels[:, :, 0] = np.arange(80)
        return pixels

    def overlay_viewport(self):
        """Follow the live plotter when a delayed resize or replacement arrives."""
        self.observed.append(
            (self.window(), self.window().width(), self.host.plotter_widget)
        )
        return (
            1 - 128 / self.width(),
            1 - 128 / self.height(),
            1 - 16 / self.width(),
            1 - 16 / self.height(),
        )


def test_wait_for_3d_capture_does_not_accept_plotter_creation_before_render(
    qapp,
    qtbot,
) -> None:
    window = QWidget()
    qtbot.addWidget(window)
    window.resize(800, 600)
    window.show()
    plotter = _Plotter(window, rendered=False)
    plotter.setGeometry(20, 20, 640, 480)
    plotter.show()
    widget = cast(Any, QWidget(window))
    widget.setGeometry(0, 0, 800, 600)
    widget.show()
    widget._runtime_probe_worker = None
    widget._engine_worker = None
    widget.plotter_widget = plotter

    incomplete = _wait_for_3d_capture_terminal_state(
        qapp,
        widget,
        window=window,
        timeout_ms=1,
    )
    assert incomplete["settled"] is False

    QTimer.singleShot(10, lambda: setattr(plotter, "rendered", True))
    terminal = _wait_for_3d_capture_terminal_state(
        qapp,
        widget,
        window=window,
        timeout_ms=1000,
    )

    assert terminal["settled"] is True
    assert terminal["outcome"] == "rendered"
    assert terminal["render_evidence"]["actor_count"] == 2
    assert terminal["render_evidence"]["render_window_rendered"] is True


@pytest.fixture(scope="module")
def rendered_report(offscreen_capture):
    output = offscreen_capture(capture_script, training=True)
    report = (output / capture_script.JSON_ARTIFACT).read_bytes()
    assert validate_visualization_render_payload(json.loads(report)) == (True, "")
    return report


@pytest.fixture
def payload(rendered_report):
    # Reparse per test. Only tests editing the file bytes need their own PNG.
    return json.loads(rendered_report)


@pytest.fixture(scope="module")
def interactive_frame(qapp, tmp_path_factory):
    """Keep only the measured frame on disk. No windows or timers survive setup."""
    folder = tmp_path_factory.mktemp("orientation")
    with (
        pytest.MonkeyPatch.context() as patcher,
        _orientation_window(qapp, layout_delay_ms=10) as (window, plotters),
    ):
        patcher.setattr(capture_script, "THREE_D_CAPTURE_TIMEOUT_MS", 2000)
        result = _capture_interactive(qapp, window, plotters, folder)
    return json.dumps(result)


@pytest.fixture
def render_group(payload, interactive_frame):
    def select(group):
        if group == "interactive_renders":
            payload["three_d_runtime"] = _three_d_runtime_contract(
                platform_name="xcb", environment={}
            )
            payload["blocked_renders"] = []
            payload[group] = [json.loads(interactive_frame)]
        return payload[group]

    return select


def test_rendered_tabs_and_commands(payload):
    assert [render["tab"] for render in payload["renders"]] == [
        "Saliency Map",
        "Spectrogram",
        "Topographic Map",
    ]
    (blocked,) = payload["blocked_renders"]
    assert blocked["tab"] == "3D Plot"
    assert Path(blocked["screenshot"]).name.startswith(
        "visualization-render-3d-blocked-"
    )
    assert payload["application_visualize"]["command"] == "visualize"
    assert payload["application_visualize"]["ok"] is True


def test_capture_script_uses_product_qt_runtime_bootstrap() -> None:
    source = Path(capture_script.__file__).read_text(encoding="utf-8")

    configure_index = source.index("configure_qt_platform_for_runtime()")
    qt_import_index = source.index("from PyQt6.QtCore import")

    assert configure_index < qt_import_index


def test_blocked_reason_capture_does_not_concatenate_unrelated_labels(qtbot):
    container = QWidget()
    qtbot.addWidget(container)
    class_label = QLabel("Class: Left hand", container)
    blocked_label = QLabel(
        "3D rendering requires an interactive OpenGL desktop session.",
        container,
    )
    class_label.show()
    blocked_label.show()

    captured = _visible_label_text(container, "interactive OpenGL desktop")

    assert captured == "3D rendering requires an interactive OpenGL desktop session."


def test_artifact_path_prefers_repo_relative_paths():
    path = ROOT / "build" / "dev-artifacts" / "visualization-render" / "plot.png"

    assert _artifact_path(path) == "build/dev-artifacts/visualization-render/plot.png"


def test_stable_artifact_payload_masks_runtime_only_values():
    payload = {
        "elapsed_seconds": 9.2,
        "training": {
            "commands": [
                {
                    "diagnostics": {
                        "resource_preflight": {
                            "available_ram_bytes": 123,
                            "available_vram_bytes": None,
                        }
                    }
                }
            ],
        },
        "final_state": {
            "evaluation": {
                "metrics": {
                    "0": {"precision": 0.0},
                    "macro_avg": {"precision": 0.5},
                }
            }
        },
    }

    stable = stable_artifact_payload(payload)

    assert stable["elapsed_seconds"] == "<runtime-dependent>"
    preflight = stable["training"]["commands"][0]["diagnostics"]["resource_preflight"]
    assert preflight["available_ram_bytes"] == "<runtime-dependent>"
    assert preflight["available_vram_bytes"] == "<runtime-dependent>"
    assert stable["final_state"]["evaluation"]["metrics"] == {"status": "available"}
    assert payload["elapsed_seconds"] == 9.2


def _rejection(payload):
    ok, reason = validate_visualization_render_payload(payload)
    assert ok is False
    return reason


@pytest.mark.parametrize("state_kind", ["missing", "empty", "null"])
def test_validate_visualization_payload_requires_final_state(payload, state_kind):
    if state_kind == "missing":
        payload.pop("final_state")
    else:
        payload["final_state"] = {} if state_kind == "empty" else None

    assert _rejection(payload) == "Final application state is missing or invalid."


@pytest.mark.parametrize(
    ("section", "field", "value", "reason"),
    [
        (
            "dataset",
            "available",
            False,
            "Final state does not have a generated dataset.",
        ),
        (
            "training",
            "is_running",
            True,
            "Training was still running at render capture.",
        ),
        (
            "training",
            "finished_run_count",
            0,
            "Final state does not have a completed training run.",
        ),
        (
            "evaluation",
            "metrics_available",
            False,
            "Final state does not have evaluation metrics.",
        ),
        (
            "visualization",
            "saliency_available",
            False,
            "Final state does not have saliency available.",
        ),
        (
            "visualization",
            "montage_available",
            False,
            "Final state does not have montage for topographic render.",
        ),
    ],
)
def test_validate_visualization_payload_requires_ready_final_state(
    payload, section, field, value, reason
):
    payload["final_state"][section][field] = value

    assert validate_visualization_render_payload(payload) == (False, reason)


@pytest.mark.parametrize(
    "shutdown",
    [
        {},
        {
            "ok": False,
            "timed_out": True,
            "window_visible": True,
            "snapshot": {},
        },
        {
            "ok": True,
            "timed_out": False,
            "window_visible": False,
            "snapshot": {
                "application_closed": True,
                "pre_close_application_idle": True,
                "pre_close_remaining_workers": 1,
                "pre_close_remaining_subprocesses": 0,
                "close_attempt_id": "capture-close-attempt",
            },
        },
    ],
)
def test_validate_visualization_payload_requires_clean_shutdown(payload, shutdown):
    payload["shutdown"] = shutdown

    assert (
        _rejection(payload) == "MainWindow did not publish a clean terminal shutdown."
    )


@pytest.mark.parametrize(
    "change",
    [
        {
            "ok": False,
            "action_status": "accepted",
            "operation_phase": "pending",
            "saliency_available": False,
        },
        {"ok": False},
        {"action_status": "rejected"},
        {"operation_phase": "pending"},
        {"saliency_available": False},
    ],
)
def test_validate_visualization_payload_requires_explicit_compute_terminal(
    payload, change
):
    payload["saliency_compute"].update(change)

    assert (
        _rejection(payload) == "The visible Compute Saliency action did not complete."
    )


def test_validate_visualization_payload_requires_exact_source_identity(payload):
    payload.pop("source_identity", None)

    assert "source identity" in _rejection(payload).lower()


def test_visualization_rejects_forged_summary_with_matching_source_snapshots(payload):
    payload["source_capture"]["commit_sha"] = "0" * 40

    assert "source capture summary is inconsistent" in _rejection(payload)


def test_validate_visualization_payload_rejects_source_change_during_capture(payload):
    changed = dict(payload["source_identity_at_completion"])
    changed["dirty_digest"] = "f" * 64
    changed["source_digest"] = source_identity_digest(changed)
    payload["source_identity_at_completion"] = changed
    payload["source_identity"] = changed

    reason = _rejection(payload)
    assert "source" in reason.lower()
    assert "changed" in reason.lower() or "stale" in reason.lower()


@pytest.mark.parametrize(
    ("tab", "damage", "messages"),
    [
        (1, {"visible": True}, ("Spectrogram", "Absolute")),
        (2, {"visible": False}, ("Topographic Map", "restored")),
        (1, {"grid_position": [0, 7, 1, 1]}, ("empty Absolute control slot",)),
    ],
)
def test_validate_visualization_payload_requires_tab_transform_state(
    payload, tab, damage, messages
):
    payload["renders"][tab]["transform_controls"]["absolute"].update(damage)

    reason = _rejection(payload)
    for message in messages:
        assert message in reason


def test_validate_visualization_payload_requires_normalize_before_absolute(payload):
    for render in (payload["renders"][0], payload["renders"][2]):
        render["transform_controls"]["absolute"]["grid_position"] = [0, 6, 1, 1]
        render["transform_controls"]["normalize"]["grid_position"] = [0, 7, 1, 1]

    assert "Normalize before Absolute" in _rejection(payload)


def test_validate_visualization_payload_rejects_selector_jump(payload):
    payload["renders"][1]["transform_controls"]["selector_geometry"]["method"] = [
        345,
        12,
        170,
        28,
    ]

    assert "selector geometry" in _rejection(payload).lower()


def test_validate_visualization_payload_requires_each_render_tab(payload):
    payload["renders"] = payload["renders"][:2]

    assert "Topographic Map" in _rejection(payload)


@pytest.mark.parametrize(
    ("tab", "field", "invalid_value", "expected_reason"),
    [
        ("Saliency Map", "render_settled", False, "capture timeout"),
        ("Saliency Map", "axes_count", 0, "rendered axes"),
        ("Saliency Map", "image_count", 0, "rendered image"),
        ("Saliency Map", "screenshot_sha256", "0" * 64, "SHA-256"),
        (
            "Spectrogram",
            "screenshot_region",
            {
                "ok": False,
                "reason": "plot region is visually empty",
                "unique_color_count": 1,
                "dominant_color_fraction": 1.0,
            },
            "visually empty",
        ),
        (
            "Spectrogram",
            "explanation_context",
            "Grouped by true class label · Mean across evaluated epochs",
            "scientific context",
        ),
        (
            "Spectrogram",
            "artist_layout",
            {
                "ok": False,
                "reason": "axes 0 extends beyond the canvas",
                "clipped_axes": [0],
            },
            "extends beyond the canvas",
        ),
        (
            "Topographic Map",
            "artist_layout",
            {"ok": True, "right_margin_pixels": 1.0},
            "colorbar",
        ),
    ],
)
def test_validate_visualization_payload_rejects_invalid_tab_evidence(
    payload, tab, field, invalid_value, expected_reason
):
    render = next(item for item in payload["renders"] if item["tab"] == tab)
    render[field] = invalid_value

    reason = _rejection(payload)
    assert tab in reason
    assert expected_reason in reason


@pytest.mark.parametrize("group", ["renders", "interactive_renders", "blocked_renders"])
def test_saved_screenshot_rejects_erased_render_with_valid_digest(
    payload, tmp_path, group, render_group
):
    render = render_group(group)[0]
    path = Path(render["screenshot"])
    rect = render["screenshot_region"]["pixel_rect"]
    box = (rect["x"], rect["y"], rect["x"] + rect["width"], rect["y"] + rect["height"])
    with Image.open(path) as captured:
        damaged = captured.copy()
    damaged.paste((32, 32, 32), box)
    path = tmp_path / "erased.png"
    render["screenshot"] = str(path)
    damaged.save(path)
    render["screenshot_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()

    reason = _rejection(payload)
    assert "visually empty" in reason, reason


@pytest.mark.parametrize(
    ("group", "geometry"),
    [
        ("interactive_renders", "plotter_geometry"),
        ("blocked_renders", "message_geometry"),
    ],
)
def test_saved_3d_rejects_painted_crop_outside_widget(
    payload, render_group, group, geometry
):
    render = render_group(group)[0]
    # Leave the PNG and its correctly measured painted crop intact.
    render[geometry] = {
        "ok": True,
        "x": 1150 if group == "interactive_renders" else 2,
        "y": 100 if group == "interactive_renders" else 20,
        "width": 10,
        "height": 20,
    }

    reason = _rejection(payload)
    assert "visually empty" in reason, reason


@pytest.mark.parametrize("group", ["renders", "interactive_renders", "blocked_renders"])
def test_failed_render_cannot_be_hidden_by_a_later_copy(payload, render_group, group):
    records = render_group(group)
    records.insert(0, {**records[0], "ok": False})
    assert "duplicate" in _rejection(payload).lower()


def test_validate_visualization_payload_rejects_duplicate_tab_capture(payload):
    # Copy the measurements too so this exercises duplicate detection, not geometry drift.
    source, duplicate = payload["renders"][1:]
    for key in ("screenshot", "canvas_geometry", "screenshot_region", "window_size"):
        duplicate[key] = source[key]
    duplicate["screenshot_sha256"] = f" {source['screenshot_sha256'].upper()} "

    assert "identical screenshot" in _rejection(payload)


def test_old_3d_capture_uses_the_preceding_tab_window_size(payload):
    payload["blocked_renders"][0].pop("window_size", None)
    assert validate_visualization_render_payload(payload) == (True, "")


def test_validate_visualization_payload_requires_3d_blocked_reason(payload):
    payload["blocked_renders"] = []

    assert "3D Plot" in _rejection(payload)


def test_interactive_frame_requires_orientation_binding_evidence(payload, render_group):
    (frame,) = render_group("interactive_renders")
    assert validate_visualization_render_payload(payload) == (True, "")
    del frame["orientation_bindings"]
    assert "orientation" in _rejection(payload).lower()


def _orientation_scene(parent, window, viewport):
    overlay = SimpleNamespace(GetViewport=viewport, GetRenderWindow=lambda: window)
    representation = SimpleNamespace(GetRenderer=lambda: overlay)
    return SimpleNamespace(
        _orientation_widget=SimpleNamespace(
            GetRepresentation=lambda: representation,
            GetParentRenderer=lambda: parent,
        )
    )


@pytest.mark.parametrize(
    ("overlay_viewport", "expected_ok"),
    [
        pytest.param((0, 0, 1, 1), False, id="centered-overlay"),
        pytest.param(
            (622 / 750, 622 / 750, 734 / 750, 734 / 750), True, id="top-right-overlay"
        ),
    ],
)
def test_orientation_binding_measures_overlay_in_parent_viewport(
    overlay_viewport, expected_ok
):
    window = SimpleNamespace(GetActualSize=lambda: (750, 750))
    parent = SimpleNamespace(
        GetViewport=lambda: (0, 0, 1, 1), GetRenderWindow=lambda: window
    )
    widget = SimpleNamespace(
        _saliency_scene=_orientation_scene(parent, window, lambda: overlay_viewport),
        plotter_widget=SimpleNamespace(renderer=parent),
    )

    evidence = capture_script._orientation_binding_evidence(widget)
    assert evidence["ok"] is expected_ok
    assert evidence["renderer_viewport"] == list(overlay_viewport)
    if expected_ok:
        assert evidence["overlay_size_pixels"] == [112.0, 112.0]
        assert evidence["right_top_gap_pixels"] == [16.0, 16.0]
    else:
        assert "geometry is invalid" in evidence["reason"]


@contextmanager
def _orientation_window(
    qapp, *, layout_delay_ms, invalid_overlay=False, engine_pending=False
):
    """Use real Qt geometry and timers, controlling only the external VTK observations."""

    class DelayedWindow(QMainWindow):
        def resizeEvent(self, event):
            super().resizeEvent(event)
            if plotters:
                delay_layout(widget.plotter_widget)

    plotters = []
    window = cast(Any, DelayedWindow())
    tabs = QTabWidget(window)
    widget = cast(Any, QWidget())
    widget._engine_worker = object() if engine_pending else None
    tabs.addTab(QWidget(), "Other")
    tabs.addTab(widget, "3D Plot")
    window.setCentralWidget(tabs)
    # Keep shell paint independent of the plot when the test erases it.
    tabs.setStyleSheet("QTabWidget::pane { border: 8px solid #3f7585; }")
    window.resize(1200, 800)
    tabs.setCurrentIndex(1)
    # Restoring the original width schedules one last delayed resize.
    # Its timer can outlive the test until Qt processes deferred deletion.
    timers: list[QTimer] = []

    with capture_widget_scope(qapp, window):
        window.show()
        qapp.processEvents()

        def create_plotter():
            plotter = _Plotter(widget, rendered=True)
            plotter.setGeometry(widget.rect().adjusted(20, 20, -80, -20))

            widget._saliency_scene = _orientation_scene(
                plotter.renderer,
                plotter.render_window,
                (lambda: (0.0, 0.0, 1.0, 1.0))
                if invalid_overlay
                else plotter.overlay_viewport,
            )
            widget.plotter_widget = plotter
            plotter.show()
            plotters.append(plotter)
            return plotter

        def delay_layout(plotter):
            plotter.setGeometry(0, 0, 100, 30)
            if layout_delay_ms is not None:
                timer = QTimer(plotter)
                timers.append(timer)
                timer.setSingleShot(True)
                timer.timeout.connect(lambda: plotter.setGeometry(widget.rect()))
                timer.start(layout_delay_ms)

        create_plotter()

        def switch_tab(index):
            if index == 1:
                widget.plotter_widget.hide()
                delay_layout(create_plotter())

        tabs.currentChanged.connect(switch_tab)
        window.visualization_panel = SimpleNamespace(tabs=tabs)
        try:
            yield window, plotters
        finally:
            for timer in timers:
                timer.stop()


def _capture_interactive(qapp, window, plotters, output):
    evidence = capture_script._capture_3d_tab(qapp, window, output, blocked=False)
    assert evidence["ok"], evidence["failure_reason"]
    assert Path(evidence["screenshot"]).name.startswith(
        "visualization-render-3d-interactive-"
    )
    assert plotters[0].frames == [(1200, plotters[0])]
    return evidence


def test_framebuffer_and_terminal_geometry_follow_the_same_live_plotter(
    qapp, tmp_path, monkeypatch
):
    with _orientation_window(qapp, layout_delay_ms=10) as (window, plotters):
        tabs = window.visualization_panel.tabs

        def replace_during_render():
            tabs.setCurrentIndex(0)
            tabs.setCurrentIndex(1)
            plotters[1].setMaximumWidth(plotters[0].width())

        monkeypatch.setattr(plotters[0], "render", replace_during_render)
        result = capture_script._capture_3d_tab(qapp, window, tmp_path, blocked=False)
        assert not plotters[0].frames
        assert result["ok"], result["failure_reason"]
        assert plotters[1].frames == [(1200, plotters[1])]


def test_orientation_capture_waits_for_delayed_layout_and_replacement_plotter(
    qapp, tmp_path, monkeypatch
):
    monkeypatch.setattr(capture_script, "THREE_D_CAPTURE_TIMEOUT_MS", 2000)
    with _orientation_window(qapp, layout_delay_ms=420) as (window, plotters):
        evidence = _capture_interactive(qapp, window, plotters, tmp_path)[
            "orientation_bindings"
        ]
        assert all(
            evidence[stage]["ok"]
            for stage in capture_script._ORIENTATION_BINDING_STAGES
        )
        assert len(plotters) == 2
        assert plotters[-1].observed[-1] == (window, 1040, plotters[-1])
        assert evidence["after_tab_return"]["renderer_size"][0] > 100
        assert window.width() == 1200


@pytest.mark.parametrize("engine_pending", [False, True])
def test_orientation_capture_never_ready_fails_with_one_shared_deadline(
    qapp, monkeypatch, engine_pending
):
    monkeypatch.setattr(capture_script, "THREE_D_CAPTURE_TIMEOUT_MS", 100)
    with (
        _orientation_window(
            qapp,
            layout_delay_ms=10 if engine_pending else None,
            engine_pending=engine_pending,
        ) as (window, _),
        patch.object(
            capture_script,
            "_wait_for_3d_capture_terminal_state",
            wraps=_wait_for_3d_capture_terminal_state,
        ) as wait,
    ):
        panel = window.visualization_panel
        evidence = capture_script._capture_orientation_bindings(
            qapp, panel, panel.tabs.currentWidget(), window, tab_index=1
        )
        budgets = [call.kwargs["timeout_ms"] for call in wait.call_args_list]
        assert len(budgets) == 2
        assert 0 <= budgets[0] <= 100
        assert budgets[1] == 0
        for stage in ("after_resize", "after_tab_return"):
            assert evidence[stage]["terminal_settled"] is False
            assert evidence[stage]["ok"] is False
        assert window.width() == 1200


def test_orientation_capture_ready_layout_does_not_accept_invalid_overlay(
    qapp, monkeypatch
):
    monkeypatch.setattr(capture_script, "THREE_D_CAPTURE_TIMEOUT_MS", 2000)
    with _orientation_window(qapp, layout_delay_ms=10, invalid_overlay=True) as (
        window,
        _,
    ):
        panel = window.visualization_panel
        evidence = capture_script._capture_orientation_bindings(
            qapp, panel, panel.tabs.currentWidget(), window, tab_index=1
        )
        assert evidence["after_tab_return"]["terminal_settled"] is True
        assert evidence["after_tab_return"]["ok"] is False
        assert "geometry is invalid" in evidence["after_tab_return"]["reason"]


@pytest.mark.parametrize(
    ("field", "damage", "expected"),
    [
        (
            "render_evidence",
            {
                "ok": False,
                "render_window_rendered": False,
                "actor_count": 0,
                "last_render_seconds": 0.0,
            },
            "render",
        ),
        (
            "screenshot_region",
            {
                "ok": False,
                "reason": "3D plot region contains unpainted capture pixels",
                "sentinel_fraction": 0.54,
            },
            "unpainted",
        ),
    ],
)
def test_rejects_incomplete_xcb_frame(payload, render_group, field, damage, expected):
    (frame,) = render_group("interactive_renders")
    frame[field] = damage
    reason = _rejection(payload)
    assert "3D Plot" in reason
    assert expected in reason.lower()


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        ({"overlaps": ["plan/run"]}, "plan/run"),
        (
            {
                "distant_pairs": ["plan"],
                "pair_gaps": {"plan": {"horizontal_gap": 320, "row_delta": 0}},
            },
            "plan",
        ),
    ],
)
def test_rejects_invalid_control_layout(payload, damage, expected):
    payload["ui_state"]["control_layout"].update(ok=False, **damage)
    reason = _rejection(payload)
    assert "Visualization controls" in reason
    assert expected in reason


@pytest.mark.parametrize(
    "fault", ["overlap", "gap", "type", "missing", "boolean_width", "float_position"]
)
def test_control_layout_must_match_observed_rectangles(payload, fault):
    layout = payload["ui_state"]["control_layout"]
    assert layout["ok"] is True
    if fault == "overlap":
        layout["rects"]["run"] = layout["rects"]["plan"]
    elif fault == "gap":
        layout["label_rects"]["Method:"]["x"] -= 400
    elif fault == "type":
        gap = layout["pair_gaps"]["plan"]
        gap["row_delta"] = float(gap["row_delta"])
    elif fault == "boolean_width":
        layout["rects"]["absolute"]["width"] = True
    elif fault == "float_position":
        label = layout["label_rects"]["Fold:"]
        label["x"] = float(label["x"])
    else:
        del layout["rects"]["normalize"]
    assert "Visualization controls" in _rejection(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("render_window_size", {"width": 0, "height": 0}),
        ("plotter_visible", False),
        ("actor_count", True),
        ("last_render_seconds", float("nan")),
    ],
)
def test_interactive_frame_rechecks_recorded_vtk_measurements(
    payload, render_group, field, value
):
    [frame] = render_group("interactive_renders")
    frame["render_evidence"][field] = value
    assert "3D Plot" in _rejection(payload)


def test_control_label_pair_gaps_flags_split_grid_distance():
    rects = {
        "plan": {"x": 720, "y": 110, "width": 220, "height": 28},
        "run": {"x": 720, "y": 150, "width": 180, "height": 28},
    }
    label_rects = {
        "Plan:": {"x": 30, "y": 113, "width": 35, "height": 20},
        "Run:": {"x": 30, "y": 153, "width": 30, "height": 20},
    }

    gaps, distant = _control_label_pair_gaps(
        rects,
        label_rects,
        {"plan": "Plan:", "run": "Run:"},
    )

    assert gaps["plan"]["horizontal_gap"] > 48
    assert distant == ["plan", "run"]


def test_validate_visualization_payload_rejects_uncaught_qt_exception(payload):
    payload["uncaught_exceptions"] = [
        "Traceback (most recent call last):\nTypeError: update_plot() missing token"
    ]

    reason = _rejection(payload)
    assert "Uncaught Qt/runtime exception" in reason
    assert "missing token" in reason


@pytest.mark.parametrize(
    ("field", "damage", "expected"),
    [
        ("terminal_settled", False, "terminal"),
        (
            "message_evidence",
            {"ok": False, "clipped_by_hint": True},
            "3D Plot blocked reason",
        ),
        (
            "screenshot_region",
            {"ok": False, "reason": "message region has no visible foreground"},
            "visible foreground",
        ),
    ],
)
def test_rejects_incomplete_blocked_3d_message(payload, field, damage, expected):
    payload["blocked_renders"][0][field] = damage
    reason = _rejection(payload)
    assert "3D Plot" in reason
    assert expected in reason


def test_validate_visualization_payload_rejects_missing_screenshot_file(
    payload, tmp_path
):
    payload["renders"][0]["screenshot"] = str(tmp_path / "missing.png")

    assert "Saliency Map screenshot file was not found" in _rejection(payload)


def test_saved_render_rejects_corrupt_image_even_when_digest_matches(payload, tmp_path):
    render = payload["renders"][0]
    path = tmp_path / "invalid.png"
    render["screenshot"] = str(path)
    invalid = b"invalid screenshot bytes"
    path.write_bytes(invalid)
    render["screenshot_sha256"] = hashlib.sha256(invalid).hexdigest()

    assert "could not read the PNG" in _rejection(payload)


@pytest.mark.parametrize("shell", ["black", "uniform", "painted"])
def test_screenshot_requires_the_whole_shell_to_repaint(tmp_path, shell):
    path = tmp_path / "shell.png"
    image = Image.new("RGB", (800, 800), (30, 30, 30))
    if shell == "black":
        image.paste("black", (0, 0, 800, 60))
        image.paste("black", (540, 60, 800, 760))
    elif shell == "painted":
        image.paste((15, 116, 176), (0, 18, 800, 20))
        for y in range(80, 760, 20):
            image.paste((184, 191, 199), (570, y, 760, y + 1))
    image.save(path)
    observed, _, reason = _read_screenshot(path, "Visualization screenshot")
    if shell == "painted":
        assert observed is not None and reason == ""
    else:
        assert observed is None and "main window shell" in reason


def test_screenshot_region_fractions_count_pixels_not_distinct_colors():
    image = Image.new("RGB", (10, 10), "white")
    image.paste((0, 0, 0), (0, 0, 2, 10))
    image.paste((255, 0, 255), (2, 0, 5, 10))
    image.paste((15, 45, 92), (5, 0, 9, 10))
    evidence = _screenshot_region_evidence(
        image,
        {"ok": True, "x": 0, "y": 0, "width": 10, "height": 10},
        window_size={"width": 10, "height": 10},
    )
    assert evidence["near_black_fraction"] == 0.2
    assert evidence["sentinel_fraction"] == 0.3
    assert evidence["dominant_color_fraction"] == 0.4
    assert evidence["chromatic_fraction"] == 0.7
    assert evidence["unique_color_count"] == 4


@pytest.mark.parametrize("kind", ["flat", "rendered", "sparse"])
def test_canvas_paint_thresholds(kind):
    image = Image.new("RGB", (400, 300), (45, 45, 45))
    if kind == "rendered":
        for x in range(80, 320):
            color = (40 + (x % 180), 60 + (x % 120), 180 - (x % 100))
            image.paste(color, (x, 70, x + 1, 240))
    elif kind == "sparse":
        image.paste((255, 170, 0), (160, 145, 240, 150))
    evidence = _screenshot_region_evidence(
        image,
        {"x": 40, "y": 30, "width": 300, "height": 220},
        window_size={"width": 400, "height": 300},
        allow_sparse_foreground=kind == "sparse",
    )
    assert evidence["ok"] is (kind != "flat")
    if kind == "flat":
        assert evidence["unique_color_count"] == 1
        assert "visually empty" in evidence["reason"]
    elif kind == "rendered":
        assert evidence["unique_color_count"] > 32
        assert evidence["chromatic_fraction"] > 0.01
    else:
        assert evidence["dominant_color_fraction"] > 0.98


def test_matplotlib_layout_evidence_detects_clipped_axis_label():
    figure = Figure(figsize=(2, 2), dpi=100)
    canvas = FigureCanvasAgg(figure)
    axis = figure.add_subplot(111)
    axis.set_ylabel("frequency")
    figure.subplots_adjust(left=0.01)

    clipped = _matplotlib_layout_evidence(figure, canvas)

    figure.subplots_adjust(left=0.32)
    fitted = _matplotlib_layout_evidence(figure, canvas)

    assert clipped["ok"] is False
    assert clipped["clipped_axes"] == [0]
    assert fitted["ok"] is True
    assert fitted["clipped_axes"] == []


def test_qt_window_capture_writes_opaque_rgb(qapp, tmp_path):
    path = tmp_path / "qt-capture.png"

    class TranslucentWindow(QWidget):
        def paintEvent(self, event):
            with QPainter(self) as painter:
                painter.fillRect(self.rect(), QColor(45, 45, 45, 127))

    window = TranslucentWindow()
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    window.resize(24, 16)
    source = window.grab().toImage()
    pixel = source.pixelColor(0, 0)
    assert pixel.alpha() == 127
    assert not capture_script._capture_qt_window(window, path)
    with Image.open(path) as normalized:
        assert normalized.mode == "RGB"
        assert normalized.size == (source.width(), source.height())
        assert normalized.getpixel((0, 0)) == pixel.getRgb()[:3]


def test_failed_capture_does_not_publish_an_older_screenshot(tmp_path):
    path = tmp_path / "earlier.png"
    path.write_bytes(b"previous frame")
    record = _screenshot_record(
        path,
        lambda _frame: 3,
        {"ok": True, "x": 0, "y": 0, "width": 64, "height": 64},
        {"width": 64, "height": 64},
    )
    assert record["screenshot_region"]["ok"] is False
    assert record["screenshot_sha256"] == ""
    assert record["screenshot"] == _artifact_path(path)
    assert path.read_bytes() == b"previous frame"


def test_content_addressed_screenshot_path_changes_when_pixels_change(
    payload, tmp_path
):
    sample = payload["renders"][0]
    path = tmp_path / "capture.png"
    path.write_bytes(Path(sample["screenshot"]).read_bytes())

    def capture():
        def write(frame):
            frame.write_bytes(path.read_bytes())
            return 0

        record = _screenshot_record(
            path, write, sample["canvas_geometry"], sample["window_size"]
        )
        assert record["screenshot_region"] == sample["screenshot_region"]
        return ROOT / record["screenshot"], record["screenshot_sha256"]

    with Image.open(path) as original:
        changed = original.copy()
    first_path, first_digest = capture()
    assert capture() == (first_path, first_digest)
    changed.putpixel((0, 0), (20, 80, 160))
    changed.save(path)
    second_path, second_digest = capture()
    assert first_path.is_file()
    assert second_path.is_file()
    assert first_path != second_path
    assert first_digest != second_digest
    assert first_digest[:12] in first_path.name
    assert second_digest[:12] in second_path.name
    second_path.write_bytes(b"unrelated")
    with pytest.raises(FileExistsError):
        capture()
    assert second_path.read_bytes() == b"unrelated"
