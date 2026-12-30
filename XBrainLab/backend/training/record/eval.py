"""Evaluation records and persistence for model metrics and saliency artifacts."""

from __future__ import annotations

import copy
import os
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from typing import Any, Generic, TypeVar, cast, overload

import numpy as np

from XBrainLab.backend.evaluation.metrics import per_class_metrics
from XBrainLab.backend.saliency.methods import (
    SALIENCY_METHOD_STORE_NAMES,
    has_saliency_data,
)

from ...saliency.artifact_integrity import (
    SaliencyArtifactIntegrityError,
    SaliencyIntegrityReason,
    build_saliency_artifact_manifest,
    compose_saliency_artifact_manifest,
    verify_saliency_artifact_manifest,
)
from ...saliency.provenance import (
    SaliencyArtifactContext,
    SaliencyContextError,
    SaliencyProducerIdentity,
)
from ...utils.filesystem_identity import (
    FilesystemIdentityError,
    StableDirectoryIdentity,
    retain_directory_identity,
)
from ...utils.logger import logger
from .artifact_store import (
    EVALUATION_RECORD_ARTIFACT_TYPE,
    ArtifactStoreError,
    UnsupportedArtifactError,
    read_json_npz_artifact,
    write_json_npz_artifact,
)

EVAL_ARTIFACT_SCHEMA_VERSION = 4
EVAL_ARTIFACT_BASENAMES = frozenset(
    {"eval", "eval-training", "eval-validation", "eval-test"}
)


def _freeze_array(value: object) -> np.ndarray:
    """Detach an array into bytes that cannot be made writable again."""
    array = np.asarray(value)
    if array.dtype.hasobject:
        raise SaliencyContextError("Saliency snapshots cannot contain object arrays.")
    return np.ndarray(
        shape=array.shape, dtype=array.dtype, buffer=array.tobytes(order="C")
    )


def _readonly_array_view(canonical: np.ndarray) -> np.ndarray:
    """Return an isolated header over immutable bytes, without a payload copy."""
    return np.ndarray(
        shape=canonical.shape,
        dtype=canonical.dtype,
        buffer=canonical.base,
    )


def _decode_eval_artifact(
    payload: dict[str, object],
    arrays: dict[str, np.ndarray],
) -> tuple[np.ndarray, np.ndarray, dict[str, dict[int, np.ndarray]]]:
    label_array = payload.get("label_array")
    output_array = payload.get("output_array")
    raw_stores = payload.get("saliency_stores")
    if not isinstance(label_array, str) or label_array not in arrays:
        raise ArtifactStoreError(
            "Evaluation artifact label array reference is invalid."
        )
    if not isinstance(output_array, str) or output_array not in arrays:
        raise ArtifactStoreError(
            "Evaluation artifact output array reference is invalid."
        )
    if type(raw_stores) is not dict or set(raw_stores) != set(
        SALIENCY_METHOD_STORE_NAMES.values()
    ):
        raise ArtifactStoreError(
            "Evaluation artifact saliency store index is malformed."
        )
    consumed_arrays = {label_array, output_array}
    reconstructed_stores: dict[str, dict[int, np.ndarray]] = {}
    for attribute in SALIENCY_METHOD_STORE_NAMES.values():
        raw_entries = raw_stores[attribute]
        if not isinstance(raw_entries, list):
            raise ArtifactStoreError(
                f"Evaluation saliency store {attribute!r} is malformed."
            )
        reconstructed: dict[int, np.ndarray] = {}
        for entry in raw_entries:
            if type(entry) is not dict or set(entry) != {
                "class_index",
                "array",
            }:
                raise ArtifactStoreError(
                    f"Evaluation saliency store {attribute!r} is malformed."
                )
            class_index = entry["class_index"]
            array_name = entry["array"]
            if (
                isinstance(class_index, bool)
                or not isinstance(class_index, int)
                or class_index in reconstructed
                or not isinstance(array_name, str)
                or array_name not in arrays
                or array_name in consumed_arrays
            ):
                raise ArtifactStoreError(
                    f"Evaluation saliency store {attribute!r} is malformed."
                )
            reconstructed[class_index] = arrays[array_name]
            consumed_arrays.add(array_name)
        reconstructed_stores[attribute] = reconstructed
    if consumed_arrays != set(arrays):
        raise ArtifactStoreError(
            "Evaluation artifact contains unreferenced numeric arrays."
        )
    return arrays[label_array], arrays[output_array], reconstructed_stores


_T = TypeVar("_T")


class _ResultField(Generic[_T]):
    """Writable during computation. After sealing expose only isolated views."""

    def __init__(self, sealed_view: Callable[[_T], _T], *, copy_input: bool = False):
        self.sealed_view = sealed_view
        self.copy_input = copy_input

    def __set_name__(self, owner: type, name: str) -> None:
        self.storage = f"_{name}"

    @overload
    def __get__(self, record: None, owner: type) -> _ResultField[_T]: ...
    @overload
    def __get__(self, record: EvalRecord, owner: type) -> _T: ...

    def __get__(self, record: EvalRecord | None, owner: type) -> _T | _ResultField[_T]:
        if record is None:
            return self
        value = getattr(record, self.storage)
        return self.sealed_view(value) if record._saliency_result_sealed else value

    def __set__(self, record: EvalRecord, value: _T) -> None:
        if record._saliency_result_sealed:
            raise AttributeError("Completed saliency results are immutable.")
        setattr(
            record, self.storage, copy.deepcopy(value) if self.copy_input else value
        )


def _readonly_store(store: dict) -> dict:
    return {key: _readonly_array_view(value) for key, value in store.items()}


class EvalRecord:
    """Record class for storing and exporting model evaluation results.

    Stores ground truth labels, model outputs, and saliency maps from
    multiple attribution methods, organized by class index.

    Attributes:
        label: Ground truth label array of shape ``(n,)``.
        output: Model output array of shape ``(n, num_classes)``.
        gradient: Dictionary mapping class indices to gradient arrays.
        gradient_input: Dictionary mapping class indices to gradient*input arrays.
        smoothgrad: Dictionary mapping class indices to SmoothGrad arrays.
        smoothgrad_sq: Dictionary mapping class indices to SmoothGrad² arrays.
        vargrad: Dictionary mapping class indices to VarGrad arrays.

    """

    _label: np.ndarray
    _output: np.ndarray
    _saliency_result_sealed: bool
    _saliency_context_error: str | None
    _saliency_context_missing: bool
    _saliency_integrity_error: SaliencyArtifactIntegrityError | None
    _saliency_method_parameters: Mapping[str, object]
    _saliency_noise_seeds: Mapping[str, object]
    _saliency_integrity_manifest: Mapping[str, object] | None

    label = _ResultField(_readonly_array_view)
    output = _ResultField(_readonly_array_view)
    gradient = _ResultField(_readonly_store)
    gradient_input = _ResultField(_readonly_store)
    smoothgrad = _ResultField(_readonly_store)
    smoothgrad_sq = _ResultField(_readonly_store)
    vargrad = _ResultField(_readonly_store)
    saliency_method_parameters = _ResultField[Mapping[str, object]](
        copy.deepcopy, copy_input=True
    )
    saliency_noise_seeds = _ResultField[Mapping[str, object]](
        copy.deepcopy, copy_input=True
    )
    saliency_integrity_manifest = _ResultField[Mapping[str, object] | None](
        copy.deepcopy, copy_input=True
    )

    def __setattr__(self, name: str, value: object) -> None:
        if (
            name in {"evaluation_split", "saliency_context"}
            and self._saliency_result_sealed
        ):
            raise AttributeError("Completed saliency results are immutable.")
        object.__setattr__(self, name, value)

    def __init__(
        self,
        label: np.ndarray,
        output: np.ndarray,
        gradient: dict,
        gradient_input: dict,
        smoothgrad: dict,
        smoothgrad_sq: dict,
        vargrad: dict,
        evaluation_split: str = "unknown",
        *,
        saliency_context: SaliencyArtifactContext | dict[str, Any] | None = None,
        saliency_method_parameters: Mapping[str, object] | None = None,
        saliency_noise_seeds: Mapping[str, object] | None = None,
        saliency_integrity_manifest: Mapping[str, object] | None = None,
        _from_artifact: bool = False,
    ) -> None:
        """Initialize the evaluation record.

        Args:
            label: Ground truth label array of shape ``(n,)``.
            output: Model output array of shape ``(n, num_classes)``.
            gradient: Per-class gradient saliency maps.
            gradient_input: Per-class gradient*input saliency maps.
            smoothgrad: Per-class SmoothGrad saliency maps.
            smoothgrad_sq: Per-class SmoothGrad² saliency maps.
            vargrad: Per-class VarGrad saliency maps.
            evaluation_split: Data split used for this final evaluation.
            saliency_context: Immutable EEG identity used when interpreting
                class-indexed and channel-indexed saliency arrays.
            saliency_method_parameters: Exact effective parameters by method.
            saliency_noise_seeds: Noise-tunnel seed by stochastic method.
            saliency_integrity_manifest: Serialized payload integrity manifest.

        """
        self._saliency_result_sealed = False
        self.label = label
        self.output = output
        self.gradient = gradient
        self.gradient_input = gradient_input
        self.smoothgrad = smoothgrad
        self.smoothgrad_sq = smoothgrad_sq
        self.vargrad = vargrad
        self.evaluation_split = str(evaluation_split or "unknown")
        if isinstance(saliency_context, dict):
            saliency_context = SaliencyArtifactContext.from_payload(saliency_context)
        self.saliency_context = saliency_context
        self._loaded_from_artifact = _from_artifact
        self._saliency_context_error = None
        self._saliency_context_missing = False
        self._saliency_integrity_error = None
        self.saliency_method_parameters = dict(saliency_method_parameters or {})
        self.saliency_noise_seeds = dict(saliency_noise_seeds or {})
        self.saliency_integrity_manifest = (
            dict(saliency_integrity_manifest)
            if saliency_integrity_manifest is not None
            else None
        )
        has_maps = self.has_saliency_data()
        if has_maps and not self.saliency_method_parameters:
            self.saliency_method_parameters = {
                method: {}
                for method, store in self._saliency_stores().items()
                if has_saliency_data(store)
            }
        if not _from_artifact and has_maps and self.saliency_context is not None:
            self._seal_saliency_integrity()

    @property
    def saliency_context_status(self) -> str:
        """Return the explicit compatibility state for saliency identity."""
        if self._saliency_context_error is not None:
            if self._saliency_context_missing:
                return "legacy_missing"
            return "incompatible"
        if self.saliency_context is not None:
            return "verified"
        if not self.has_saliency_data():
            return "not_applicable"
        if self._loaded_from_artifact:
            return "legacy_missing"
        return "runtime_unbound"

    @property
    def saliency_recompute_reason(self) -> str | None:
        """Return an actionable reason when persisted saliency is unusable."""
        return self._saliency_context_error

    @property
    def saliency_integrity_reason(self) -> SaliencyIntegrityReason | None:
        """Return the typed artifact-integrity reason, when validation failed."""
        if self._saliency_integrity_error is None:
            return None
        return self._saliency_integrity_error.reason

    def has_saliency_data(self) -> bool:
        """Return whether any attribution method contains class results."""
        return any(
            has_saliency_data(getattr(self, f"_{attribute}"))
            for attribute in SALIENCY_METHOD_STORE_NAMES.values()
        )

    def bind_saliency_context(
        self,
        epoch_data: Any,
        *,
        producer_identity: SaliencyProducerIdentity | None = None,
        _sealed_epoch_data_fingerprint: str | None = None,
    ) -> SaliencyArtifactContext:
        """Bind a fresh runtime saliency record to one immutable EEG context.

        Persisted legacy records are never rebound because doing so would assign
        old class/channel indices using whichever dataset happens to be active.
        The internal fingerprint is reused only for a fresh result immediately
        from its admitted compute batch; rebinding always reads current data.
        """
        if self.saliency_context is None and self._loaded_from_artifact:
            raise SaliencyContextError(
                "This legacy saliency artifact does not contain identity context. "
                "Recompute saliency for the current dataset."
            )
        current = self._build_saliency_context(
            epoch_data,
            producer_identity=producer_identity,
            sealed_epoch_data_fingerprint=(
                _sealed_epoch_data_fingerprint
                if self.saliency_context is None
                else None
            ),
        )
        if self.saliency_context is None:
            self.saliency_context = current
            self._saliency_context_error = None
            self._seal_saliency_integrity()
            return current
        return self._validate_saliency_context(current)

    def _build_saliency_context(
        self,
        epoch_data: Any,
        *,
        producer_identity: SaliencyProducerIdentity | None,
        sealed_epoch_data_fingerprint: str | None = None,
    ) -> SaliencyArtifactContext:
        """Build the current EEG identity using the trained output contract."""
        expected_class_count = None
        outputs = np.asarray(self.output)
        if outputs.ndim == 2 and outputs.shape[1] > 0:
            expected_class_count = int(outputs.shape[1])
        if producer_identity is None:
            if self.saliency_context is None:
                raise SaliencyContextError(
                    "Saliency producer provenance is unavailable. Recompute "
                    "saliency for the current dataset."
                )
            producer_identity = self.saliency_context.producer_identity
        return SaliencyArtifactContext.from_epoch_data(
            epoch_data,
            class_count=expected_class_count,
            producer_identity=producer_identity,
            sealed_epoch_data_fingerprint=sealed_epoch_data_fingerprint,
        )

    def _validate_saliency_context(
        self,
        current: SaliencyArtifactContext,
    ) -> SaliencyArtifactContext:
        """Compare one current identity with the immutable artifact identity."""
        self._raise_saliency_context_error()
        if self.saliency_context is None:
            raise SaliencyContextError("Saliency identity context is not bound.")
        differences = self.saliency_context.mismatch_details(current)
        if differences:
            raise SaliencyContextError(
                "Saliency artifact does not match the current EEG "
                f"{', '.join(differences)}. Recompute saliency before rendering."
            )
        if not self._saliency_result_sealed:
            self._verify_saliency_integrity()
        return self.saliency_context

    def validate_saliency_producer_identity(
        self,
        producer_identity: SaliencyProducerIdentity,
    ) -> SaliencyProducerIdentity:
        """Validate dataset/split/run/model provenance without EEG array access."""
        self._raise_saliency_context_error()
        if self.saliency_context is None:
            raise SaliencyContextError(
                "Saliency producer provenance is missing. Recompute saliency."
            )
        differences = self.saliency_context.producer_identity.mismatch_details(
            producer_identity
        )
        if differences:
            raise SaliencyContextError(
                "Saliency artifact does not match the current "
                f"{', '.join(differences)}. Recompute saliency before rendering."
            )
        if not self._saliency_result_sealed:
            self._verify_saliency_integrity()
        return self.saliency_context.producer_identity

    def validate_sealed_saliency_render_snapshot(
        self,
        epoch_data: Any,
        *,
        producer_identity: SaliencyProducerIdentity,
    ) -> SaliencyArtifactContext:
        """Validate live model/split and EEG axes without hashing sealed payloads."""
        self._raise_saliency_context_error()
        if not self._saliency_result_sealed or self.saliency_context is None:
            raise SaliencyContextError(
                "Saliency result is not sealed. Recompute saliency."
            )
        outputs = np.asarray(self.output)
        class_count = int(outputs.shape[1]) if outputs.ndim == 2 else None
        current = SaliencyArtifactContext.from_epoch_data(
            epoch_data,
            class_count=class_count,
            producer_identity=producer_identity,
            sealed_epoch_data_fingerprint=self.saliency_context.epoch_data_fingerprint,
        )
        return self._validate_saliency_context(current)

    def mark_saliency_context_incompatible(self, reason: str) -> None:
        """Fail closed while preserving non-saliency evaluation metrics."""
        normalized = str(reason).strip()
        if not normalized:
            normalized = "Saliency provenance is incompatible."
        if "recompute saliency" not in normalized.lower():
            normalized = f"{normalized} Recompute saliency for the current run."
        self._saliency_context_error = normalized

    def mark_saliency_integrity_incompatible(
        self,
        error: SaliencyArtifactIntegrityError,
    ) -> None:
        """Preserve metrics while retaining a typed fail-closed saliency error."""
        self.mark_saliency_context_incompatible(str(error))
        self._saliency_integrity_error = SaliencyArtifactIntegrityError(
            error.reason, self._saliency_context_error or str(error)
        )

    def _raise_saliency_context_error(self) -> None:
        if self._saliency_integrity_error is not None:
            raise self._saliency_integrity_error
        if self._saliency_context_error is not None:
            raise SaliencyContextError(self._saliency_context_error)

    def _saliency_stores(self) -> dict[str, Mapping[object, object]]:
        return {
            method: cast(Mapping[object, object], getattr(self, attribute))
            for method, attribute in SALIENCY_METHOD_STORE_NAMES.items()
        }

    def _detached_saliency_stores(self) -> dict[str, dict[object, np.ndarray]]:
        """Take an immutable snapshot for fresh and reloaded results alike."""
        return {
            method: {key: _freeze_array(value) for key, value in store.items()}
            for method, store in self._saliency_stores().items()
        }

    def _seal_saliency_integrity(self) -> dict[str, object]:
        if self.saliency_context is None:
            raise SaliencyContextError(
                "Saliency integrity cannot be sealed without identity context."
            )
        detached_stores = self._detached_saliency_stores()
        manifest = build_saliency_artifact_manifest(
            detached_stores,
            context=self.saliency_context,
            method_parameters=self.saliency_method_parameters,
            noise_seeds=self.saliency_noise_seeds,
        )
        parameters = manifest["method_parameters"]
        seeds = manifest["noise_seeds"]
        if not isinstance(parameters, dict) or not isinstance(seeds, dict):
            raise SaliencyArtifactIntegrityError(
                SaliencyIntegrityReason.MALFORMED_MANIFEST,
                "Generated saliency manifest contract is malformed.",
            )
        self._freeze_verified_saliency_result(detached_stores, manifest)
        return manifest

    def retain_compatible_saliency_methods(
        self,
        previous: EvalRecord,
        *,
        recomputed_methods: set[str],
    ) -> None:
        """Retain compatible sealed methods while replacing requested methods.

        Fresh evaluator output is authoritative for every requested method.  Old
        immutable buffers are reused only for other methods from the same
        evaluation identity, so a partial fresh result can never be masked by
        previous output.
        """
        if not recomputed_methods:
            return
        if not self._saliency_result_sealed:
            raise SaliencyContextError("Fresh saliency output is not sealed.")
        fresh_manifest = self._saliency_integrity_manifest
        if (
            not isinstance(fresh_manifest, dict)
            or set(cast(list[str], fresh_manifest.get("methods", ())))
            != recomputed_methods
        ):
            raise SaliencyContextError(
                "Fresh saliency output does not cover exactly the requested methods."
            )
        if not previous._saliency_result_sealed:
            return
        if (
            self.saliency_context is None
            or previous.saliency_context != self.saliency_context
            or previous.evaluation_split != self.evaluation_split
            or previous._saliency_context_error is not None
            or previous._saliency_integrity_error is not None
        ):
            return
        retained_manifest = previous._saliency_integrity_manifest
        if not isinstance(retained_manifest, dict) or fresh_manifest.get(
            "runtime_contract"
        ) != retained_manifest.get("runtime_contract"):
            return
        if not set(cast(list[str], retained_manifest.get("methods", ()))).difference(
            recomputed_methods
        ):
            return

        # Both records are sealed. Retain the existing immutable buffers, but
        # never use an old store for a method requested in this computation.
        stores = {
            method: getattr(
                self if method in recomputed_methods else previous, f"_{attribute}"
            )
            for method, attribute in SALIENCY_METHOD_STORE_NAMES.items()
        }
        manifest = compose_saliency_artifact_manifest(
            fresh_manifest,
            retained_manifest,
            recomputed_methods=recomputed_methods,
        )
        self._freeze_verified_saliency_result(stores, manifest)

    def _freeze_verified_saliency_result(
        self,
        detached_stores: Mapping[str, Mapping[object, np.ndarray]] | None = None,
        manifest: Mapping[str, object] | None = None,
    ) -> None:
        """Seal a fully verified result without exposing mutable array headers."""
        stores = detached_stores or self._detached_saliency_stores()
        # Merging compatible methods does not change predictions. Their buffers
        # already belong to this record and must not be frozen a second time.
        frozen_label = (
            self._label if self._saliency_result_sealed else _freeze_array(self._label)
        )
        frozen_output = (
            self._output
            if self._saliency_result_sealed
            else _freeze_array(self._output)
        )
        parameters = (
            manifest.get("method_parameters")
            if manifest is not None
            else self.saliency_method_parameters
        )
        seeds = (
            manifest.get("noise_seeds")
            if manifest is not None
            else self.saliency_noise_seeds
        )
        frozen_manifest = (
            manifest if manifest is not None else self.saliency_integrity_manifest
        )
        for method, attribute in SALIENCY_METHOD_STORE_NAMES.items():
            object.__setattr__(self, f"_{attribute}", dict(stores[method]))
        object.__setattr__(self, "_label", frozen_label)
        object.__setattr__(self, "_output", frozen_output)
        object.__setattr__(
            self, "_saliency_method_parameters", copy.deepcopy(parameters)
        )
        object.__setattr__(self, "_saliency_noise_seeds", copy.deepcopy(seeds))
        object.__setattr__(
            self, "_saliency_integrity_manifest", copy.deepcopy(frozen_manifest)
        )
        object.__setattr__(self, "_saliency_integrity_error", None)
        object.__setattr__(self, "_saliency_result_sealed", True)

    def _verify_saliency_integrity(self) -> dict[str, object] | None:
        if not self.has_saliency_data():
            return None
        if self.saliency_context is None:
            raise SaliencyArtifactIntegrityError(
                SaliencyIntegrityReason.PRODUCER_MISMATCH,
                "Saliency integrity cannot be verified without identity context.",
            )
        manifest = verify_saliency_artifact_manifest(
            self.saliency_integrity_manifest,
            self._saliency_stores(),
            context=self.saliency_context,
            method_parameters=self.saliency_method_parameters,
            noise_seeds=self.saliency_noise_seeds,
        )
        self.saliency_integrity_manifest = manifest
        return manifest

    def _require_persistable_saliency_context(self) -> None:
        self._raise_saliency_context_error()
        if not self.has_saliency_data():
            return
        if self.saliency_context is None:
            raise SaliencyContextError(
                "Saliency cannot be persisted without class, channel, and EEG epoch "
                "identity context. Bind the evaluation record to its EEG epoch "
                "data first."
            )
        if self._saliency_integrity_manifest is None:
            self._seal_saliency_integrity()
        elif not self._saliency_result_sealed:
            self._verify_saliency_integrity()

    def export(
        self,
        target_path: str,
        *,
        artifact_basename: str = "eval",
        requires_primary: bool = False,
        directory_identity: StableDirectoryIdentity | None = None,
    ) -> None:
        """Export the evaluation record as JSON metadata and numeric NPZ arrays.

        Args:
            target_path: Directory where ``eval`` and ``eval.npz`` are saved.

        """
        if artifact_basename not in EVAL_ARTIFACT_BASENAMES:
            raise ValueError("Unsupported evaluation artifact basename")
        self._require_persistable_saliency_context()
        arrays: dict[str, object] = {
            "label": self.label,
            "output": self.output,
        }
        saliency_stores: dict[str, list[dict[str, object]]] = {}
        for attribute in SALIENCY_METHOD_STORE_NAMES.values():
            store = getattr(self, attribute)
            if type(store) is not dict:
                raise ArtifactStoreError(
                    f"Evaluation saliency store {attribute!r} must be a plain mapping."
                )
            entries: list[dict[str, object]] = []
            for index, (class_index, values) in enumerate(store.items()):
                array_name = f"saliency.{attribute}.{index}"
                arrays[array_name] = values
                entries.append(
                    {
                        "class_index": class_index,
                        "array": array_name,
                    }
                )
            saliency_stores[attribute] = entries
        payload = {
            "artifact_schema_version": EVAL_ARTIFACT_SCHEMA_VERSION,
            "label_array": "label",
            "output_array": "output",
            "saliency_stores": saliency_stores,
            "evaluation_split": self.evaluation_split,
            "saliency_context": (
                self.saliency_context.to_payload()
                if self.saliency_context is not None
                else None
            ),
            "saliency_method_parameters": copy.deepcopy(
                self._saliency_method_parameters
            ),
            "saliency_noise_seeds": copy.deepcopy(self._saliency_noise_seeds),
            "saliency_integrity_manifest": copy.deepcopy(
                self._saliency_integrity_manifest
            ),
        }
        if requires_primary:
            payload["requires_primary"] = True
        write_json_npz_artifact(
            os.path.join(target_path, artifact_basename),
            artifact_type=EVALUATION_RECORD_ARTIFACT_TYPE,
            payload=payload,
            arrays=arrays,
            directory_identity=directory_identity,
        )

    @classmethod
    def load(
        cls,
        target_path: str,
        *,
        artifact_basename: str = "eval",
        expected_producer_identity: SaliencyProducerIdentity | None = None,
        directory_identity: StableDirectoryIdentity | None = None,
    ) -> EvalRecord | None:
        """Load an evaluation record from the safe JSON/NPZ artifact store.

        Args:
            target_path: Directory path containing the ``'eval'`` file.

        Returns:
            An :class:`EvalRecord` instance, or ``None`` if the file does not
            exist or cannot be loaded.

        """
        if artifact_basename not in EVAL_ARTIFACT_BASENAMES:
            raise ValueError("Unsupported evaluation artifact basename")
        path = os.path.join(target_path, artifact_basename)
        try:
            with (
                nullcontext(directory_identity)
                if directory_identity is not None
                else retain_directory_identity(target_path)
            ) as identity:
                payload, arrays = read_json_npz_artifact(
                    path,
                    expected_artifact_type=EVALUATION_RECORD_ARTIFACT_TYPE,
                    directory_identity=identity,
                )
                # Legacy and independently exported split files stand alone.
                if payload.get("requires_primary") and not identity.regular_file_exists(
                    os.path.join(target_path, "eval")
                ):
                    return None
            label, output, stores = _decode_eval_artifact(payload, arrays)

            def metadata(key: str) -> dict[str, object] | None:
                value = payload.get(key)
                return value if type(value) is dict else None

            record = cls(
                label=label,
                output=output,
                gradient=stores["gradient"],
                gradient_input=stores["gradient_input"],
                smoothgrad=stores["smoothgrad"],
                smoothgrad_sq=stores["smoothgrad_sq"],
                vargrad=stores["vargrad"],
                evaluation_split=str(payload.get("evaluation_split", "unknown")),
                saliency_method_parameters=metadata("saliency_method_parameters"),
                saliency_noise_seeds=metadata("saliency_noise_seeds"),
                saliency_integrity_manifest=metadata("saliency_integrity_manifest"),
                _from_artifact=True,
            )
            record._restore_saliency(payload, expected_producer_identity)
        except FileNotFoundError:
            return None
        except (FilesystemIdentityError, UnsupportedArtifactError):
            raise
        except Exception as e:
            logger.error("Failed to load EvalRecord: %s", e, exc_info=True)
            return None
        return record

    def _restore_saliency(
        self, payload: dict[str, object], expected: SaliencyProducerIdentity | None
    ) -> None:
        """Keep metrics readable when saliency is stale or cannot be authenticated."""
        raw_version = payload.get("artifact_schema_version")
        version = raw_version if type(raw_version) is int else 0
        raw_context = payload.get("saliency_context")
        has_data = self.has_saliency_data()
        if raw_context is None:
            if has_data:
                self._saliency_context_missing = True
                self.mark_saliency_integrity_incompatible(
                    SaliencyArtifactIntegrityError(
                        SaliencyIntegrityReason.PRODUCER_MISMATCH,
                        "This legacy saliency artifact does not contain "
                        "producer identity context.",
                    )
                )
            return
        try:
            context = SaliencyArtifactContext.from_payload(raw_context)
        except SaliencyContextError as exc:
            message = str(exc)
            if version < EVAL_ARTIFACT_SCHEMA_VERSION:
                message = (
                    f"This legacy saliency identity schema is unsupported: {message}"
                )
            if has_data:
                self.mark_saliency_integrity_incompatible(
                    SaliencyArtifactIntegrityError(
                        SaliencyIntegrityReason.PRODUCER_MISMATCH, message
                    )
                )
            else:
                self.mark_saliency_context_incompatible(message)
            return

        self.saliency_context = context
        if not has_data:
            return
        try:
            self._verify_loaded_saliency(payload, version, context, expected)
        except SaliencyArtifactIntegrityError as exc:
            self.mark_saliency_integrity_incompatible(exc)
        except SaliencyContextError as exc:
            self.mark_saliency_integrity_incompatible(
                SaliencyArtifactIntegrityError(
                    SaliencyIntegrityReason.MALFORMED_MANIFEST, str(exc)
                )
            )
        else:
            self._freeze_verified_saliency_result()

    def _verify_loaded_saliency(
        self,
        payload: dict[str, object],
        version: int,
        context: SaliencyArtifactContext,
        expected: SaliencyProducerIdentity | None,
    ) -> None:
        """Check raw fields before accepting constructor defaults for rendering."""
        if version != EVAL_ARTIFACT_SCHEMA_VERSION:
            raise SaliencyArtifactIntegrityError(
                SaliencyIntegrityReason.UNSUPPORTED_SCHEMA,
                "This legacy saliency artifact schema version "
                f"{version} does not contain the required payload integrity manifest.",
            )
        verify_saliency_artifact_manifest(
            payload.get("saliency_integrity_manifest"),
            self._saliency_stores(),
            context=context,
            method_parameters=payload.get("saliency_method_parameters", {}),
            noise_seeds=payload.get("saliency_noise_seeds", {}),
        )
        if expected is not None:
            differences = context.producer_identity.mismatch_details(expected)
            if differences:
                raise SaliencyArtifactIntegrityError(
                    SaliencyIntegrityReason.PRODUCER_MISMATCH,
                    "Saliency artifact does not match the current "
                    f"{', '.join(differences)}.",
                )

    def get_acc(self) -> float:
        """Compute the classification accuracy.

        Returns:
            Accuracy as a float between 0 and 1.

        """
        if len(self.label) == 0:
            return 0.0
        return sum(self.output.argmax(axis=1) == self.label) / len(self.label)

    def get_per_class_metrics(self) -> dict:
        """Compute per-class and macro metrics for this record's saved predictions."""
        return per_class_metrics(self.output, self.label)
