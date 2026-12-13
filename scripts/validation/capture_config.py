"""Own temporary preferences for one standalone desktop capture."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from XBrainLab.platform_paths import CONFIG_DIR_ENV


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
def isolated_capture_config() -> Iterator[Path]:
    """Isolate preferences until the capture and its shutdown complete."""
    previous = {key: os.environ.get(key) for key in (CONFIG_DIR_ENV, "QT_QPA_FONTDIR")}
    with TemporaryDirectory(prefix="xbrainlab-capture-config-") as directory:
        root = Path(directory)
        os.environ[CONFIG_DIR_ENV] = str(root)
        try:
            configure_offscreen_fonts()
            yield root
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
