"""UI styles module providing themes and stylesheet constants."""

from pathlib import Path


def icon_path(name: str) -> str:
    """Return an absolute resource icon path usable from Qt stylesheets."""
    return (
        Path(__file__).resolve().parents[2] / "resources" / "icons" / name
    ).as_posix()
