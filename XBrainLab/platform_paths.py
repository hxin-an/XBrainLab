"""Cross-platform writable paths for installed XBrainLab applications."""

from __future__ import annotations

import os
import platform
from collections.abc import Mapping
from pathlib import Path

CONFIG_DIR_ENV = "XBRAINLAB_CONFIG_DIR"
DATA_DIR_ENV = "XBRAINLAB_DATA_DIR"
CACHE_DIR_ENV = "XBRAINLAB_CACHE_DIR"
LOG_DIR_ENV = "XBRAINLAB_LOG_DIR"
MODEL_CACHE_DIR_ENV = "XBRAINLAB_MODEL_CACHE_DIR"
RAG_CACHE_DIR_ENV = "XBRAINLAB_RAG_CACHE_DIR"
SETTINGS_FILENAME = "settings.json"


class UserPaths:
    """Resolve only the paths a caller needs, without creating files or loading Qt."""

    def __init__(
        self,
        *,
        environ: Mapping[str, str] | None = None,
        system_name: str | None = None,
        home: str | Path | None = None,
    ) -> None:
        self._env = os.environ if environ is None else environ
        self._system = system_name or platform.system()
        self._home = Path.home() if home is None else Path(home).expanduser()

    def _override(self, name: str) -> Path | None:
        # Relative XBrainLab overrides are home-relative even in a source checkout.
        value = str(self._env.get(name, "")).strip()
        return self._home / Path(value).expanduser() if value else None

    def _base(self, name: str, default: str) -> Path:
        # In contrast, OS location variables must be absolute.
        value = Path(str(self._env.get(name, "")).strip()).expanduser()
        return value if value.is_absolute() else self._home / default

    @property
    def config(self) -> Path:
        if override := self._override(CONFIG_DIR_ENV):
            return override
        if self._system == "Windows":
            return self._base("APPDATA", "AppData/Roaming") / "XBrainLab"
        if self._system == "Darwin":
            return self._home / "Library/Application Support/XBrainLab"
        return self._base("XDG_CONFIG_HOME", ".config") / "xbrainlab"

    @property
    def settings(self) -> Path:
        return self.config / SETTINGS_FILENAME

    @property
    def data(self) -> Path:
        if override := self._override(DATA_DIR_ENV):
            return override
        if self._system == "Windows":
            return self._base("LOCALAPPDATA", "AppData/Local") / "XBrainLab"
        if self._system == "Darwin":
            return self._home / "Library/Application Support/XBrainLab"
        return self._base("XDG_DATA_HOME", ".local/share") / "xbrainlab"

    @property
    def datasets(self) -> Path:
        return self.data / "datasets"

    @property
    def public_fixtures(self) -> Path:
        return self.datasets / "public-fixtures"

    @property
    def logs(self) -> Path:
        if override := self._override(LOG_DIR_ENV):
            return override
        if self._system == "Windows":
            return self.data / "logs"
        if self._system == "Darwin":
            return self._home / "Library/Logs/XBrainLab"
        return self._base("XDG_STATE_HOME", ".local/state") / "xbrainlab/logs"

    @property
    def models(self) -> Path:
        return self._override(MODEL_CACHE_DIR_ENV) or self.data / "models"

    def _os_cache(self) -> Path:
        if self._system == "Windows":
            return self._base("LOCALAPPDATA", "AppData/Local") / "XBrainLab/cache"
        if self._system == "Darwin":
            return self._home / "Library/Caches/XBrainLab"
        return self._base("XDG_CACHE_HOME", ".cache") / "xbrainlab"

    @property
    def cache(self) -> Path:
        if override := self._override(CACHE_DIR_ENV):
            return override
        return self.data / "cache" if self._system == "Windows" else self._os_cache()

    @property
    def rag(self) -> Path:
        """RAG is independent of general data and cache overrides on all platforms."""
        path = self._override(RAG_CACHE_DIR_ENV) or self._os_cache() / "rag"
        return path.resolve(strict=False)
