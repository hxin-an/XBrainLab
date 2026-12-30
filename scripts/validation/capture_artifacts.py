"""Content-addressed screenshot and dirty-source evidence helpers."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from PIL import Image

from scripts.dev.evidence_io import write_json_atomic
from XBrainLab.backend.utils.filesystem_identity import _windows_extended_path

if TYPE_CHECKING:
    from PyQt6.QtCore import QPoint, QRect
    from PyQt6.QtGui import QImage, QPixmap
    from PyQt6.QtWidgets import QAbstractButton, QApplication, QWidget

ROOT = Path(__file__).resolve().parents[2]
SOURCE_IDENTITY_VERSION = 3
_GENERATED_PREFIXES = (
    "artifacts/",
    "build/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    "XBrainLab/llm/core/models/",
)
_LOCAL_STATE_PATHS = ("settings.json",)
_INCLUDED_FILE_POLICY = "all-non-generated-tracked-and-untracked-files"
_SOURCE_PATHSPECS = (":(glob)**",)
_SOURCE_EXCLUDE_PATHSPECS = (
    *(f":(exclude,glob){prefix}**" for prefix in _GENERATED_PREFIXES),
    *(f":(exclude,literal){path}" for path in _LOCAL_STATE_PATHS),
)
_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_HEX_GIT_OBJECT = re.compile(r"^[0-9a-f]{40,64}$")
SOURCE_IDENTITY_REQUIRED_FIELDS = (
    "version",
    "repo_root",
    "branch",
    "commit_sha",
    "head_tree_sha",
    "dirty",
    "dirty_digest",
    "source_content_digest",
    "source_digest",
    "untracked_source_count",
)
SOURCE_IDENTITY_FRESHNESS_POLICY_FIELDS = (
    "version",
    "repo_root",
    "excluded_generated_prefixes",
    "excluded_local_paths",
    "included_file_policy",
)
# Bind all required and freshness fields except the digest itself.
_SOURCE_DIGEST_FIELDS = (
    frozenset(SOURCE_IDENTITY_REQUIRED_FIELDS)
    | frozenset(SOURCE_IDENTITY_FRESHNESS_POLICY_FIELDS)
) - {"source_digest"}


def capture_parser(
    description: str | None,
    default_dir: Path,
    *,
    output_help: str = "Directory for screenshots and capture evidence.",
) -> argparse.ArgumentParser:
    """Keep the output path unmodified until the generator applies its path policy."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--output-dir", type=Path, default=default_dir, help=output_help
    )
    return parser


def dispose_capture_widget(app: QApplication, widget: QWidget) -> None:
    """Close a transient capture and let Qt destroy its children before the next frame."""
    from PyQt6 import sip
    from PyQt6.QtCore import QCoreApplication, QEvent

    if sip.isdeleted(widget):
        return
    widget.close()
    if not sip.isdeleted(widget):
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


_Widget = TypeVar("_Widget", bound="QWidget")


@contextmanager
def capture_widget_scope(app: QApplication, widget: _Widget) -> Iterator[_Widget]:
    """Keep one isolated widget alive across all its frames, including retries."""
    try:
        yield widget
    finally:
        dispose_capture_widget(app, widget)


def artist_bounds(
    bounds: Any, width: float, height: float, *, tolerance: float, precision: int
) -> dict[str, float | bool]:
    """Decide clipping on original Matplotlib pixels before rounding the evidence."""
    x0, y0, x1, y1 = bounds.x0, bounds.y0, bounds.x1, bounds.y1
    return {
        "x0": round(float(x0), precision),
        "y0": round(float(y0), precision),
        "x1": round(float(x1), precision),
        "y1": round(float(y1), precision),
        "clipped": not (
            -tolerance <= x0 <= x1 <= width + tolerance
            and -tolerance <= y0 <= y1 <= height + tolerance
        ),
    }


def qt_physical_dimension(logical_size: int, device_pixel_ratio: float) -> int:
    """Match Qt's positive rounding for backing-store dimensions."""
    return max(int(logical_size * device_pixel_ratio + 0.5), 1)


def dpi_scale(value: Any) -> float:
    """Read a Qt scale from an environment string or JSON number."""
    if isinstance(value, bool):
        raise ValueError("Boolean is not a scale.")
    try:
        scale = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid Qt scale.") from exc
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("Expected a finite, positive Qt scale.")
    return scale


def matches_dpi_scales(values: object, expected: Sequence[float]) -> bool:
    if not isinstance(values, list) or len(values) != len(expected):
        return False
    return all(
        type(value) in (int, float) and value == scale
        for value, scale in zip(values, expected, strict=True)
    )


def dpi_scale_label(scale: float) -> str:
    """Return the percentage used in retained DPI artifact names."""
    return f"{round(scale * 100):03d}"


def qt_control_text(control: QWidget) -> str:
    """Normalize a rendered label or selected dropdown value for capture."""
    from PyQt6.QtWidgets import QComboBox

    text_getter = getattr(control, "text", None)
    if callable(text_getter):
        return " ".join(str(text_getter()).split())
    if isinstance(control, QComboBox):
        return " ".join(control.currentText().split())
    return ""


def qt_action_text(button: QAbstractButton) -> str:
    """Read the accessible action name before falling back to elided button text."""
    accessible = " ".join(button.accessibleName().split())
    if accessible:
        return accessible
    label = button.property("assistantFullLabel")
    if isinstance(label, str) and label.strip():
        return " ".join(label.split())
    return qt_control_text(button)


def qt_widget_rect(ancestor: QWidget, widget: QWidget) -> QRect:
    """Map a widget's logical rectangle into one ancestor's coordinate space."""
    from PyQt6.QtCore import QPoint, QRect

    return QRect(widget.mapTo(ancestor, QPoint()), widget.size())


def qt_widget_bounds(widget: QWidget, ancestor: QWidget) -> list[int]:
    """Return logical x, y, width and height in ancestor coordinates."""
    bounds = qt_widget_rect(ancestor, widget)
    return [bounds.x(), bounds.y(), bounds.width(), bounds.height()]


def qt_control_bounds(
    top_left: QPoint, control: QWidget | QRect, scale_x: float, scale_y: float
) -> tuple[int, int, int, int]:
    """Round both edges in screenshot space to preserve fractional DPI placement."""
    return (
        round(top_left.x() * scale_x),
        round(top_left.y() * scale_y),
        round((top_left.x() + control.width()) * scale_x),
        round((top_left.y() + control.height()) * scale_y),
    )


def qt_pixel_bounds(
    image: Image.Image, owner: QWidget, rect: QRect
) -> tuple[int, int, int, int]:
    """Map a logical rectangle into a screenshot, including fractional DPI."""
    return qt_control_bounds(
        rect.topLeft(),
        rect,
        image.width / max(owner.width(), 1),
        image.height / max(owner.height(), 1),
    )


def qt_reference_image(image: QImage | QPixmap, *, mode: str = "RGB") -> Image.Image:
    """Detach Qt's rendered pixels before the widget or paint buffer is released."""
    from PIL.ImageQt import fromqimage

    if image.isNull():
        raise RuntimeError("Could not create a live Qt capture reference.")
    with fromqimage(image) as reference:
        return reference.convert(mode)


def save_capture_png(pixmap: QPixmap, destination: Path, *, optimize: bool) -> None:
    """Normalize a native or widget Qt grab to plain RGB before pixel checks."""
    if pixmap.isNull():
        raise RuntimeError(f"Could not grab {destination}.")
    with qt_reference_image(pixmap) as normalized:
        normalized.save(destination, format="PNG", optimize=optimize)
    if is_nearly_black(destination):
        raise RuntimeError(f"Screenshot is nearly black: {destination}.")


@contextmanager
def capture_staging_directory(output_dir: Path) -> Iterator[Path]:
    """Stage beside the destination so publication stays on one filesystem."""
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f".{output_dir.name}-capture-", dir=output_dir.parent
    ) as directory:
        yield Path(directory)


def publish_capture_files(
    staged: Path,
    destination: Path,
    filenames: Sequence[str],
    *,
    manifest: str,
) -> None:
    """Overlay selected files without removing other batches, manifest last."""
    for filename in (*filenames, manifest):
        target = destination / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        (staged / filename).replace(target)


def write_capture_manifest(destination: Path, payload: Mapping[str, Any]) -> None:
    """Publish complete capture metadata without exposing partial writes."""
    write_json_atomic(destination, payload, ensure_ascii=False, sort_keys=False)


def publication_io_path(path: Path) -> Path:
    """Use the native Windows namespace for nested artifact trees."""
    return Path(_windows_extended_path(path)) if os.name == "nt" else path


def _capture_inventory(root: Path) -> set[Path]:
    """Walk real directories only, including the root. Never follow junctions."""
    paths: set[Path] = set()
    pending = [root]
    while pending:
        entry = pending.pop()
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(
                f"Refusing to replace a linked capture entry: {entry.name}"
            )
        if stat.S_ISDIR(info.st_mode):
            pending.extend(entry.iterdir())
        elif stat.S_ISREG(info.st_mode):
            paths.add(entry.relative_to(root))
        else:
            raise ValueError(f"Unexpected capture entry: {entry.name}")
    return paths


def _capture_generator(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    run = data.get("artifact_run", data) if isinstance(data, dict) else None
    generator = run.get("generator") if isinstance(run, dict) else None
    if not isinstance(generator, str) or not generator:
        raise ValueError(f"Unrecognized capture manifest {path.name}.")
    return generator


def replace_capture_directory(
    staged: Path, destination: Path, *, manifest: str, variable_files: bool = False
) -> None:
    """Only replace an empty directory or a previous run of this generator."""
    if not destination.exists() and not destination.is_symlink():
        staged.replace(destination)
        return
    expected = _capture_inventory(staged)
    original = _capture_inventory(destination)
    if original and Path(manifest) not in original:
        raise ValueError(f"Missing previous capture manifest {manifest}.")
    extras = original - expected
    if extras and not variable_files:
        raise ValueError("Capture directory contains unrelated data.")
    backup_root = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}-backup-", dir=destination.parent)
    )
    previous = backup_root / "previous"

    def install() -> None:
        # Recheck the actual tree we moved before it becomes disposable.
        if _capture_inventory(previous) != original:
            raise ValueError("Capture inventory changed during publication.")
        if original and _capture_generator(previous / manifest) != _capture_generator(
            staged / manifest
        ):
            raise ValueError("Previous capture belongs to a different generator.")
        staged.replace(destination)

    try:
        destination.replace(previous)
        try:
            install()
        except BaseException:
            if not destination.exists():
                previous.replace(destination)
            raise
        if extras:
            # A new training run has unique weights. A failed DPI run can have fewer images.
            print(f"Previous capture retained at {previous}", file=sys.stderr)
        else:
            shutil.rmtree(previous)
    finally:
        # A failed restore leaves the previous capture intact for recovery.
        if not previous.exists():
            backup_root.rmdir()


def screenshot_manifest(
    root: Path, filenames: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Bind relative filenames to inspected bytes for portable evidence."""
    return {
        name: {**inspect_screenshot_artifact(root / name), "path": name}
        for name in filenames
    }


def is_nearly_black(path: Path) -> bool:
    """Check for visible RGB channel values in captured screenshots."""
    with Image.open(path) as image:
        return image_is_nearly_black(image)


def image_is_nearly_black(image: Image.Image) -> bool:
    histogram = image.convert("RGB").histogram()
    pixel_count = sum(histogram[:256])
    bright_channels = sum(
        sum(histogram[offset + 16 : offset + 256]) for offset in (0, 256, 512)
    )
    return pixel_count == 0 or bright_channels < pixel_count * 0.01


def inspect_screenshot_artifact(
    value: object, *, measure_nonblank: Callable[[Image.Image], bool] | None = None
) -> dict[str, Any]:
    """Hash and verify one byte snapshot, optionally measuring its decoded pixels."""
    path_text = str(value or "")
    artifact: dict[str, Any] = {
        "path": path_text,
        "exists": False,
        "readable": False,
        "byte_size": 0,
        "sha256": "",
        "dimensions": [],
        "format": "",
        "error": "",
    }
    if not path_text:
        return artifact
    path = Path(path_text).expanduser()
    if not path.is_file():
        artifact["error"] = "Screenshot path is not a regular file."
        return artifact
    artifact["exists"] = True
    try:
        content = path.read_bytes()
        artifact["byte_size"] = len(content)
        artifact["sha256"] = hashlib.sha256(content).hexdigest()
        with Image.open(BytesIO(content)) as image:
            width, height = image.size
            image_format = str(image.format or "")
            image.verify()
        if measure_nonblank is not None:
            # Pillow's verify() consumes the decoder. Reopen the same bytes for load().
            with Image.open(BytesIO(content)) as image:
                image.load()
                artifact["nonblank"] = measure_nonblank(image)
        artifact["dimensions"] = [int(width), int(height)]
        artifact["format"] = image_format
        artifact["readable"] = bool(content and width > 0 and height > 0)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        artifact["error"] = f"{type(exc).__name__}: {exc}"
    return artifact


def collect_source_identity(
    repo_root: Path = ROOT,
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    """Fingerprint HEAD plus every non-generated dirty source byte."""
    root = Path(repo_root).expanduser().resolve()
    if refresh:
        _collect_source_identity_cached.cache_clear()
    return dict(_collect_source_identity_cached(str(root)))


@lru_cache(maxsize=8)
def _collect_source_identity_cached(repo_root: str) -> dict[str, Any]:
    root = Path(repo_root)
    git = shutil.which("git")
    if git is None:
        return _unavailable_source_identity(root, "git executable is unavailable")

    commit = _git_text(git, root, "rev-parse", "HEAD")
    tree = _git_text(git, root, "rev-parse", "HEAD^{tree}")
    branch = _git_text(git, root, "branch", "--show-current")
    tracked_diff = _git_bytes(
        git,
        root,
        "diff",
        "--binary",
        "--no-ext-diff",
        "HEAD",
        "--",
        *_SOURCE_PATHSPECS,
        *_SOURCE_EXCLUDE_PATHSPECS,
    )
    tracked_raw = _git_bytes(git, root, "ls-files", "-z")
    untracked_raw = _git_bytes(
        git,
        root,
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
    )
    if (
        not commit
        or not tree
        or tracked_diff is None
        or tracked_raw is None
        or untracked_raw is None
    ):
        return _unavailable_source_identity(root, "git source identity query failed")

    untracked = sorted(
        path
        for path in untracked_raw.split(b"\0")
        if path and _is_included_source_path(path)
    )
    source_paths = sorted(
        {
            path
            for path in (*tracked_raw.split(b"\0"), *untracked)
            if path
            and _is_included_source_path(path)
            and _working_source_path_exists(root, path)
        }
    )
    dirty_digest = _digest_source_paths(
        root,
        untracked,
        b"xbrainlab-dirty-source-v2\0tracked-diff\0",
        tracked_diff,
        b"\0untracked-files\0",
    )
    source_content_digest = _digest_source_paths(
        root,
        source_paths,
        b"xbrainlab-source-content-v2\0",
    )
    if not dirty_digest or not source_content_digest:
        return _unavailable_source_identity(root, "dirty source hashing failed")
    identity: dict[str, Any] = {
        "version": SOURCE_IDENTITY_VERSION,
        "repo_root": str(root),
        "branch": branch,
        "commit_sha": commit,
        "head_tree_sha": tree,
        "dirty": bool(tracked_diff or untracked),
        "dirty_digest": dirty_digest,
        "source_content_digest": source_content_digest,
        "untracked_source_count": len(untracked),
        "excluded_generated_prefixes": list(_GENERATED_PREFIXES),
        "excluded_local_paths": list(_LOCAL_STATE_PATHS),
        "included_file_policy": _INCLUDED_FILE_POLICY,
        "error": "",
    }
    identity["source_digest"] = source_identity_digest(identity)
    return identity


def source_identity_digest(identity: Mapping[str, Any]) -> str:
    """Bind commit/tree and dirty bytes into one stable evidence identifier."""
    fields = {key: identity.get(key) for key in _SOURCE_DIGEST_FIELDS}
    encoded = json.dumps(
        fields,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_source_identity(
    value: object,
    *,
    expected_repo_root: Path,
    refresh: bool,
    current_identity: Mapping[str, Any] | None,
    artifact_name: str,
) -> tuple[bool, str]:
    """Validate provenance, then compare commit-independent source content."""
    identity = value if isinstance(value, Mapping) else {}
    missing = [
        field for field in SOURCE_IDENTITY_REQUIRED_FIELDS if field not in identity
    ]
    if missing:
        return False, f"{artifact_name} source identity is missing fields: {missing}."
    if identity.get("error"):
        return False, f"{artifact_name} source identity failed: {identity['error']}"
    commit = str(identity.get("commit_sha") or "")
    tree = str(identity.get("head_tree_sha") or "")
    dirty_digest = str(identity.get("dirty_digest") or "")
    content_digest = str(identity.get("source_content_digest") or "")
    source_digest = str(identity.get("source_digest") or "")
    if not _HEX_GIT_OBJECT.fullmatch(commit) or not _HEX_GIT_OBJECT.fullmatch(tree):
        return False, f"{artifact_name} source identity has invalid Git objects."
    if not _HEX_SHA256.fullmatch(dirty_digest):
        return False, f"{artifact_name} dirty source digest is invalid."
    if not _HEX_SHA256.fullmatch(content_digest):
        return False, f"{artifact_name} source content digest is invalid."
    if source_identity_digest(identity) != source_digest:
        return False, f"{artifact_name} source identity digest is inconsistent."

    expected_root = expected_repo_root.expanduser().resolve()
    recorded_root = Path(str(identity.get("repo_root") or "")).expanduser().resolve()
    if recorded_root != expected_root:
        return (
            False,
            f"{artifact_name} source identity references the wrong repository.",
        )
    current = (
        dict(current_identity)
        if current_identity is not None
        else collect_source_identity(expected_root, refresh=refresh)
    )
    if current.get("error"):
        return False, f"Current source identity failed: {current['error']}"
    for field in SOURCE_IDENTITY_FRESHNESS_POLICY_FIELDS:
        if identity.get(field) != current.get(field):
            return False, f"{artifact_name} source identity is stale ({field})."
    current_content_digest = str(current.get("source_content_digest") or "")
    if not _HEX_SHA256.fullmatch(current_content_digest):
        return False, "Current source content digest is invalid."
    if content_digest != current_content_digest:
        return (
            False,
            f"{artifact_name} source identity is stale (source_content_digest).",
        )
    return True, ""


def _digest_source_paths(root: Path, paths: list[bytes], *prefix: bytes) -> str:
    """Hash an ordered path list with the prefix of its source identity protocol."""
    digest = hashlib.sha256()
    for part in prefix:
        digest.update(part)
    try:
        for raw_path in paths:
            relative = raw_path.decode("utf-8", errors="surrogateescape")
            path = root / relative
            digest.update(len(raw_path).to_bytes(8, "big"))
            digest.update(raw_path)
            if path.is_symlink():
                digest.update(b"symlink\0")
                digest.update(
                    os.readlink(path).encode("utf-8", errors="surrogateescape")
                )
            elif path.is_file():
                digest.update(b"file\0")
                with path.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
            else:
                return ""
    except OSError:
        return ""
    return digest.hexdigest()


def _is_excluded_source_path(raw_path: bytes) -> bool:
    relative = raw_path.decode("utf-8", errors="surrogateescape").replace("\\", "/")
    return (
        relative.startswith(_GENERATED_PREFIXES)
        or relative in _LOCAL_STATE_PATHS
        or "/__pycache__/" in relative
    )


def _is_included_source_path(raw_path: bytes) -> bool:
    return bool(raw_path) and not _is_excluded_source_path(raw_path)


def _working_source_path_exists(root: Path, raw_path: bytes) -> bool:
    relative = raw_path.decode("utf-8", errors="surrogateescape")
    path = root / relative
    return path.is_file() or path.is_symlink()


def _git_text(git: str, root: Path, *args: str) -> str:
    value = _git_bytes(git, root, *args)
    return value.decode("utf-8", errors="replace").strip() if value is not None else ""


def _git_bytes(git: str, root: Path, *args: str) -> bytes | None:
    try:
        completed = subprocess.run(  # noqa: S603 - resolved executable, no shell.
            [git, *args],
            cwd=root,
            check=False,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.stdout if completed.returncode == 0 else None


def _unavailable_source_identity(root: Path, error: str) -> dict[str, Any]:
    return {
        "version": SOURCE_IDENTITY_VERSION,
        "repo_root": str(root),
        "branch": "",
        "commit_sha": "",
        "head_tree_sha": "",
        "dirty": None,
        "dirty_digest": "",
        "source_content_digest": "",
        "source_digest": "",
        "untracked_source_count": 0,
        "excluded_generated_prefixes": list(_GENERATED_PREFIXES),
        "excluded_local_paths": list(_LOCAL_STATE_PATHS),
        "included_file_policy": _INCLUDED_FILE_POLICY,
        "error": error,
    }
