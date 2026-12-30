"""Own temporary preferences for one standalone desktop capture."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from XBrainLab.platform_paths import CONFIG_DIR_ENV, MODEL_CACHE_DIR_ENV

if TYPE_CHECKING:
    from PyQt6.QtWidgets import QApplication


def capture_application(argv: list[str] | None = None) -> QApplication:
    """Create Qt after preference isolation, or reuse the caller's event loop."""
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return QApplication(sys.argv if argv is None else [sys.argv[0], *argv])
    if not isinstance(app, QApplication):
        raise RuntimeError("Desktop capture requires a QApplication.")
    return app


def configure_offscreen_fonts() -> None:
    """Qt's Windows offscreen plugin needs a font directory before QApplication."""
    if (
        sys.platform == "win32"
        and os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
    ):
        fonts = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "Fonts"
        if fonts.is_dir():
            os.environ.setdefault("QT_QPA_FONTDIR", str(fonts))


@contextmanager
def isolated_capture_config(*, isolate_models: bool = False) -> Iterator[Path]:
    """Isolate preferences until the capture and its shutdown complete."""
    with TemporaryDirectory(prefix="xbrainlab-capture-config-") as directory:
        root = Path(directory)
        overrides = {CONFIG_DIR_ENV: str(root)}
        if isolate_models:
            overrides[MODEL_CACHE_DIR_ENV] = str(root / "model-cache")
        previous = {key: os.environ.get(key) for key in (*overrides, "QT_QPA_FONTDIR")}
        try:
            os.environ.update(overrides)
            configure_offscreen_fonts()
            yield root
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
