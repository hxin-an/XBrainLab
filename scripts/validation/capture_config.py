"""Own temporary preferences for one standalone desktop capture."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from XBrainLab.platform_paths import CONFIG_DIR_ENV


@contextmanager
def isolated_capture_config() -> Iterator[Path]:
    """Isolate preferences until the capture and its shutdown complete."""
    previous = os.environ.get(CONFIG_DIR_ENV)
    with TemporaryDirectory(prefix="xbrainlab-capture-config-") as directory:
        root = Path(directory)
        os.environ[CONFIG_DIR_ENV] = str(root)
        try:
            yield root
        finally:
            if previous is None:
                os.environ.pop(CONFIG_DIR_ENV, None)
            else:
                os.environ[CONFIG_DIR_ENV] = previous
