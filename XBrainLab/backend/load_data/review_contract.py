"""Canonical fields and path representations for version 3 review identities."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from functools import partial
from operator import itemgetter
from pathlib import Path
from typing import Any

from .choices import CARRIER_CHOICE_FIELDS, VALUE_DECISION_FIELDS
from .path_identity import (
    CanonicalPathIdentityScope,
    lexical_path_identity,
    resolved_path_identity,
    resolved_path_value,
)

_PLAN_BINDING_FIELDS = ("format", *CARRIER_CHOICE_FIELDS.values())


def normalized_bindings(
    plans: Iterable[Mapping[str, Any]],
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for plan in plans:
        raw_path = str(plan.get("path") or "").strip()
        if not raw_path:
            continue
        binding: dict[str, Any] = {
            "path": path_value(raw_path, path_identity_scope=path_identity_scope)
        }
        for field in _PLAN_BINDING_FIELDS:
            if value := str(plan.get(field) or "").strip():
                binding[field] = value
        if target := binding.get("selected_target_file"):
            binding["selected_target_file"] = path_value(
                target, path_identity_scope=path_identity_scope
            )
        target_files = normalized_paths(
            plan.get("selected_target_files") or (),
            path_identity_scope=path_identity_scope,
        )
        if target_files:
            binding["selected_target_files"] = target_files
        target_codes = sorted(
            {
                code
                for item in plan.get("selected_target_event_codes") or ()
                if (code := str(item).strip())
            }
        )
        if target_codes:
            binding["selected_target_event_codes"] = target_codes
        run_class_map = normalized_string_mapping(plan.get("run_class_map"))
        if run_class_map:
            binding["run_class_map"] = run_class_map
        value_decisions = _normalized_value_decisions(plan.get("value_decisions"))
        if value_decisions:
            binding["value_decisions"] = value_decisions
        result.append(binding)
    return sorted(result, key=lambda item: item["path"])


def normalized_paths(
    paths: Iterable[str],
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> list[str]:
    deduplicated = {
        path_value(path, path_identity_scope=path_identity_scope)
        for raw_path in paths
        if (path := str(raw_path).strip())
    }
    return sorted(
        deduplicated,
        key=lambda path: (
            path_key(path, path_identity_scope=path_identity_scope),
            path,
        ),
    )


def normalized_parser_dependencies(
    dependencies: Mapping[str, Iterable[str]] | None,
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw_owner, raw_dependencies in (dependencies or {}).items():
        owner = str(raw_owner).strip()
        if not owner:
            continue
        dependency_paths = normalized_paths(
            raw_dependencies,
            path_identity_scope=path_identity_scope,
        )
        if not dependency_paths:
            continue
        result.append(
            {
                "path": path_value(
                    owner,
                    path_identity_scope=path_identity_scope,
                ),
                "dependencies": dependency_paths,
            }
        )
    return sorted(result, key=lambda item: item["path"])


def identity_selected_eeg_files(
    identity: Mapping[str, Any],
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> list[str]:
    rows = identity.get("selected_eeg_files")
    if isinstance(rows, list):
        selected = normalized_paths(
            (str(item) for item in rows),
            path_identity_scope=path_identity_scope,
        )
        if selected:
            return selected
    return [
        row["path"]
        for row in identity_files(
            identity,
            path_identity_scope=path_identity_scope,
        )
        if row.get("role") == "selected_eeg"
    ]


def identity_parser_dependencies(
    identity: Mapping[str, Any],
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> dict[str, list[str]]:
    rows = identity.get("parser_dependencies")
    if not isinstance(rows, list):
        return {}
    result: dict[str, list[str]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        owner = str(row.get("path") or "").strip()
        raw_dependencies = row.get("dependencies")
        if not owner or not isinstance(raw_dependencies, list):
            continue
        normalized = normalized_paths(
            (str(item) for item in raw_dependencies),
            path_identity_scope=path_identity_scope,
        )
        if normalized:
            result[path_value(owner, path_identity_scope=path_identity_scope)] = (
                normalized
            )
    return result


def identity_files(
    identity: Mapping[str, Any] | None,
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(identity, Mapping):
        return []
    rows = identity.get("files")
    if not isinstance(rows, list):
        return []
    # Spellings are distinct on case-sensitive volumes even when lookup keys tie.
    files: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or not (
            path := str(row.get("path") or "").strip()
        ):
            continue
        resolved = path_value(path, path_identity_scope=path_identity_scope)
        if resolved not in files:
            files[resolved] = {
                "path": resolved,
                "role": str(row.get("role") or "label_carrier"),
                "file_bytes": row.get("file_bytes"),
                "sha256": str(row.get("sha256") or ""),
            }
    ordered = sorted(files, key=lambda path: (lexical_path_identity(path), path))
    return [files[path] for path in ordered]


def normalized_string_mapping(payload: Any) -> dict[str, str]:
    if not isinstance(payload, Mapping):
        return {}
    return {
        str(key): str(value).strip()
        for key, value in sorted(payload.items(), key=lambda item: str(item[0]))
        if str(value).strip()
    }


def normalized_nested_mapping(payload: Any) -> dict[str, dict[str, str]]:
    if not isinstance(payload, Mapping):
        return {}
    return {
        str(key): normalized
        for key, value in sorted(payload.items(), key=lambda item: str(item[0]))
        if (normalized := normalized_string_mapping(value))
    }


def _normalized_value_decisions(payload: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for raw_value, raw_decision in sorted(
        payload.items(), key=lambda item: str(item[0])
    ):
        if not isinstance(raw_decision, Mapping):
            continue
        decision = {
            field: raw_decision[field]
            for field in VALUE_DECISION_FIELDS
            if field in raw_decision
        }
        if decision:
            result[str(raw_value)] = decision
    return result


def file_identity_payload(
    row: Mapping[str, Any],
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> dict[str, Any]:
    path = path_key(str(row.get("path") or ""), path_identity_scope=path_identity_scope)
    return {**row, "path": path}


def files_identity_payload(
    files: Iterable[Mapping[str, Any]],
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> list[dict[str, Any]]:
    project = partial(file_identity_payload, path_identity_scope=path_identity_scope)
    return sorted(map(project, files), key=itemgetter("path"))


def contract_identity_payload(
    contract: Mapping[str, Any],
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> dict[str, Any]:
    """Project only identity-bearing paths. Raw decisions retain literal names."""
    key = partial(path_key, path_identity_scope=path_identity_scope)

    def ordered_keys(paths: Iterable[Any]) -> list[str]:
        return sorted(key(str(path)) for path in paths)

    def rows(name: str) -> list[dict[str, Any]]:
        return files_identity_payload(
            contract.get(name) or (), path_identity_scope=path_identity_scope
        )

    bindings = rows("bindings")
    for binding in bindings:
        if target := binding.get("selected_target_file"):
            binding["selected_target_file"] = key(str(target))
        if targets := binding.get("selected_target_files"):
            binding["selected_target_files"] = ordered_keys(targets)
    dependencies = rows("parser_dependencies")
    for row in dependencies:
        row["dependencies"] = ordered_keys(row.get("dependencies", []))
    return {
        **contract,
        "selected_eeg_files": ordered_keys(contract.get("selected_eeg_files") or ()),
        "parser_dependencies": dependencies,
        "bindings": bindings,
    }


def path_key(
    path: str | Path,
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> str:
    # Preserve the version 3 digest representation independently of IO paths.
    if path_identity_scope is not None:
        return lexical_path_identity(path_identity_scope.value(path))
    return resolved_path_identity(path)


def path_value(
    path: str | Path,
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> str:
    if path_identity_scope is not None:
        return path_identity_scope.value(path)
    return resolved_path_value(path)


def file_roles(
    selected_paths: list[str],
    parser_dependencies: list[dict[str, Any]],
    bindings: list[dict[str, Any]],
    sidecars: Mapping[str, Iterable[str]],
    scope: CanonicalPathIdentityScope | None,
) -> dict[str, str]:
    """Keep first role per exact path, including case-distinct NTFS siblings."""
    roles = dict.fromkeys(selected_paths, "selected_eeg")
    for dependency in parser_dependencies:
        for path in dependency["dependencies"]:
            roles.setdefault(path, "eeg_parser_dependency")
    for binding in bindings:
        roles.setdefault(binding["path"], "label_carrier")
    for role, paths in sidecars.items():
        for path in paths:
            roles.setdefault(path_value(path, path_identity_scope=scope), role)
    return roles
