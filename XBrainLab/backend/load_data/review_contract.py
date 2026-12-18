"""Canonical fields and path representations for version 3 review identities."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .choices import VALUE_DECISION_FIELDS
from .path_identity import (
    CanonicalPathIdentityScope,
    lexical_path_identity,
    resolved_path_identity,
    resolved_path_value,
)

_PLAN_BINDING_FIELDS = (
    "format",
    "selected_target_file",
    "selected_label_field",
    "selected_anchor",
    "selected_duration_field",
    "time_model",
    "sample_index_base",
    "sample_index_origin",
    "placement_method",
    "granularity",
    "role",
)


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
            "path": path_value(
                raw_path,
                path_identity_scope=path_identity_scope,
            )
        }
        for field in _PLAN_BINDING_FIELDS:
            value = str(plan.get(field) or "").strip()
            if not value:
                continue
            if field == "selected_target_file":
                value = path_value(
                    value,
                    path_identity_scope=path_identity_scope,
                )
            binding[field] = value
        target_files = normalized_paths(
            (
                str(item)
                for item in plan.get("selected_target_files", []) or []
                if str(item).strip()
            ),
            path_identity_scope=path_identity_scope,
        )
        if target_files:
            binding["selected_target_files"] = target_files
        target_codes = sorted(
            {
                str(item).strip()
                for item in plan.get("selected_target_event_codes", []) or []
                if str(item).strip()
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
    result: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        path = str(row.get("path") or "").strip()
        if not path:
            continue
        resolved = path_value(
            path,
            path_identity_scope=path_identity_scope,
        )
        if resolved in seen:
            continue
        seen.add(resolved)
        normalized = {
            "path": resolved,
            "role": str(row.get("role") or "label_carrier"),
            "file_bytes": row.get("file_bytes"),
            "sha256": str(row.get("sha256") or ""),
        }
        result.append((lexical_path_identity(resolved), normalized))
    return [
        row
        for _identity, row in sorted(
            result,
            key=lambda item: (item[0], item[1]["path"]),
        )
    ]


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
    payload = dict(row)
    payload["path"] = path_key(
        str(row.get("path") or ""),
        path_identity_scope=path_identity_scope,
    )
    return payload


def files_identity_payload(
    files: Iterable[Mapping[str, Any]],
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> list[dict[str, Any]]:
    return sorted(
        (
            file_identity_payload(
                row,
                path_identity_scope=path_identity_scope,
            )
            for row in files
        ),
        key=lambda row: str(row["path"]),
    )


def contract_identity_payload(
    contract: Mapping[str, Any],
    *,
    path_identity_scope: CanonicalPathIdentityScope | None = None,
) -> dict[str, Any]:
    bindings: list[dict[str, Any]] = []
    for raw_binding in contract.get("bindings", []) or []:
        binding = dict(raw_binding)
        binding["path"] = path_key(
            str(binding.get("path") or ""),
            path_identity_scope=path_identity_scope,
        )
        if binding.get("selected_target_file"):
            binding["selected_target_file"] = path_key(
                str(binding["selected_target_file"]),
                path_identity_scope=path_identity_scope,
            )
        if binding.get("selected_target_files"):
            binding["selected_target_files"] = sorted(
                path_key(
                    str(path),
                    path_identity_scope=path_identity_scope,
                )
                for path in binding["selected_target_files"]
            )
        bindings.append(binding)
    parser_dependencies = [
        {
            **dict(row),
            "path": path_key(
                str(row.get("path") or ""),
                path_identity_scope=path_identity_scope,
            ),
            "dependencies": sorted(
                path_key(
                    str(path),
                    path_identity_scope=path_identity_scope,
                )
                for path in row.get("dependencies", [])
            ),
        }
        for row in contract.get("parser_dependencies", []) or []
    ]
    return {
        **dict(contract),
        "selected_eeg_files": sorted(
            path_key(str(path), path_identity_scope=path_identity_scope)
            for path in contract.get("selected_eeg_files", []) or []
        ),
        "parser_dependencies": sorted(
            parser_dependencies,
            key=lambda row: str(row["path"]),
        ),
        "bindings": sorted(bindings, key=lambda row: str(row["path"])),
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
