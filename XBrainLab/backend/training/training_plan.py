"""Training plan management, including data loading, training loops, and evaluation."""

from __future__ import annotations

import datetime
import os
import threading
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from enum import Enum
from typing import TYPE_CHECKING
from uuid import uuid4

import numpy as np
import torch
import torch.utils.data as torch_data

from XBrainLab.backend.utils.cuda_errors import (
    is_cuda_oom_error,
    release_cuda_cache,
)
from XBrainLab.backend.utils.logger import logger

from ..dataset.dataset import Dataset
from ..evaluation.results import EVALUATION_SPLITS
from ..exceptions import StaleSaliencyUpdateError
from ..saliency.provenance import (
    SaliencyContextError,
    SaliencyProducerIdentity,
    fingerprint_saliency_epoch_data,
    fingerprint_saliency_model_state,
    fingerprint_saliency_split_mask,
)
from ..utils import set_seed, validate_type
from .evaluator import Evaluator
from .model_holder import ModelHolder
from .option import (
    TrainingOption,
    _is_training_seed,
    fold_class_weighting,
)
from .record import EvalRecord, TrainRecord
from .saliency_update import PreparedSaliencyUpdate, SaliencySource, SaliencyUpdatePlan

if TYPE_CHECKING:
    from .state_tracker import TrainingStateTracker


class SharedMemoryDataset(torch_data.Dataset):
    """Index shared CPU arrays. Only the runner transfers full batches to GPU."""

    def __init__(self, data: np.ndarray, labels: np.ndarray, indices: np.ndarray):
        self.data = data
        self.labels = labels
        self.indices = indices

    def __len__(self):
        return len(self.indices)

    def __getitem__(self, idx):
        real_idx = self.indices[idx]
        x = torch.from_numpy(self.data[real_idx]).float()  # pyright: ignore[reportPrivateImportUsage]
        y = torch.tensor(self.labels[real_idx]).long()  # pyright: ignore[reportPrivateImportUsage]
        return x, y


def to_holder(
    data: np.ndarray,
    labels: np.ndarray,
    indices: np.ndarray,
    dev: str,
    bs: int,
    shuffle: bool = False,
    *,
    seed: int,
) -> torch_data.DataLoader | None:
    """Convert data arrays into a PyTorch DataLoader using shared memory.

    Args:
        data: Full data array of shape ``(N, ...)``.
        labels: Full label array of shape ``(N,)``.
        indices: Integer array of sample indices for this split.
        dev: Target PyTorch device string.
        bs: Batch size.
        shuffle: Whether to shuffle the data. Defaults to ``False``.
        seed: Effective repeat seed used by this loader's RNG.

    Returns:
        A :class:`torch.utils.data.DataLoader` wrapping a
        :class:`SharedMemoryDataset`, or ``None`` if ``indices`` is empty.

    """
    if not _is_training_seed(seed):
        raise ValueError("DataLoader seed must be an unsigned 32-bit integer")
    if len(indices) == 0:
        return None

    # Use SharedMemoryDataset to avoid copying numpy arrays (saves RAM)
    # and to load to GPU on-the-fly (saves VRAM).
    dataset = SharedMemoryDataset(data, labels, indices)

    return torch_data.DataLoader(
        dataset,
        batch_size=bs,
        shuffle=shuffle,
        pin_memory=dev.startswith("cuda"),
        generator=torch.Generator().manual_seed(seed),  # pyright: ignore[reportPrivateImportUsage]
    )


def _read_model_args_for_identity(
    epoch_data: object,
    model_holder: ModelHolder,
) -> dict:
    """Return one isolated model input contract for artifact provenance."""
    getter = getattr(epoch_data, "get_model_args", None)
    value = getter() if callable(getter) else None
    if not isinstance(value, dict):
        raise SaliencyContextError(
            "EEG model input contract is unavailable for saliency provenance."
        )
    return model_holder.effective_model_args(value)


class Status(Enum):
    """Enumeration of training plan execution states.

    Attributes:
        DONE: Training has completed.
        PENDING: Training has not started yet.
        INIT: Initializing a specific training repeat.
        EVAL: Evaluating a specific training repeat.
        TRAIN: Training a specific repeat.

    """

    DONE = "Finished"
    PENDING = "Pending"
    INIT = "Initializing {}"
    EVAL = "Evaluating {}"
    TRAIN = "Training {}"
    CANCELLED = "Cancelled"


class FinalEvaluationUnavailableError(RuntimeError):
    """Raised when final metrics cannot be produced without substitution."""


class TrainingPlanHolder:
    """class for storing training plan

    Contains repetition of training plan,
        each training plan is a :class:`TrainRecord` object

    Attributes:
        model_holder: :class:`ModelHolder` object
            Model holder
        dataset: :class:`Dataset` object
            Dataset for the training plan
        option: :class:`TrainingOption` object
            Training option
        train_record_list: List[:class:`TrainRecord`]
            List of training record generated by the training plan,
                used for storing training result
        interrupt: bool
            Whether the training is interrupted
        error: str | None
            Error message
        status: str
            Training status

    """

    def __init__(
        self,
        model_holder: ModelHolder,
        dataset: Dataset,
        option: TrainingOption,
        saliency_params: dict | None,
        *,
        training_round_id: str | None = None,
    ):
        """Initialize the training plan holder.

        Creates :class:`TrainRecord` instances for each repetition. The option
        owns one concrete base seed, and every repeat derives
        ``base_seed + repeat_index``.

        Args:
            model_holder: Holder containing the model class and parameters.
            dataset: Dataset providing training, validation, and test splits.
            option: Training configuration options.
            saliency_params: Parameters for saliency computation methods.
                If ``None`` or empty, training performs metric evaluation only.
            training_round_id: Opaque identity shared by every fold plan created
                by one training-plan generation. Direct construction may omit it
                for compatibility; the product TrainingManager always supplies it.

        Raises:
            ValueError: If the dataset, option, or model holder is invalid,
                or if model creation fails due to incompatible parameters.

        """
        self.model_holder = model_holder
        self.dataset = dataset
        self.option = option

        if training_round_id is not None and (
            not isinstance(training_round_id, str) or not training_round_id.strip()
        ):
            raise ValueError("training_round_id must be a non-empty string")
        self.training_round_id = training_round_id

        self.saliency_params: dict = dict(saliency_params or {})

        self.check_data()
        if self.option.early_stopping_enabled and not np.any(self.dataset.val_mask):
            raise ValueError("Early stopping requires a validation split")
        requested, weighting = fold_class_weighting(self.option, self.dataset)

        # Human-readable time plus random identity prevents concurrent collisions.
        timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.plan_id = f"{timestamp}-{uuid4().hex[:12]}"

        self.train_record_list: list[TrainRecord] = []
        self._state_tracker: TrainingStateTracker | None = None
        self._interrupt = threading.Event()
        self.error: str | None = None
        self.status = Status.PENDING.value
        for i in range(self.option.repeat_num):
            seed = self.option.get_seed_for_repeat(i)
            self._apply_repeat_seed(seed)
            self.train_record_list.append(
                TrainRecord(
                    repeat=i,
                    dataset=self.dataset,
                    model=self._create_training_model(),
                    option=self.option,
                    seed=seed,
                    plan_id=self.plan_id,
                    model_identity=self.model_holder.catalog_identity,
                    class_weighting_resolution=weighting,
                    class_weighting_requested=requested,
                ),
            )

    def _create_training_model(self) -> torch.nn.Module:
        try:
            return self.model_holder.get_model(
                self.dataset.get_epoch_data().get_model_args()
            )
        except (RuntimeError, ValueError) as exc:
            if "Output size is too small" in str(
                exc
            ) or "Epoch duration is too short" in str(exc):
                name = self.model_holder.target_model.__name__
                raise ValueError(f"Failed to create model '{name}': {exc}") from exc
            raise

    @staticmethod
    def _apply_repeat_seed(seed: int) -> None:
        if not _is_training_seed(seed):
            raise RuntimeError("Configured repeat seed is not a valid 32-bit integer")
        applied = set_seed(seed=seed)
        if type(applied) is not int or applied != seed:
            raise RuntimeError(
                "Training seed application did not return the configured repeat seed"
            )

    def _record_seed(self, record: TrainRecord) -> int:
        """Both direct loader access and training require a verified repeat."""
        if not any(record is item for item in self.train_record_list):
            raise ValueError("Training record belongs to another training plan")
        seed = self.option.get_seed_for_repeat(record.repeat)
        if not _is_training_seed(seed):
            raise RuntimeError("Configured repeat seed is not a valid 32-bit integer")
        if type(record.seed) is not int or record.seed != seed:
            raise RuntimeError(
                "Training record seed does not match the configured repeat seed"
            )
        return seed

    def _prepare_repeat_for_training(self, train_record: TrainRecord) -> None:
        """Establish the only supported RNG state at a repeat training boundary."""
        seed = self._record_seed(train_record)
        fresh_repeat = (
            train_record.epoch == 0
            and train_record.start_timestamp is None
            and train_record.end_timestamp is None
        )
        process_local_evaluation_pause = (
            train_record.epoch >= self.option.epoch
            and train_record.start_timestamp is not None
            and train_record.end_timestamp is not None
        )
        if not fresh_repeat and not process_local_evaluation_pause:
            raise RuntimeError(
                "Partially completed training cannot be resumed reproducibly: "
                "model, optimizer, global RNG, and DataLoader generator continuation "
                "state are not persisted together. Start a fresh training plan "
                "instead."
            )

        train_record.resume()
        if fresh_repeat:
            self._apply_repeat_seed(seed)

    def bind_state_tracker(self, tracker: TrainingStateTracker) -> None:
        """Bind this holder and all records to one trainer mutation token."""
        self._state_tracker = tracker
        for record in self.train_record_list:
            record.bind_state_tracker(tracker)

    def _state_mutation(self):
        """Return the shared mutation context when attached to a trainer."""
        tracker = getattr(self, "_state_tracker", None)
        return tracker.mutation() if tracker is not None else nullcontext()

    def check_data(self) -> None:
        """Validate that the training plan has valid dataset, option, and model.

        Raises:
            ValueError: If any required component is ``None`` or invalid.
            TypeError: If components are not of the expected types.

        """
        if self.dataset is None:
            raise ValueError("dataset cannot be None")
        if not self.dataset.get_epoch_data():
            raise ValueError("No valid training setting is generated")
        if not self.option:
            raise ValueError("No valid training setting is generated")
        if not self.model_holder:
            raise ValueError("No valid model is selected")

        validate_type(self.model_holder, ModelHolder, "model_holder")
        validate_type(self.dataset, Dataset, "dataset")
        validate_type(self.option, TrainingOption, "option")
        self.option.validate()
        self._validate_finite_epoch_data()

    def _validate_finite_epoch_data(self) -> None:
        data = np.asarray(self.dataset.get_epoch_data().get_data())
        flat = data.reshape(-1)
        chunk_size = 1_048_576
        for start in range(0, flat.size, chunk_size):
            chunk = flat[start : start + chunk_size]
            invalid = np.flatnonzero(~np.isfinite(chunk))
            if invalid.size == 0:
                continue
            flat_index = start + int(invalid[0])
            location = np.unravel_index(flat_index, data.shape)
            if len(location) == 3:
                epoch, channel, sample = (int(value) for value in location)
                raise ValueError(
                    "Training dataset contains NaN or infinite values at "
                    f"epoch {epoch}, channel {channel}, sample {sample}. "
                    "Review channel selection and preprocessing before training."
                )
            raise ValueError(
                "Training dataset contains NaN or infinite values. Review "
                "channel selection and preprocessing before training."
            )

    # interact
    def train(self) -> None:
        """Execute the full training process for all repetitions.

        Iterates through each :class:`TrainRecord` and trains it. On completion,
        updates the status to ``DONE`` or ``PENDING``. On exception, stores the
        error message.
        """
        try:
            self._validate_finite_epoch_data()
            for i in range(self.option.repeat_num):
                if self._interrupt.is_set():
                    break
                train_record = self.train_record_list[i]
                with self._state_mutation():
                    self.status = Status.INIT.value.format(train_record.get_name())
                if train_record.is_finished():
                    continue
                self.train_one_repeat(train_record)
                train_record.pause()
            with self._state_mutation():
                if self.is_finished():
                    self.status = Status.DONE.value
                else:
                    self.status = Status.PENDING.value
        except Exception as e:
            logger.error("Training plan execution failed: %s", e, exc_info=True)
            with self._state_mutation():
                if is_cuda_oom_error(e):
                    self.error = (
                        "CUDA out of memory during training. The current "
                        "configuration is too large for the available GPU memory. "
                        "Try reducing batch size, input length, or model size."
                    )
                    self.status = "Failed: CUDA out of memory"
                else:
                    self.error = str(e)
                    self.status = Status.PENDING.value
        finally:
            # Ensure GPU models are moved back to CPU to prevent VRAM leaks
            for tr in self.train_record_list:
                self._safe_move_to_cpu(tr)
            release_cuda_cache(torch)

    @classmethod
    def _safe_move_to_cpu(cls, train_record):
        """Move archived model and optimizer state to CPU without losing history."""
        try:
            train_record.model.cpu()
            train_record.criterion.cpu()
            optimizer = getattr(train_record, "optim", None)
            if optimizer is not None:
                for state in optimizer.state.values():
                    for key, value in tuple(state.items()):
                        state[key] = cls._move_optimizer_value(value, "cpu")
        except Exception:
            logger.debug("Failed to move training resources to CPU", exc_info=True)

    @classmethod
    def _move_optimizer_value(cls, value, device: str):
        """Recursively move tensor-bearing optimizer state to one device."""
        if torch.is_tensor(value):
            return value.detach().to(device)
        if isinstance(value, dict):
            return {
                key: cls._move_optimizer_value(item, device)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [cls._move_optimizer_value(item, device) for item in value]
        if isinstance(value, tuple):
            return tuple(cls._move_optimizer_value(item, device) for item in value)
        return value

    @staticmethod
    def _restore_optimizer_state_for_model(
        optimizer: torch.optim.Optimizer,
    ) -> None:
        """Cast archived optimizer state back to its current model parameters."""
        if optimizer.state:
            optimizer.load_state_dict(optimizer.state_dict())

    def get_loader(
        self,
        train_record: TrainRecord,
    ) -> tuple[
        torch_data.DataLoader | None,
        torch_data.DataLoader | None,
        torch_data.DataLoader | None,
    ]:
        """Create repeat-seeded data loaders for all configured splits.

        Returns:
            A tuple of ``(train_loader, val_loader, test_loader)``. Any loader
            may be ``None`` if the corresponding split has no samples.

        """
        loaders = self._loaders_for_splits(train_record, EVALUATION_SPLITS)
        return loaders["training"], loaders["validation"], loaders["test"]

    def _loaders_for_splits(
        self, train_record: TrainRecord, splits: Sequence[str]
    ) -> dict[str, torch_data.DataLoader | None]:
        """Only allocate indices and a seeded loader for requested splits."""
        seed = self._record_seed(train_record)
        epochs = self.dataset.get_epoch_data()
        data, labels = epochs.get_data(), epochs.get_label_list()
        device = self.option.get_device()
        masks = {
            "training": self.dataset.train_mask,
            "validation": self.dataset.val_mask,
            "test": self.dataset.test_mask,
        }
        return {
            split: to_holder(
                data,
                labels,
                np.flatnonzero(masks[split]),
                device,
                self.option.bs,
                shuffle=split == "training",
                seed=seed,
            )
            for split in splits
        }

    def get_eval_pair(
        self,
        train_record: TrainRecord,
        val_loader: torch_data.DataLoader | None,
        test_loader: torch_data.DataLoader | None,
    ) -> tuple[torch.nn.Module, torch_data.DataLoader]:
        """Load the selected weights into a separate held-out evaluation model."""
        target_loader = test_loader if test_loader is not None else val_loader

        state = train_record.selected_evaluation_state()
        if state is None:
            raise FinalEvaluationUnavailableError(
                "Final evaluation unavailable: the selected validation "
                "checkpoint was not produced."
            )
        if target_loader is None:
            raise FinalEvaluationUnavailableError(
                "Final evaluation unavailable: no validation or test split "
                "is configured."
            )

        # Only create the model on GPU once we know we have a valid state_dict
        target_model = self.model_holder.get_model(
            self.dataset.get_epoch_data().get_model_args(),
        ).to(self.option.get_device())
        target_model.load_state_dict(state)
        target_model = target_model.eval()
        return target_model, target_loader

    def train_one_repeat(self, train_record: TrainRecord) -> None:
        """Train one repeat and evaluate all splits only after checkpoint selection."""
        if train_record.is_finished():
            return
        self._prepare_repeat_for_training(train_record)
        model = train_record.get_training_model(device=self.option.get_device())
        train_loader, val_loader, test_loader = self.get_loader(train_record)
        if self.option.epoch > 0 and not train_loader:
            raise ValueError("No Training Data")
        optimizer = train_record.optim
        if optimizer is None:
            raise RuntimeError("Training optimizer is unavailable")
        self._restore_optimizer_state_for_model(optimizer)
        criterion = train_record.criterion
        with self._state_mutation():
            self.status = Status.TRAIN.value.format(train_record.get_name())
        while train_record.epoch < self.option.epoch and not self._interrupt.is_set():
            if train_loader is None:
                raise ValueError("train_loader cannot be None during training loop")
            self.train_one_epoch(
                model,
                train_loader,
                val_loader,
                optimizer,
                criterion,
                train_record,
            )
            if self._interrupt.is_set() or train_record.observe_early_stopping():
                break

        if (
            train_record.epoch != self.option.epoch
            and not train_record.early_stopping["stopped_early"]
        ):
            train_record.export_checkpoint()
            return

        self._evaluate_repeat(train_record, train_loader, val_loader, test_loader)

    def _evaluate_repeat(
        self,
        train_record: TrainRecord,
        train_loader: torch_data.DataLoader | None,
        val_loader: torch_data.DataLoader | None,
        test_loader: torch_data.DataLoader | None,
    ) -> None:
        """Publish all predictions from the same held-out checkpoint."""
        with self._state_mutation():
            self.status = Status.EVAL.value.format(train_record.get_name())
        try:
            target, held_out = self.get_eval_pair(train_record, val_loader, test_loader)
        except FinalEvaluationUnavailableError:
            train_record.export_checkpoint()
            raise
        if held_out is test_loader and test_loader is not None:
            primary = "test"
        elif held_out is val_loader and val_loader is not None:
            primary = "validation"
        else:
            train_record.export_checkpoint()
            raise FinalEvaluationUnavailableError(
                "Final evaluation unavailable: the evaluation loader is not "
                "a validation or test split."
            )

        loaders = {
            "training": train_loader,
            "validation": val_loader,
            "test": test_loader,
        }
        predictions = {
            split: Evaluator.evaluate(target, loader, evaluation_split=split)
            for split, loader in loaders.items()
            if loader is not None and len(loader)
        }
        train_record.complete_evaluation(predictions, primary_split=primary)

    def train_one_epoch(
        self,
        model: torch.nn.Module,
        train_loader: torch_data.DataLoader,
        val_loader: torch_data.DataLoader | None,
        optimizer: torch.optim.Optimizer,
        criterion: torch.nn.Module,
        train_record: TrainRecord,
    ) -> None:
        """Use an independent unweighted criterion for validation."""
        from .epoch_runner import EpochRunner

        runner = EpochRunner(
            interrupt=self._interrupt,
            checkpoint_epoch=self.option.checkpoint_epoch,
        )
        runner.run(
            model,
            train_loader,
            val_loader,
            optimizer,
            criterion,
            train_record,
            validation_criterion=torch.nn.CrossEntropyLoss(),
        )

    @property
    def interrupt(self) -> bool:
        """Whether an interrupt has been requested (thread-safe)."""
        return self._interrupt.is_set()

    def set_interrupt(self) -> None:
        """Set the interrupt flag to stop training after the current batch."""
        with self._state_mutation():
            self._interrupt.set()

    def clear_interrupt(self) -> None:
        """Clear the interrupt flag and reset the error status."""
        with self._state_mutation():
            self.error = None
            self._interrupt.clear()

    def mark_cancelled(self) -> None:
        """Record terminal cancellation without making the holder retryable."""
        with self._state_mutation():
            self.status = Status.CANCELLED.value

    # getter
    def get_name(self) -> str:
        """Return the name of the training plan (derived from the dataset).

        Returns:
            The dataset name string.

        """
        return self.dataset.get_name()

    def get_dataset(self) -> Dataset:
        """Return the dataset associated with this training plan.

        Returns:
            The :class:`Dataset` instance.

        """
        return self.dataset

    def get_plans(self) -> list[TrainRecord]:
        """Return all training records (one per repetition).

        Returns:
            List of :class:`TrainRecord` instances.

        """
        return list(self.train_record_list)

    @staticmethod
    def _qualified_type_name(value: object) -> str:
        target = value if isinstance(value, type) else value.__class__
        return f"{target.__module__}.{target.__qualname__}"

    def build_saliency_producer_identity(
        self,
        train_record: TrainRecord,
        *,
        evaluation_split: str,
        sealed_epoch_data_fingerprint: str | None = None,
    ) -> SaliencyProducerIdentity:
        """Build exact-content provenance for one dataset split, run, and model."""
        if not any(train_record is item for item in self.train_record_list):
            raise ValueError("Training record belongs to another training plan")
        epoch_data = self.dataset.get_epoch_data()
        option = self.option
        optimizer = option.optim
        evaluation_option = option.evaluation_option
        split = str(evaluation_split or "unknown")
        pretrained_path = self.model_holder.pretrained_weight_path
        record_model_identity = train_record.model_identity
        if record_model_identity is None:
            raise ValueError(
                "Saliency unavailable because the training run has no model provider "
                "identity. Start a new training run."
            )
        if record_model_identity != self.model_holder.catalog_identity:
            raise ValueError(
                "Saliency unavailable because the training run model identity no "
                "longer matches the configured model."
            )

        dataset_component = {
            "dataset_type": self._qualified_type_name(self.dataset),
            "epoch_data_fingerprint": (
                sealed_epoch_data_fingerprint
                if sealed_epoch_data_fingerprint is not None
                else fingerprint_saliency_epoch_data(epoch_data)
            ),
        }
        split_component = {
            "evaluation_split": split,
            "train_mask": fingerprint_saliency_split_mask(self.dataset.train_mask),
            "validation_mask": fingerprint_saliency_split_mask(self.dataset.val_mask),
            "test_mask": fingerprint_saliency_split_mask(self.dataset.test_mask),
        }
        run_component = {
            "plan_id": str(train_record.plan_id or self.plan_id),
            "repeat": int(train_record.repeat),
            "seed": int(train_record.seed),
            "evaluation_split": split,
            "training_option": {
                "epochs": int(option.epoch),
                "batch_size": int(option.bs),
                "learning_rate": float(option.lr),
                "checkpoint_epoch": int(option.checkpoint_epoch),
                "optimizer": (
                    self._qualified_type_name(optimizer)
                    if optimizer is not None
                    else None
                ),
                "optimizer_params": dict(option.optim_params or {}),
                "evaluation_option": (
                    f"{self._qualified_type_name(evaluation_option)}.{evaluation_option.name}"
                ),
                "class_weighting": train_record.class_weighting,
                "early_stopping": {
                    "enabled": bool(option.early_stopping_enabled),
                    "patience": int(option.early_stopping_patience),
                    "min_delta": float(option.early_stopping_min_delta),
                },
            },
        }
        model_component = {
            **record_model_identity,
            "model_type": self._qualified_type_name(self.model_holder.target_model),
            "model_params": self.model_holder.model_params_map,
            "input_contract": _read_model_args_for_identity(
                epoch_data,
                self.model_holder,
            ),
            "selected_state_fingerprint": fingerprint_saliency_model_state(
                train_record.selected_evaluation_state()
            ),
            "pretrained_weight_path": (
                os.path.normcase(os.path.normpath(os.fspath(pretrained_path)))
                if pretrained_path
                else None
            ),
        }
        return SaliencyProducerIdentity.from_components(
            dataset=dataset_component,
            split=split_component,
            run=run_component,
            model=model_component,
        )

    def prepare_saliency_update_plan(
        self,
        saliency_params: dict | None,
        *,
        records: Sequence[TrainRecord] | None = None,
    ) -> SaliencyUpdatePlan:
        """Capture an immutable selection without doing expensive model work."""
        prepared_params = dict(saliency_params or {})
        tracker = self._state_tracker
        tracker_generation: int | None = None
        if tracker is not None:
            token = tracker.token()
            if not token.stable:
                raise StaleSaliencyUpdateError
            tracker_generation = token.generation

        captured = []
        owned = {id(record) for record in self.train_record_list}
        candidates = self.train_record_list if records is None else records
        for record in candidates:
            if id(record) not in owned:
                raise StaleSaliencyUpdateError
            if not record.is_finished():
                if records is None:
                    continue
                raise StaleSaliencyUpdateError
            previous = record.eval_record
            if previous is None:
                raise StaleSaliencyUpdateError
            split = self.get_saliency_evaluation_split(record)
            sidecar = record.get_evaluation_record_for_split(split) if split else None
            captured.append(SaliencySource(record, previous, split, sidecar))
        return SaliencyUpdatePlan(
            holder=self,
            saliency_params=prepared_params,
            tracker=tracker,
            tracker_generation=tracker_generation,
            records=tuple(captured),
        )

    def compute_saliency_update(
        self,
        plan: SaliencyUpdatePlan,
        *,
        should_cancel: Callable[[], bool] | None = None,
        epoch_data_fingerprints: dict[int, str] | None = None,
    ) -> PreparedSaliencyUpdate:
        """Compute replacement records without mutating shared training state."""
        if plan.holder is not self:
            raise ValueError("Saliency update plan belongs to another holder")
        plan.require_current(should_cancel)
        if not plan.records or any(source.split is None for source in plan.records):
            return PreparedSaliencyUpdate(plan=plan, eval_records=())

        epoch_data = self.dataset.get_epoch_data()
        fingerprints = (
            {} if epoch_data_fingerprints is None else epoch_data_fingerprints
        )
        epoch_fingerprint = None
        if plan.saliency_params:
            epoch_key = id(epoch_data)
            if epoch_key not in fingerprints:
                fingerprints[epoch_key] = fingerprint_saliency_epoch_data(epoch_data)
            epoch_fingerprint = fingerprints[epoch_key]
        prepared_eval_records: list[tuple[TrainRecord, EvalRecord, EvalRecord]] = []
        for source in plan.records:
            plan.require_current(should_cancel)
            evaluation = plan.evaluate_record(
                source, epoch_data, epoch_fingerprint, should_cancel
            )
            prepared_eval_records.append((source.record, source.primary, evaluation))
        plan.require_current(should_cancel)
        return PreparedSaliencyUpdate(
            plan=plan,
            eval_records=tuple(prepared_eval_records),
        )

    def get_saliency_evaluation_split(
        self,
        train_record: TrainRecord,
    ) -> str | None:
        """Prefer test data, falling back only when class coverage is incomplete."""
        evaluation_records = getattr(train_record, "evaluation_records", {})
        test_count = self.dataset.get_test_len()
        validation_count = self.dataset.get_val_len()
        if not test_count and not validation_count:
            raise FinalEvaluationUnavailableError(
                "Saliency unavailable: no validation or test split is configured."
            )
        fallback = None
        for split, count in (("test", test_count), ("validation", validation_count)):
            if not count:
                continue
            eval_record = (
                evaluation_records.get(split)
                if isinstance(evaluation_records, dict)
                else None
            )
            coverage = self._has_complete_model_class_coverage(eval_record)
            if coverage is True:
                if split != "test" and test_count:
                    logger.info(
                        "Test split lacks complete model-class coverage; "
                        "using validation data for saliency on %s.",
                        train_record.get_name(),
                    )
                return split
            # Legacy records may have no split-specific metrics. Prefer the first
            # unknown split only if neither split has verified class coverage.
            if coverage is None and fallback is None:
                fallback = split
        return fallback

    @staticmethod
    def _has_complete_model_class_coverage(
        eval_record: EvalRecord | None,
    ) -> bool | None:
        """Return complete/incomplete coverage, or unknown for legacy records."""
        if eval_record is None:
            return None
        outputs = np.asarray(getattr(eval_record, "output", None))
        labels = np.asarray(getattr(eval_record, "label", None)).reshape(-1)
        if outputs.ndim != 2 or outputs.shape[1] <= 0:
            return None
        if labels.size == 0:
            return False
        try:
            present_classes = np.unique(labels.astype(np.int64, copy=False))
        except (TypeError, ValueError):
            return None
        expected_classes = np.arange(outputs.shape[1], dtype=np.int64)
        return bool(np.array_equal(present_classes, expected_classes))

    def prepare_saliency_update(
        self,
        saliency_params: dict | None,
        *,
        records: Sequence[TrainRecord] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> PreparedSaliencyUpdate:
        """Compute replacement evaluation records without mutating shared state."""
        plan = self.prepare_saliency_update_plan(
            saliency_params,
            records=records,
        )
        return self.compute_saliency_update(plan, should_cancel=should_cancel)

    def get_training_status(self) -> str:
        """Return the current training status or error message.

        Returns:
            The error message if an error occurred, otherwise the status string.

        """
        if self.error:
            return self.error
        return self.status

    def get_training_repeat(self) -> int:
        """Return the index of the current (or next unfinished) training repetition.

        Returns:
            Zero-based index of the current training repetition.

        """
        for i in range(self.option.repeat_num):
            if not self.train_record_list[i].is_finished():
                return i
        return max(self.option.repeat_num - 1, 0)

    def is_finished(self) -> bool:
        """Check whether all training repetitions have completed.

        Returns:
            ``True`` if the last repetition's training record is finished.

        """
        return self.train_record_list[-1].is_finished()
