"""Bounded BrainVision dependency parsing shared by admission and RAM estimation."""

from collections import deque
from pathlib import Path, PureWindowsPath

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.utils.filesystem_identity import entry_version

from .bids_dataset_index import current_bids_dataset_index_for_path

BRAINVISION_HEADER_MAX_BYTES = 1_048_576


def _header_references(path: Path) -> dict[str, str]:
    """Read only the bounded text header, never the signal or marker payload."""
    try:
        with path.open("rb") as handle:
            payload = handle.read(BRAINVISION_HEADER_MAX_BYTES + 1)
    except OSError as exc:
        raise PreconditionError(
            f"BrainVision header dependencies could not be inspected: {path}.",
            diagnostics={
                "code": "brainvision_dependency_header_unavailable",
                "path": str(path.resolve(strict=False)),
                "os_error": str(exc),
            },
        ) from exc
    if len(payload) > BRAINVISION_HEADER_MAX_BYTES:
        raise PreconditionError(
            f"BrainVision header exceeds the bounded dependency read limit: {path}.",
            diagnostics={
                "code": "brainvision_dependency_header_too_large",
                "path": str(path.resolve(strict=False)),
                "max_bytes": BRAINVISION_HEADER_MAX_BYTES,
            },
        )
    return _brainvision_common_info_references(_decode_brainvision_header(payload))


def brainvision_parser_dependencies(vhdr_file: str) -> list[str]:
    """Resolve BrainVision data/marker references from one bounded text header."""
    path = Path(vhdr_file).expanduser()
    references = _header_references(path)
    dependencies: list[str] = []
    for key, expected_suffix in (("datafile", ".eeg"), ("markerfile", ".vmrk")):
        reference = references.get(key)
        if not reference:
            continue
        dependency = _resolve_brainvision_reference(
            header_path=path,
            reference=reference,
            expected_suffix=expected_suffix,
        )
        dependencies.append(str(dependency))
    return dependencies


def brainvision_dependency_links(
    header: Path, reviewed: list[str]
) -> dict[Path, tuple[int, int, int]]:
    """Bind MNE's literal header paths to the reviewed files, including aliases."""
    root = header.parent
    links: dict[Path, tuple[int, int, int]] = {}
    targets = set()
    for reference in _header_references(header).values():
        # MNE joins the literal DataFile and MarkerFile values to the header folder.
        relative = Path(reference)
        if relative.anchor or ".." in relative.parts:
            raise _brainvision_dependency_error(header, reference, "Unsafe path.")
        # Stamp links before resolving their targets. A later alias change must
        # invalidate the load even if the original reviewed file is unchanged.
        for link, version in _dependency_links(root, relative).items():
            links.setdefault(link, version)
        targets.add(str((root / relative).resolve(strict=True)))
    if targets != set(reviewed):
        raise _brainvision_dependency_error(
            header, header.name, "Parser dependencies changed after review."
        )
    return links


def _dependency_links(root: Path, relative: Path) -> dict[Path, tuple[int, int, int]]:
    """Follow each hop, since resolve() returns only the final file."""
    pending = deque(relative.parts)
    hops = 0
    current = root
    links: dict[Path, tuple[int, int, int]] = {}
    while pending:
        part = pending.popleft()
        if part == "..":
            current = current.parent
            continue
        current /= part
        if current.is_symlink():
            # The same link can occur twice with different remaining filenames.
            # Bound traversal even if a link changes while we follow it.
            hops += 1
            if hops > 64:
                raise ValueError("Too many BrainVision dependency links.")
            links.setdefault(current, entry_version(current))
            target = current.readlink()
            current = current.parent
            pending.extendleft(reversed(target.parts))
    return links


def _decode_brainvision_header(payload: bytes) -> str:
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        return payload.decode("cp1252", errors="replace")


def _brainvision_common_info_references(text: str) -> dict[str, str]:
    section = ""
    references: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().casefold()
            continue
        if section != "common infos" or "=" not in line:
            continue
        key, value = line.split("=", 1)
        normalized_key = key.strip().casefold()
        if normalized_key in {"datafile", "markerfile"}:
            references[normalized_key] = value.strip()
    return references


def _resolve_brainvision_reference(
    *,
    header_path: Path,
    reference: str,
    expected_suffix: str,
) -> Path:
    normalized = reference.strip().strip('"').strip("\x00").replace("\\", "/")
    relative = Path(normalized)
    windows_path = PureWindowsPath(normalized)
    if (
        not normalized
        or windows_path.drive
        or relative.is_absolute()
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise _brainvision_dependency_error(
            header_path,
            reference,
            "The dependency reference must be a safe relative path.",
        )
    if relative.suffix.casefold() != expected_suffix:
        raise _brainvision_dependency_error(
            header_path,
            reference,
            f"The dependency reference must name a {expected_suffix} file.",
        )

    bids_index = current_bids_dataset_index_for_path(header_path)
    if bids_index is not None and bids_index.contains_recording(header_path):
        indexed = bids_index.indexed_file_in_recording_directory(
            header_path,
            relative,
        )
        if indexed is None:
            raise _brainvision_dependency_error(
                header_path,
                reference,
                "The dependency was not listed in the BIDS dataset index.",
            )
        resolved = Path(indexed)
        if resolved.suffix.casefold() != expected_suffix:
            raise _brainvision_dependency_error(
                header_path,
                reference,
                f"The dependency reference must name a {expected_suffix} file.",
            )
        return resolved
    root = header_path.parent.resolve()
    current = root
    for part in relative.parts:
        exact = current / part
        if exact.exists():
            current = exact
            continue
        try:
            matches = [
                child
                for child in current.iterdir()
                if child.name.casefold() == part.casefold()
            ]
        except OSError as exc:
            raise _brainvision_dependency_error(
                header_path,
                reference,
                "The dependency directory could not be inspected.",
            ) from exc
        if len(matches) != 1:
            raise _brainvision_dependency_error(
                header_path,
                reference,
                "The dependency file was not found uniquely.",
            )
        current = matches[0]
    try:
        resolved = current.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise _brainvision_dependency_error(
            header_path,
            reference,
            "The dependency escapes the BrainVision header folder.",
        ) from exc
    if not resolved.is_file():
        raise _brainvision_dependency_error(
            header_path,
            reference,
            "The dependency is not a regular file.",
        )
    return resolved


def _brainvision_dependency_error(
    header_path: Path,
    reference: str,
    reason: str,
) -> PreconditionError:
    return PreconditionError(
        f"BrainVision parser dependency could not be admitted for {header_path.name}: "
        f"{reason}",
        diagnostics={
            "code": "brainvision_dependency_unavailable",
            "path": str(header_path.resolve(strict=False)),
            "reference": reference,
            "reason": reason,
        },
    )
