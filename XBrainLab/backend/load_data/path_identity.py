"""Path identity resolution shared by Data Interpretation review boundaries."""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, TypeVar

from XBrainLab.backend.utils.filesystem_identity import windows_path_comparison_key

PathMatchStatus = Literal["exact", "unique_basename", "missing", "ambiguous"]


@dataclass(frozen=True)
class ScanPathMatch:
    """Describe how one saved or selected path maps into the current scan."""

    requested: str
    status: PathMatchStatus
    resolved: str = ""
    candidates: tuple[str, ...] = ()

    @property
    def accepted(self) -> bool:
        return self.status in {"exact", "unique_basename"}


@dataclass(frozen=True, slots=True)
class CanonicalPathIdentityScope:
    """Canonical values retained only for one verified admission scope."""

    paths: frozenset[str]

    @classmethod
    def from_admitted_paths(
        cls,
        paths: Iterable[Any],
    ) -> CanonicalPathIdentityScope:
        """Keep distinct spellings on case-sensitive volumes."""
        return cls(frozenset(absolute_path_value(p) for p in paths if str(p).strip()))

    def value(self, value: Any) -> str:
        lexical = absolute_path_value(value)
        if lexical in self.paths and ".." not in Path(value).parts:
            return lexical
        return resolved_path_value(value)


def absolute_path_value(value: Any) -> str:
    """Absolute spelling without case folding or filesystem access."""
    return os.path.abspath(os.path.expanduser(str(value)))


def path_basename(value: str) -> str:
    """Return a basename for native or Windows recipe paths."""
    text = str(value).strip()
    if not text:
        return ""
    windows_path = PureWindowsPath(text)
    if windows_path.drive or "\\" in text:
        return windows_path.name or text
    return Path(text).name or text


def file_choice_keys(paths: Iterable[str]) -> dict[str, str]:
    """Use the short recipe key only when it identifies exactly one recording."""
    names = {path: path_basename(path) for path in paths}
    counts = Counter(name.casefold() for name in names.values())
    return {
        path: name if counts[name.casefold()] == 1 else path
        for path, name in names.items()
    }


_Choice = TypeVar("_Choice")


def bind_file_choices(
    values: Mapping[Any, _Choice], paths: Iterable[str]
) -> dict[str, _Choice]:
    """Match full paths exactly and accept a bare name only within a unique scope."""
    if not values:
        return {}
    full = {normalized_path_identity(str(key)): value for key, value in values.items()}
    bare = {
        str(key).casefold(): value
        for key, value in values.items()
        if str(key) == path_basename(str(key))
    }
    result: dict[str, _Choice] = {}
    for path, short in file_choice_keys(paths).items():
        key = normalized_path_identity(path)
        if key in full:
            result[path] = full[key]
        elif short == path_basename(path) and short.casefold() in bare:
            result[path] = bare[short.casefold()]
    return result


def normalized_path_identity(value: str) -> str:
    """Return a stable lexical identity without requiring the path to exist."""
    text = str(value).strip()
    if not text:
        return ""
    windows_path = PureWindowsPath(text)
    if windows_path.drive or "\\" in text:
        return windows_path_comparison_key(str(windows_path), casefold=True).replace(
            "\\", "/"
        )
    return Path(text).expanduser().as_posix()


def _native_path_key(path: str) -> str:
    if os.name == "nt":
        return windows_path_comparison_key(path)
    return os.path.normcase(path)


def lexical_path_identity(value: Any) -> str:
    """Compare a native path without walking the filesystem."""
    return _native_path_key(absolute_path_value(value))


def resolved_path_value(value: Any) -> str:
    """Resolve a native path while retaining its spelling for product state."""
    return str(Path(str(value)).expanduser().resolve(strict=False))


def resolved_path_identity(value: Any) -> str:
    """Return a native filesystem comparison key for a resolved path value."""
    return _native_path_key(resolved_path_value(value))


def deduplicate_resolved_paths(values: Iterable[Any]) -> list[str]:
    """Deduplicate native paths by identity while preserving the first spelling."""
    first: dict[str, str] = {}
    for value in values:
        path = resolved_path_value(value)
        first.setdefault(_native_path_key(path), path)
    return list(first.values())


def resolve_scan_paths(requested: list[str], scanned: list[str]) -> list[ScanPathMatch]:
    """Match a batch of saved paths against one scan, preserving candidate order."""
    if not requested:
        return []
    by_identity: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    for path in dict.fromkeys(str(item).strip() for item in scanned):
        if path:
            by_identity.setdefault(normalized_path_identity(path), []).append(path)
            by_name.setdefault(path_basename(path).casefold(), []).append(path)
    matches: list[ScanPathMatch] = []
    for path in requested:
        text = str(path).strip()
        candidates = by_identity.get(normalized_path_identity(text))
        status: PathMatchStatus = "exact"
        if not candidates:
            candidates = by_name.get(path_basename(text).casefold(), [])
            status = "unique_basename"
        if not candidates:
            status = "missing"
        elif len(candidates) > 1:
            status = "ambiguous"
        matches.append(
            ScanPathMatch(
                text,
                status,
                candidates[0] if len(candidates) == 1 else "",
                tuple(candidates),
            )
        )
    return matches


def resolve_required_paths(
    required: list[str],
    known: list[str],
    *,
    active: list[str] | None = None,
    remapped: dict[str, str] | None = None,
) -> list[ScanPathMatch]:
    """Resolve against discovery before narrowing or deduplicating a selection."""
    targets = [remapped.get(path, path) for path in required] if remapped else required
    matches = resolve_scan_paths(targets, known)
    # A bare alias denotes its same-named full path, never a different basename.
    full_paths = {
        path_basename(path).casefold(): normalized_path_identity(path)
        for path in required
        if path != path_basename(path)
    }
    sources: dict[str, set[str]] = {}
    for index, match in enumerate(matches):
        path = required[index]
        if (
            match.status == "unique_basename"
            and match.requested != path
            and match.requested != path_basename(match.requested)
        ):
            # A user-specified replacement path must identify the actual file.
            matches[index] = ScanPathMatch(match.requested, "missing")
        elif match.accepted:
            source = full_paths.get(path.casefold()) or normalized_path_identity(path)
            sources.setdefault(match.resolved, set()).add(source)
    for index, match in enumerate(matches):
        if not match.accepted:
            continue
        original = required[index]
        target = normalized_path_identity(match.resolved)
        if len(sources[match.resolved]) > 1 and (
            normalized_path_identity(original) != target
            and original.casefold() != path_basename(match.resolved).casefold()
        ):
            matches[index] = ScanPathMatch(original, "missing")
    return matches if active is None else active_scan_matches(matches, active)


def active_scan_matches(
    matches: list[ScanPathMatch], active: list[str]
) -> list[ScanPathMatch]:
    """Narrow accepted matches without resolving aliases against a smaller scan."""
    keys = {normalized_path_identity(path) for path in active}
    return [
        ScanPathMatch(match.requested, "missing")
        if match.accepted and normalized_path_identity(match.resolved) not in keys
        else match
        for match in matches
    ]


def unresolved_scan_path_descriptions(
    required: list[str],
    scanned: list[str],
) -> list[str]:
    """Describe unresolved paths against the current scan."""
    return describe_unresolved_matches(resolve_scan_paths(required, scanned))


def describe_unresolved_matches(
    matches: Iterable[ScanPathMatch],
) -> list[str]:
    """Return actionable full-identity descriptions for unresolved paths."""
    issues: list[str] = []
    for match in matches:
        if match.accepted:
            continue
        if match.status == "ambiguous":
            description = (
                f"{match.requested} (ambiguous; matches: "
                + ", ".join(match.candidates)
                + ")"
            )
        else:
            description = f"{match.requested} (not found)"
        if description not in issues:
            issues.append(description)
    return issues


def exclude_paths(paths: list[str], excluded: list[str]) -> list[str]:
    if not excluded:
        return list(paths)
    excluded_paths = set(excluded)
    names = [Path(path).name or path for path in paths]
    counts = Counter(names)
    return [
        path
        for path, name in zip(paths, names, strict=True)
        if path not in excluded_paths
        and not (counts[name] == 1 and name in excluded_paths)
    ]


def remap_paths(
    paths: list[str], remap: dict[str, str], known: list[str] | None = None
) -> dict[str, str]:
    """Resolve saved aliases once per selection, preserving explicit full paths."""
    if not remap:
        return {path: path.strip() for path in paths}
    mapped: dict[str, str] = {}
    unresolved: list[str] = []
    for path in paths:
        key = path.strip()
        mapped[path] = remap[key] if key and key in remap else key
        if key and key not in remap:
            unresolved.append(path)
    if not unresolved:
        return mapped

    # A partial remap must not redirect another recording with the same name.
    identities: dict[str, set[str]] = {}
    for item in [*(known or paths), *remap]:
        name = path_basename(item)
        if name != item:
            identities.setdefault(name.casefold(), set()).add(
                normalized_path_identity(item)
            )
    for path, match in zip(
        unresolved, resolve_scan_paths(unresolved, list(remap)), strict=True
    ):
        if match.status == "exact" or (
            match.status == "unique_basename"
            and len(identities.get(path_basename(path).casefold(), ())) <= 1
        ):
            mapped[path] = remap[match.resolved]
    return mapped


def match_dependency_path(
    root: Path, relative: Path, *, use_native_lookup: bool
) -> Path | None:
    """Find the literal spelling or a unique case-insensitive match per component.

    BrainVision can use the native lookup first. EEGLAB requires the directory
    entry spelling even on a case-insensitive volume. Callers validate containment
    and the format's link policy before admitting the result.
    """
    current = root
    for part in relative.parts:
        candidate = current / part
        if use_native_lookup and candidate.exists():
            current = candidate
            continue
        folded = part.casefold()
        matches = [
            child for child in current.iterdir() if child.name.casefold() == folded
        ]
        if not use_native_lookup:
            exact = [child for child in matches if child.name == part]
            if len(exact) == 1:
                current = exact[0]
                continue
        if len(matches) != 1:
            return None
        current = matches[0]
    return current
