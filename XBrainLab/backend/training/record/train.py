"""Training record module for per-epoch statistics and checkpoints."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from contextlib import nullcontext
from copy import deepcopy
from typing import TYPE_CHECKING, Any, NamedTuple

import numpy as np
import torch

from ...dataset.dataset import Dataset
from ...evaluation.results import EVALUATION_SPLITS
from ...splitting.config import DataSplittingConfig
from ...utils import get_random_state, set_random_state
from ...utils.filesystem_identity import (
    ContainedOutputDirectory,
    FilesystemIdentityError,
    StableDirectoryIdentity,
    create_contained_output_directory,
    filesystem_safe_identity,
    retain_directory_identity,
)
from ...utils.logger import logger
from ..option import (
    ClassWeightMode,
    TrainingEvaluation,
    TrainingOption,
    class_weighting_request,
)
from ._training_metadata import (
    _disabled_early_stopping,
    _EarlyStopping,
    _normalize_model_identity,
    _off_class_weighting,
    _validate_loaded_model_identity,
    decode_training_options,
)
from .artifact_store import (
    TRAINING_RECORD_ARTIFACT_TYPE,
    ArtifactStoreError,
    UnsupportedArtifactError,
    read_json_npz_artifact,
    save_model_state_dict,
    write_json_npz_artifact,
)
from .eval import EvalRecord
from .key import RecordKey, TrainRecordKey

if TYPE_CHECKING:
    from ..state_tracker import TrainingStateTracker

TRAIN_RECORD_SCHEMA_VERSION = 3
_VALIDATION_METRICS = {
    TrainingEvaluation.VAL_LOSS: RecordKey.LOSS,
    TrainingEvaluation.VAL_ACC: RecordKey.ACC,
    TrainingEvaluation.VAL_AUC: RecordKey.AUC,
}
_History = dict[str, list[float | None]]


def validation_metric(strategy: TrainingEvaluation) -> str | None:
    """Identify the validation series used for stopping and checkpoint selection."""
    return _VALIDATION_METRICS.get(strategy)


class _TrainingStats(NamedTuple):
    train: _History
    val: _History
    test: _History
    best_record: dict[str, Any]
    seed: int
    epoch: int
    model_identity: dict[str, str] | None
    class_weighting: dict[str, object]
    early_stopping: _EarlyStopping


def _serialize_history(
    history: dict[str, list[float | None]],
    *,
    prefix: str,
    arrays: dict[str, object],
) -> list[dict[str, str]]:
    serialized: list[dict[str, str]] = []
    for index, (metric, series) in enumerate(history.items()):
        if not isinstance(metric, str):
            raise ArtifactStoreError(f"{prefix} metric names must be strings.")
        values = np.empty(len(series), dtype=np.float64)
        present = np.zeros(len(series), dtype=np.bool_)
        for value_index, value in enumerate(series):
            if value is None:
                values[value_index] = 0.0
                continue
            try:
                values[value_index] = float(value)
            except (TypeError, ValueError) as exc:
                raise ArtifactStoreError(
                    f"{prefix}.{metric}[{value_index}] must be numeric or null."
                ) from exc
            present[value_index] = True
        values_name = f"{prefix}.{index}.values"
        present_name = f"{prefix}.{index}.present"
        arrays[values_name] = values
        arrays[present_name] = present
        serialized.append(
            {
                "metric": metric,
                "values_array": values_name,
                "present_array": present_name,
            }
        )
    return serialized


def _deserialize_history(
    payload: object,
    *,
    prefix: str,
    arrays: dict[str, np.ndarray],
    consumed_arrays: set[str],
) -> dict[str, list[float | None]]:
    if not isinstance(payload, list):
        raise ArtifactStoreError(f"{prefix} history index is malformed.")
    history: dict[str, list[float | None]] = {}
    for entry in payload:
        if type(entry) is not dict or set(entry) != {
            "metric",
            "values_array",
            "present_array",
        }:
            raise ArtifactStoreError(f"{prefix} history index is malformed.")
        metric = entry["metric"]
        values_name = entry["values_array"]
        present_name = entry["present_array"]
        if (
            not isinstance(metric, str)
            or metric in history
            or not isinstance(values_name, str)
            or not isinstance(present_name, str)
            or values_name not in arrays
            or present_name not in arrays
            or values_name in consumed_arrays
            or present_name in consumed_arrays
        ):
            raise ArtifactStoreError(f"{prefix} history index is malformed.")
        values = arrays[values_name]
        present = arrays[present_name]
        if (
            values.ndim != 1
            or present.ndim != 1
            or values.shape != present.shape
            or present.dtype != np.bool_
        ):
            raise ArtifactStoreError(f"{prefix}.{metric} arrays are malformed.")
        history[metric] = [
            float(value) if is_present else None
            for value, is_present in zip(values, present, strict=True)
        ]
        consumed_arrays.update({values_name, present_name})
    return history


def _decode_training_artifact(
    data: dict[str, object],
    arrays: dict[str, np.ndarray],
    *,
    best_record_keys: set[str],
) -> _TrainingStats:
    record_schema_version = data.get("record_schema_version")
    if type(record_schema_version) is not int or record_schema_version not in {
        1,
        2,
        TRAIN_RECORD_SCHEMA_VERSION,
    }:
        raise UnsupportedArtifactError(
            "Unsupported training record schema version "
            f"{record_schema_version!r}. Start a new training run; unsafe "
            "migration is not supported."
        )
    consumed_arrays: set[str] = set()
    train, val, test = (
        _deserialize_history(
            data.get(prefix),
            prefix=prefix,
            arrays=arrays,
            consumed_arrays=consumed_arrays,
        )
        for prefix in ("train", "val", "test")
    )
    if consumed_arrays != set(arrays):
        raise ArtifactStoreError(
            "Training record contains unreferenced numeric arrays."
        )
    if set(train) != set(TrainRecordKey()):
        raise ArtifactStoreError("Training record metric coverage is incomplete.")
    if set(val) != set(RecordKey()) or set(test) != set(RecordKey()):
        raise ArtifactStoreError("Validation record metric coverage is incomplete.")
    loaded_best = data.get("best_record")
    if type(loaded_best) is not dict or set(loaded_best) != best_record_keys:
        raise ArtifactStoreError("Training best-record metadata is malformed.")
    seed = data.get("seed")
    epoch = data.get("epoch")
    if (
        isinstance(seed, bool)
        or not isinstance(seed, int)
        or isinstance(epoch, bool)
        or not isinstance(epoch, int)
        or epoch < 0
        or epoch != len(train[RecordKey.LOSS])
    ):
        raise ArtifactStoreError("Training record scalar metadata is malformed.")
    normalized_best: dict[str, Any] = {}
    for key, loaded_value in loaded_best.items():
        normalized_value = (
            None
            if (
                not key.endswith("_epoch")
                and isinstance(loaded_value, (int, float))
                and loaded_value in {-1, torch.inf}
            )
            else loaded_value
        )
        normalized_best[key] = normalized_value
    try:
        model_identity = _normalize_model_identity(data.get("model_identity"))
    except ArtifactStoreError as exc:
        raise UnsupportedArtifactError(
            "Training artifact model identity is malformed. Start a new training run."
        ) from exc
    class_weighting, early_stopping = decode_training_options(
        data, record_schema_version
    )
    return _TrainingStats(
        train,
        val,
        test,
        normalized_best,
        seed,
        epoch,
        model_identity,
        class_weighting,
        early_stopping,
    )


class TrainRecord:
    """Class for recording statistics during training

    Attributes:
        repeat: int
            Index of the repeat
        dataset: :class:`XBrainLab.backend.dataset.dataset.Dataset`
            Dataset used for training
        model: :class:`torch.nn.Module`
            Model used for training
        option: :class:`XBrainLab.backend.training.option.TrainingOption`
            Training option
        seed: int
            Random seed
        optim: :class:`torch.optim.Optimizer`
            Optimizer used for training
        criterion: :class:`torch.nn.Module`
            Criterion used for training
        eval_record: :class:`EvalRecord` | None
            Evaluation record, set after training is finished
        best_val_loss_model: :class:`torch.nn.Module` | None
            Model with best validation loss, set during training
        best_val_accuracy_model: :class:`torch.nn.Module` | None
            Model with best validation accuracy, set during training
        best_val_auc_model: :class:`torch.nn.Module` | None
            Model with best validation auc, set during training
        train: dict
            Stores the statistics of each epoch, including loss, accuracy, auc,
            time used and learning rate
        val: dict
            Stores the statistics of each epoch, including loss, auc and accuracy
        best_record: dict
            Stores validation metrics used for checkpoint selection and their epochs.
        epoch: int
            Current epoch
        target_path: str
            Path to save the record
        random_state: tuple
            Random state for reproducibility

    """

    def __init__(
        self,
        repeat: int,
        dataset: Dataset,
        model: torch.nn.Module,
        option: TrainingOption,
        seed: int,
        plan_id: str | None = None,
        model_identity: dict[str, str] | None = None,
        class_weighting_resolution: dict[str, object] | None = None,
        class_weighting_requested: dict[str, object] | None = None,
    ):
        """Initialize a training record.

        Sets up the model, optimizer, criterion, record dictionaries, and
        a new exclusive output directory. Existing runs are never resumed
        implicitly.

        Args:
            repeat: Zero-based index of the training repetition.
            dataset: The dataset used for training.
            model: The PyTorch model to train.
            option: Training configuration options.
            seed: Random seed for reproducibility.
            plan_id: Optional unique identifier (timestamp) for the training plan,
                used to construct the output path.

        """
        self.repeat = repeat
        self.dataset = dataset
        self.option = option
        self.seed = seed
        self.plan_id = plan_id
        self.model_identity = _normalize_model_identity(model_identity)
        self.model = model
        self.optim = self.option.get_optim(model)
        requested = class_weighting_requested or class_weighting_request(self.option)
        resolved = class_weighting_resolution or _off_class_weighting()["resolved"]
        self._set_class_weighting(
            {
                "requested": requested,
                "resolved": resolved,
            }
        )
        self._state_tracker: TrainingStateTracker | None = None
        self.eval_record: EvalRecord | None = None
        self.evaluation_records: dict[str, EvalRecord] = {}
        for key in RecordKey():
            setattr(self, "best_val_" + key + "_model", None)
        self.train: dict[str, list[float | None]] = {i: [] for i in TrainRecordKey()}
        self.val: dict[str, list[float | None]] = {i: [] for i in RecordKey()}
        # Private compatibility data used only to render records from older releases.
        self._legacy_test_history: dict[str, list[float | None]] = {
            i: [] for i in RecordKey()
        }
        self.best_record: dict[str, Any] = {}
        for key in RecordKey():
            self.best_record[f"best_val_{key}"] = None
            self.best_record[f"best_val_{key}_epoch"] = None
        self.early_stopping: _EarlyStopping = {
            **_disabled_early_stopping(),
            "enabled": getattr(self.option, "early_stopping_enabled", False),
            "patience": getattr(self.option, "early_stopping_patience", 3),
            "min_delta": getattr(self.option, "early_stopping_min_delta", 0.0),
        }

        self.epoch = 0
        self.target_path: str | None = None
        self._artifact_io_path: str | None = None
        self._output_directory: ContainedOutputDirectory | None = None
        self.init_dir()
        self.random_state = get_random_state(include_cuda=not self.option.use_cpu)
        self.start_timestamp: float | None = None
        self.end_timestamp: float | None = None

    def bind_state_tracker(self, tracker: TrainingStateTracker) -> None:
        """Bind record mutations to the owning trainer's state token."""
        self._state_tracker = tracker

    def _state_mutation(self):
        """Return the shared mutation context when attached to a trainer."""
        tracker = self._state_tracker
        return tracker.mutation() if tracker is not None else nullcontext()

    def _set_class_weighting(self, class_weighting: dict[str, object]) -> None:
        """Replace record-local weighting evidence and its matching criterion."""
        requested = class_weighting.get("requested")
        resolved = class_weighting.get("resolved")
        if not isinstance(requested, dict) or not isinstance(resolved, dict):
            raise ValueError("Training class-weighting metadata is malformed.")
        weights = None
        if requested.get("mode") != ClassWeightMode.OFF.value:
            values = resolved.get("weights")
            if not isinstance(values, list):
                raise ValueError("Training class-weighting metadata is malformed.")
            weights = torch.tensor(values, dtype=torch.float32)  # pyright: ignore[reportPrivateImportUsage]
        criterion = torch.nn.CrossEntropyLoss(weight=weights)
        self.class_weighting_resolution: dict[str, object] = deepcopy(resolved)
        self.class_weighting: dict[str, object] = {
            "requested": deepcopy(requested),
            "resolved": self.class_weighting_resolution,
        }
        self.criterion = criterion

    def init_dir(self) -> None:
        """Initialize the output directory for saving checkpoints and records.

        Creates the directory tree:
        ``output_dir / dataset_filesystem_identity / model_planid / repeat``.
        """
        display_name = self.dataset.get_name()
        record_name = filesystem_safe_identity(
            display_name,
            field="dataset display metadata",
        )
        repeat_name = self.get_name()

        model_name = self.model.__class__.__name__
        unique_id = f"{model_name}_{self.plan_id}" if self.plan_id else model_name

        output_directory = create_contained_output_directory(
            self.option.get_output_dir(),
            record_name,
            unique_id,
            repeat_name,
            exclusive=True,
            legacy_components=(display_name,),
        )
        previous_directory = self._output_directory
        self._output_directory = output_directory
        self.target_path = str(output_directory.path)
        self._artifact_io_path = str(output_directory.io_path)
        if previous_directory is not None:
            previous_directory.close()

    def resume(self) -> None:
        """Restore global RNG state for a holder-approved local transition.

        ``TrainingPlanHolder`` permits this only for an untouched repeat, which
        it immediately reseeds, or completed in-memory training entering
        evaluation. DataLoader generator state is excluded, so partial stochastic
        training cannot resume reproducibly through this method.
        """
        with self._state_mutation():
            set_random_state(self.random_state)
            if self.start_timestamp is None:
                self.start_timestamp = time.time()
            self.end_timestamp = None

    def _retain_artifact_identity(
        self,
        target_path: str,
    ) -> StableDirectoryIdentity:
        """Bind one persistence operation to the admitted output directory."""
        output_directory = self._output_directory
        if output_directory is not None:
            return output_directory.retain_identity()
        return retain_directory_identity(target_path)

    def pause(self) -> None:
        """Capture process-local global RNG state and an end timestamp.

        This is not a resumable checkpoint because DataLoader generator state is
        not captured.
        """
        with self._state_mutation():
            self.random_state = get_random_state(include_cuda=not self.option.use_cpu)
            self.end_timestamp = time.time()

    def get_name(self) -> str:
        """Return the display name of this record.

        Returns:
            A string formatted as ``'Repeat-{index}'``.

        """
        return f"Repeat-{self.repeat}"

    def get_epoch(self) -> int:
        """Return the current epoch number.

        Returns:
            The number of epochs completed so far.

        """
        return self.epoch

    def get_training_model(self, device: str) -> torch.nn.Module:
        """Return the model moved to the specified device for training.

        Args:
            device: PyTorch device string (e.g., ``'cpu'`` or ``'cuda:0'``).

        Returns:
            The model on the target device.

        """
        self.model = self.model.to(device)
        self.criterion = self.criterion.to(device)
        return self.model

    def is_finished(self) -> bool:
        """Check whether training and evaluation are both complete.

        Returns:
            ``True`` if the current epoch meets or exceeds the target and
            an evaluation record exists.

        """
        return (
            self.get_epoch() >= self.option.epoch
            or bool(getattr(self, "early_stopping", {}).get("stopped_early", False))
        ) and self.eval_record is not None

    def _append_record(self, val: Any, arr: list) -> None:
        """Append one value while the caller owns the mutation interval."""
        if len(arr) > self.epoch:
            arr[self.epoch] = val
            return
        while len(arr) < self.epoch:
            arr.append(None)
        arr.append(val)

    def update_validation(self, result: dict[str, float | None]) -> None:
        """Capture the model once per epoch, even when several metrics improve."""
        with self._state_mutation():
            snapshot = None
            for key, value in result.items():
                self._append_record(value, self.val[key])
                if value is None:
                    continue
                best_key = f"best_val_{key}"
                previous = self.best_record[best_key]
                if previous is not None and not (
                    value <= previous if key == RecordKey.LOSS else value >= previous
                ):
                    continue
                if snapshot is None:
                    snapshot = {
                        name: tensor.to(device="cpu", copy=True)
                        for name, tensor in self.model.state_dict().items()
                    }
                    weights = snapshot
                else:
                    # Each publicly writable checkpoint must remain independent.
                    weights = {
                        name: tensor.clone() for name, tensor in snapshot.items()
                    }
                self.best_record[best_key] = value
                self.best_record[f"{best_key}_epoch"] = self.get_epoch()
                setattr(self, f"{best_key}_model", weights)

    def selected_evaluation_state(self) -> dict | None:
        """Use the selected checkpoint for both metrics and attribution."""
        if self.option.evaluation_option == TrainingEvaluation.LAST_EPOCH:
            return self.model.state_dict()
        metric = validation_metric(self.option.evaluation_option)
        if metric is None:
            raise NotImplementedError
        return getattr(self, f"best_val_{metric}_model")

    def observe_early_stopping(self) -> bool:
        """Update this repeat's stopping state from its latest validation value."""
        stopping = self.early_stopping
        if not stopping["enabled"]:
            return False
        metric = validation_metric(self.option.evaluation_option)
        if metric is None or not self.val[metric]:
            return False
        value = self.val[metric][-1]
        if value is None:
            return False
        best = stopping["best_value"]
        min_delta = stopping["min_delta"]
        improves = best is None or (
            value < best - min_delta
            if metric == RecordKey.LOSS
            else value > best + min_delta
        )
        with self._state_mutation():
            if improves:
                stopping["best_value"] = float(value)
                stopping["best_epoch"] = self.get_epoch()
                stopping["consecutive_non_improvements"] = 0
                return False
            stopping["consecutive_non_improvements"] += 1
            if stopping["consecutive_non_improvements"] < stopping["patience"]:
                return False
            stopping["stopped_early"] = True
            stopping["stop_epoch"] = self.get_epoch()
            return True

    def update_train(self, test_result: dict[str, float | None]) -> None:
        """Append training statistics for the current epoch.

        Args:
            test_result: Dictionary of training metrics (loss, accuracy, AUC).

        """
        self._append_training_metrics(test_result)

    def _append_training_metrics(self, metrics: Mapping[str, float | None]) -> None:
        with self._state_mutation():
            for key, value in metrics.items():
                self._append_record(value, self.train[key])

    def update_statistic(self, statistic: dict[str, float]) -> None:
        """Record training time and learning rate alongside other epoch metrics."""
        self._append_training_metrics(statistic)

    def step(self) -> None:
        """Advance the epoch counter by one."""
        with self._state_mutation():
            self.epoch += 1

    def _replace_saliency_evaluation_record(self, eval_record: EvalRecord) -> None:
        """Store saliency on its source split without changing primary metrics."""
        split = self._evaluation_split(getattr(eval_record, "evaluation_split", None))
        evaluation_records = self._evaluation_record_store()
        if split not in EVALUATION_SPLITS:
            self.eval_record = eval_record
            return
        primary_split = self._evaluation_split(
            getattr(self.eval_record, "evaluation_split", None)
        )
        evaluation_records[split] = eval_record
        if primary_split == split:
            self.eval_record = eval_record

    def _evaluation_record_store(self) -> dict[str, EvalRecord]:
        """Return the split record store, initializing legacy instances lazily."""
        evaluation_records = getattr(self, "evaluation_records", None)
        if not isinstance(evaluation_records, dict):
            evaluation_records = {}
            self.evaluation_records = evaluation_records
        return evaluation_records

    def set_evaluation_records(
        self,
        records: dict[str, EvalRecord],
        *,
        primary_split: str,
    ) -> None:
        """Publish split-specific predictions and the primary held-out record."""
        normalized_primary = self._evaluation_split(primary_split)
        normalized = {}
        for key, record in records.items():
            if record is None:
                continue
            split = self._evaluation_split(key)
            if split not in EVALUATION_SPLITS:
                raise ValueError("Unsupported evaluation split")
            if split in normalized or self._conflicting_split(split, record):
                raise ValueError(f"Conflicting evaluation split for {split}")
            normalized[split] = record
        if normalized_primary not in normalized:
            raise ValueError("Primary evaluation split is missing")
        with self._state_mutation():
            self.evaluation_records = normalized
            self.eval_record = normalized[normalized_primary]

    def complete_evaluation(
        self,
        records: dict[str, EvalRecord],
        *,
        primary_split: str,
    ) -> None:
        """Publish completion only after exporting its final artifacts.

        Failed export restores the previous in-memory record identities. Disk
        export remains a sequence of files, not a crash-atomic transaction.
        """
        with self._state_mutation():
            # Each repeat completes once. Re-exporting that same checkpoint
            # (e.g. after adding saliency) does not replace the prediction set.
            path = self._artifact_io_path
            if path:
                with self._retain_artifact_identity(path) as identity:
                    if identity.regular_file_exists(os.path.join(path, "eval")):
                        raise ValueError("Evaluation already published for this repeat")
            previous_primary = self.eval_record
            previous_records = self.evaluation_records
            try:
                self.set_evaluation_records(records, primary_split=primary_split)
                self.export_checkpoint()
            except BaseException:
                self.eval_record = previous_primary
                self.evaluation_records = previous_records
                raise

    def export_checkpoint(self) -> None:
        """Save the current training state, best models, and evaluation record to disk.

        Exports the model state dict, record statistics, best model state dicts,
        and the evaluation record (if available) to :attr:`target_path`.
        """
        epoch = len(self.train[RecordKey.LOSS])

        target_path = self._artifact_io_path
        if not target_path:
            return
        sidecars = {
            split: record
            for split, record in self.evaluation_records.items()
            if record is not self.eval_record
        }
        with self._retain_artifact_identity(target_path) as identity:
            # Publishing the primary would expose every surviving sidecar,
            # including an earlier attempt's predictions for the new primary.
            if self.eval_record is not None:
                for split in EVALUATION_SPLITS:
                    if split not in sidecars and identity.regular_file_exists(
                        os.path.join(target_path, f"eval-{split}")
                    ):
                        raise ValueError(
                            f"Retry would reuse unpublished {split} predictions"
                        )
            for key in RecordKey():
                full_key = f"best_val_{key}_model"
                model = getattr(self, full_key)
                if model:
                    save_model_state_dict(
                        model,
                        os.path.join(target_path, full_key),
                        directory_identity=identity,
                    )

            fname = f"Epoch-{epoch}-model"
            save_model_state_dict(
                self.model.state_dict(),
                os.path.join(target_path, fname),
                directory_identity=identity,
            )
            arrays: dict[str, object] = {}
            payload = {
                "record_schema_version": TRAIN_RECORD_SCHEMA_VERSION,
                "epoch": epoch,
                **{
                    prefix: _serialize_history(history, prefix=prefix, arrays=arrays)
                    for prefix, history in (
                        ("train", self.train),
                        ("val", self.val),
                        ("test", self._legacy_test_history),
                    )
                },
                "best_record": self.best_record,
                "seed": self.seed,
                "class_weighting": deepcopy(self.class_weighting),
                "early_stopping": deepcopy(self.early_stopping),
            }
            split_config = getattr(self.dataset, "config", None)
            if isinstance(split_config, DataSplittingConfig):
                payload["split_seed"] = split_config.seed
            if self.model_identity is not None:
                payload["model_identity"] = dict(self.model_identity)
            write_json_npz_artifact(
                os.path.join(target_path, "record"),
                artifact_type=TRAINING_RECORD_ARTIFACT_TYPE,
                payload=payload,
                arrays=arrays,
                directory_identity=identity,
            )

            # A periodic checkpoint can already contain the final epoch.
            # Publish its primary predictions last so a partial export cannot
            # turn that checkpoint into a completed run on reload.
            for split, eval_record in sidecars.items():
                eval_record.export(
                    target_path,
                    artifact_basename=f"eval-{split}",
                    requires_primary=True,
                    directory_identity=identity,
                )
            if self.eval_record:
                self.eval_record.export(
                    target_path,
                    directory_identity=identity,
                )

    def load(self) -> None:
        """Load a previously saved training record from disk.

        Restores training statistics, best records, seed, and evaluation record
        only from the already-bound secure artifact directory. Model, optimizer,
        global RNG, and DataLoader generator continuation state are not persisted
        together, so a partial record cannot resume stochastic training.
        """
        with self._state_mutation():
            target_path = self._artifact_io_path
            if not target_path:
                return
            try:
                identity = self._retain_artifact_identity(target_path)
            except FileNotFoundError:
                return
            with identity:
                record_path = os.path.join(target_path, "record")
                stats = None
                if identity.regular_file_exists(record_path):
                    try:
                        data, arrays = read_json_npz_artifact(
                            record_path,
                            expected_artifact_type=TRAINING_RECORD_ARTIFACT_TYPE,
                            directory_identity=identity,
                        )
                        stats = _decode_training_artifact(
                            data, arrays, best_record_keys=set(self.best_record)
                        )
                        _validate_loaded_model_identity(
                            stats.model_identity, self.model_identity
                        )
                    except (FilesystemIdentityError, UnsupportedArtifactError):
                        raise
                    except Exception as e:
                        logger.error(
                            "Failed to load TrainRecord stats: %s",
                            e,
                            exc_info=True,
                        )
                        return

                evaluations = self._read_evaluations(target_path, identity)
                if evaluations is None:
                    return

            # Publish only after every present file and the retained directory pass.
            if stats is not None:
                self._set_class_weighting(stats.class_weighting)
                self.best_record.update(stats.best_record)
                self.train = stats.train
                self.val = stats.val
                self._legacy_test_history = stats.test
                self.seed = stats.seed
                self.epoch = stats.epoch
                if stats.model_identity is not None:
                    self.model_identity = stats.model_identity
                self.early_stopping = stats.early_stopping
            self.eval_record, self.evaluation_records = evaluations

    def _read_evaluations(
        self, target_path: str, identity: StableDirectoryIdentity
    ) -> tuple[EvalRecord | None, dict[str, EvalRecord]] | None:
        """A missing sidecar is optional. A present but unreadable one aborts reload."""
        primary = None
        records: dict[str, EvalRecord] = {}
        for split in (None, *EVALUATION_SPLITS):
            basename = "eval" if split is None else f"eval-{split}"
            if not identity.regular_file_exists(os.path.join(target_path, basename)):
                if split is None:
                    # A checkpoint without primary predictions still owns its
                    # saved history. No split predictions are published yet.
                    return None, {}
                continue
            loaded = EvalRecord.load(
                target_path, artifact_basename=basename, directory_identity=identity
            )
            if loaded is None:
                return None
            declared = self._evaluation_split(loaded.evaluation_split)
            if split is None:
                primary = loaded
            elif self._conflicting_split(split, loaded):
                logger.error("Evaluation split does not match artifact %s", basename)
                return None
            key = split or declared
            if key in EVALUATION_SPLITS:
                records[key] = loaded
        return primary, records

    def get_eval_record(self) -> EvalRecord | None:
        """Return the evaluation record, or ``None`` if training is not complete.

        Returns:
            The :class:`EvalRecord` instance, or ``None``.

        """
        return self.eval_record

    def get_available_evaluation_splits(self) -> list[str]:
        """Return saved split names, with legacy primary-only fallback."""
        return sorted(
            split
            for split in EVALUATION_SPLITS
            if self.get_evaluation_record_for_split(split) is not None
        )

    def _conflicting_split(self, split: str, record: EvalRecord) -> bool:
        """Older artifacts may lack a declaration, but cannot contradict the key."""
        declared = self._evaluation_split(getattr(record, "evaluation_split", None))
        return declared in EVALUATION_SPLITS and declared != split

    def get_saved_evaluation_record(self, split: str) -> EvalRecord | None:
        """Return a matching saved sidecar record without primary fallback."""
        normalized_split = self._evaluation_split(split)
        if normalized_split not in EVALUATION_SPLITS:
            return None
        records = getattr(self, "evaluation_records", None)
        if not isinstance(records, Mapping):
            return None
        record = records.get(normalized_split)
        if getattr(record, "evaluation_split", None) != normalized_split:
            return None
        return record

    def get_evaluation_record_for_split(self, split: str) -> EvalRecord | None:
        """Return a saved split, or a primary record matching the request."""
        normalized_split = self._evaluation_split(split)
        if normalized_split not in EVALUATION_SPLITS:
            return None
        records = getattr(self, "evaluation_records", None)
        saved = records.get(normalized_split) if isinstance(records, Mapping) else None
        for record in (saved, self.get_eval_record()):
            if (
                self._evaluation_split(getattr(record, "evaluation_split", None))
                == normalized_split
            ):
                return record
        return None

    def get_saliency_eval_record(self) -> EvalRecord | None:
        """Return the split record containing saliency without changing metrics."""
        records = self._evaluation_record_store()
        if self.eval_record is not None and self.eval_record.has_saliency_data():
            return self.eval_record
        for split in ("test", "validation", "training"):
            candidate = records.get(split)
            if (
                candidate is not None
                and candidate is not self.eval_record
                and candidate.has_saliency_data()
            ):
                return candidate
        return self.eval_record

    @staticmethod
    def _evaluation_split(value: object) -> str:
        """Normalize a persisted evaluation split without admitting unknown values."""
        return str(value or "unknown").strip().casefold()
