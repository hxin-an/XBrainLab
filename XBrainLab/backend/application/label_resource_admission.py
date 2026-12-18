"""Receipt-bound resource admission for external label payloads."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from XBrainLab.backend.load_data.candidate import InterpretationCandidate
from XBrainLab.backend.load_data.label_resource_reader import (
    AdmittedLabelResourceReader,
    LabelResourceSpec,
)
from XBrainLab.backend.load_data.path_identity import (
    lexical_path_identity,
)
from XBrainLab.backend.load_data.resource_label_estimation import (
    SUPPORTED_EXTERNAL_LABEL_EXTENSIONS,
)
from XBrainLab.backend.load_data.resource_reader import AdmittedResourceReader

from .errors import PreconditionError
from .owned_work import owned_work_checkpoint
from .resource_guard import ResourcePreflightResult

NPY_MAGIC = b"\x93NUMPY"
NPY_SUPPORTED_VERSIONS = frozenset({(1, 0), (2, 0), (3, 0)})


def admit_reviewed_labels(
    candidate: InterpretationCandidate,
    preflight: ResourcePreflightResult,
) -> AdmittedLabelResourceReader | None:
    specs: list[LabelResourceSpec] = []
    for plan in candidate.label_carrier_plan:
        path = str(plan.get("path") or "").strip()
        if not path:
            continue
        time_model = str(plan.get("time_model") or "").strip().lower()
        placement = str(plan.get("placement_method") or "").strip().lower()
        sequence_only = placement != "event_code" and time_model == "trial_order"
        anchor = (
            None
            if sequence_only
            else (str(plan.get("selected_anchor") or "").strip() or None)
        )
        duration = None
        if anchor and placement != "event_code":
            duration = str(plan.get("selected_duration_field") or "").strip() or None
        specs.append(
            LabelResourceSpec(
                path=path,
                label_field=str(plan.get("selected_label_field") or "").strip() or None,
                anchor=anchor,
                duration_field=duration,
                sequence_only=sequence_only,
                event_code=placement == "event_code",
            )
        )
    if not specs:
        return None
    return admit_label_resources(specs, preflight)


def admit_label_resources(
    specs: Iterable[LabelResourceSpec],
    resource_preflight: Any,
) -> AdmittedLabelResourceReader:
    """Bind reviewed label specs to an already-authorized application preflight."""
    owned_work_checkpoint("Normalizing reviewed label resource scope")
    normalized_specs = _normalized_specs(specs)
    paths = [spec.path for spec in normalized_specs.values()]
    resource_count = len(paths)
    for index, path in enumerate(paths):
        owned_work_checkpoint(
            f"Inspecting reviewed label resource {index + 1} of {resource_count}",
            completed=index,
            total=resource_count,
        )
        _inspect_label_resource_path(Path(path))
    owned_work_checkpoint("Binding reviewed label resource reader")
    resource_reader = AdmittedResourceReader.from_resource_preflight(
        paths,
        resource_preflight,
    )
    admitted_reader = AdmittedLabelResourceReader(
        resource_reader,
        admitted_specs=normalized_specs,
    )
    for index, path in enumerate(paths):
        owned_work_checkpoint(
            f"Verifying reviewed label resource {index + 1} of {resource_count}",
            completed=index,
            total=resource_count,
        )
        # Keep the exact admission guard without reading a discarded payload hash.
        with admitted_reader.open_binary(path, purpose="label content identity"):
            pass
    owned_work_checkpoint(
        "Reviewed label resources admitted",
        completed=resource_count,
        total=resource_count,
    )
    return admitted_reader


def _normalized_specs(
    specs: Iterable[LabelResourceSpec],
) -> dict[str, LabelResourceSpec]:
    by_path: dict[str, LabelResourceSpec] = {}
    for raw_spec in specs:
        if not isinstance(raw_spec, LabelResourceSpec):
            raise PreconditionError("Label resource specs must be path-based.")
        spec = raw_spec.normalized()
        # normalized() already resolved the path. Keep the reviewed spelling for I/O.
        existing = by_path.setdefault(lexical_path_identity(spec.path), spec)
        if existing != spec:
            raise PreconditionError(
                "One label path cannot use conflicting parser configurations.",
                diagnostics={
                    "code": "label_resource_configuration_conflict",
                    "path": spec.path,
                },
            )
    if not by_path:
        raise PreconditionError("At least one label path is required.")
    return by_path


def _inspect_label_resource_path(path: Path) -> None:
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_EXTERNAL_LABEL_EXTENSIONS:
        raise PreconditionError(
            f"Label resource format cannot be inspected safely: {path}.",
            diagnostics={
                "code": "label_resource_format_uninspectable",
                "path": str(path),
                "format": suffix,
                "supported_formats": sorted(SUPPORTED_EXTERNAL_LABEL_EXTENSIONS),
            },
        )
    try:
        opened = path.open("rb")
    except OSError as exc:
        raise PreconditionError(
            f"Label resource is unavailable: {path}.",
            diagnostics={
                "code": "label_resource_unavailable",
                "path": str(path),
            },
        ) from exc
    with opened:
        file_stat = os.fstat(opened.fileno())
        if not stat.S_ISREG(file_stat.st_mode):
            raise PreconditionError(
                f"Label resource is not a regular file: {path}.",
                diagnostics={
                    "code": "label_resource_uninspectable",
                    "path": str(path),
                },
            )
        if suffix == ".npy":
            header = opened.read(8)
            if (
                len(header) != 8
                or header[:6] != NPY_MAGIC
                or tuple(header[6:8]) not in NPY_SUPPORTED_VERSIONS
            ):
                raise PreconditionError(
                    f"NumPy label resource could not be inspected: {path}.",
                    diagnostics={
                        "code": "label_resource_uninspectable",
                        "path": str(path),
                        "format": ".npy",
                    },
                )
