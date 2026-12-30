"""Training command handlers for the application command spine."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import numpy as np
import torch

from XBrainLab.backend.model_base.model_catalog import get_model_spec
from XBrainLab.backend.training.input_contract import (
    normalize_non_negative_integer,
    normalize_positive_integer,
    normalize_training_input,
)
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import (
    ClassWeightMode,
    TrainingEvaluation,
    TrainingOption,
    class_map_fingerprint,
    fold_class_weighting,
    normalize_class_weight_mode,
    validate_auc_selection,
    validate_custom_class_weight_names,
)
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingRunIdentity,
)
from XBrainLab.backend.training.utils import (
    get_optimizer_classes,
    instantiate_optimizer,
)
from XBrainLab.backend.utils.logger import logger

from .commands import (
    ClearTrainingHistoryCommand,
    Command,
    ConfigureTrainingCommand,
    DiscardTrainingPreparationCommand,
    TrainCommand,
)
from .errors import (
    ApplicationError,
    PreconditionError,
    map_exception,
    require_trainer_identity,
)
from .owned_work import owned_work_checkpoint
from .resource_guard import (
    ResourceConfirmationRequiredError,
    ResourcePreflightResult,
    TrainingResourcePreviewContext,
    TrainingResourcePreviewRequest,
    TrainingResourcePreviewResult,
    TrainingResourceRefinement,
    check_training_resource_preflight,
    preview_training_resources,
)
from .results import ErrorType, HandlerResult
from .state import (
    ApplicationStateSnapshot,
    DatasetStateSnapshot,
    has_validation_samples,
)
from .training_recommendation import TrainingRecommendationService
from .training_resource_receipt import (
    TrainingResourceReceiptAuthority,
)
from .training_runtime import TrainingCommandRuntimePort, TrainingRuntimeContext
from .training_snapshot import (
    model_name as snapshot_model_name,
)
from .training_snapshot import (
    model_params_snapshot,
    model_signal_context_snapshot,
)
from .training_snapshot import (
    training_option_snapshot as build_training_option_snapshot,
)
from .training_submission import (
    training_submission_edited_fields,
    training_submission_resource_preview_receipt,
)

if TYPE_CHECKING:
    from .dataset_generation_service import DatasetGenerationCommandService


def _split_failure(exc: Exception, **diagnostics: bool) -> ApplicationError:
    """Attach the split transaction outcome to an isolated application error."""
    error = map_exception(exc)
    error.diagnostics.update(diagnostics)
    return error


class TrainingCommandService:
    """Handle model configuration and training lifecycle commands."""

    def __init__(
        self,
        *,
        training: Any,
        training_runtime: TrainingCommandRuntimePort,
        dataset_generation: Callable[[], DatasetGenerationCommandService],
        recommendation: TrainingRecommendationService | None = None,
        resource_refinement_provider: (
            Callable[[ConfigureTrainingCommand], tuple[TrainingResourceRefinement, ...]]
            | None
        ) = None,
    ) -> None:
        self.training = training
        self.training_runtime = training_runtime
        self._dataset_generation = dataset_generation
        self._recommendation = recommendation
        self._resource_refinement_provider = resource_refinement_provider
        self._resource_receipts = TrainingResourceReceiptAuthority()

    def handle_configure_training(
        self, command: Command, before: ApplicationStateSnapshot
    ) -> HandlerResult:
        if not isinstance(command, ConfigureTrainingCommand):
            raise TypeError("Invalid command for configure_training")

        option = self._training_option(command, before)
        holder: ModelHolder | None = None
        if command.model_name:
            holder = self.build_model_holder(
                command.model_name,
                command.model_params,
                pretrained_weight_path=command.pretrained_weight_path,
                signal_context=model_signal_context_snapshot(self.training),
            )

        self.training_runtime.apply_configuration(
            model_holder=holder,
            training_option=option,
        )
        if option is None:
            return f"Model configured: {command.model_name}."
        if self._recommendation is not None:
            self._note_submission(command, self._recommendation)
        diagnostics: dict[str, Any] = {
            "training_option": build_training_option_snapshot(option),
        }
        if holder is not None:
            diagnostics["model_name"] = snapshot_model_name(holder)
        return "Training configured.", diagnostics

    def _training_option(
        self, command: ConfigureTrainingCommand, before: ApplicationStateSnapshot
    ) -> TrainingOption | None:
        """Validate even model-only command fields before changing configuration."""
        option_values = (command.epoch, command.batch_size, command.learning_rate)
        wants_option = (
            not command.model_name
            or command.seed is not None
            or any(value is not None for value in option_values)
        )
        if wants_option and any(value is None for value in option_values):
            raise PreconditionError(
                "Training epochs, batch size, and learning rate are required.",
            )

        repeat = normalize_positive_integer("repeat", command.repeat)
        save_checkpoints_every = normalize_non_negative_integer(
            "save_checkpoints_every",
            command.save_checkpoints_every,
        )
        optim_class = self._resolve_optimizer(command.optimizer)
        use_cpu, gpu_idx = self._resolve_training_device(command.device)
        evaluation_option = self._resolve_training_evaluation(
            command.evaluation_option,
        )

        if not wants_option:
            return None
        training_input = normalize_training_input(
            {
                "epoch": command.epoch,
                "batch_size": command.batch_size,
                "learning_rate": command.learning_rate,
            }
        )
        weight_mode, custom_weights, class_identity = self._class_weight_settings(
            command, before.epoch.event_ids
        )
        option = TrainingOption(
            output_dir=command.output_dir,
            optim=optim_class,
            optim_params=dict(command.optimizer_params),
            use_cpu=use_cpu,
            gpu_idx=gpu_idx,
            epoch=training_input.epoch,
            bs=training_input.batch_size,
            lr=training_input.learning_rate,
            checkpoint_epoch=save_checkpoints_every,
            evaluation_option=evaluation_option,
            repeat_num=repeat,
            seed=command.seed,
            class_weight_mode=weight_mode,
            custom_class_weights=custom_weights,
            class_map_fingerprint_value=class_identity,
            early_stopping_enabled=command.early_stopping_enabled,
            early_stopping_patience=command.early_stopping_patience,
            early_stopping_min_delta=command.early_stopping_min_delta,
        )
        try:
            instantiate_optimizer(optim_class, option.optim_params, lr=option.lr)
        except (TypeError, ValueError) as exc:
            raise PreconditionError(f"Optimizer configuration: {exc}") from exc
        self._validate_evaluation(option, before.dataset)

        return option

    def _class_weight_settings(
        self, command: ConfigureTrainingCommand, event_ids: dict[str, int] | None
    ) -> tuple[ClassWeightMode, dict[str, float], str | None]:
        weight_mode = normalize_class_weight_mode(command.class_weight_mode)
        class_identity = None
        custom_weights = dict(command.custom_class_weights)
        if weight_mode is not ClassWeightMode.OFF:
            class_map = self._current_class_map(event_ids)
            class_identity = class_map_fingerprint(class_map)
            if weight_mode is ClassWeightMode.CUSTOM:
                try:
                    custom_weights = validate_custom_class_weight_names(
                        custom_weights,
                        class_map,
                    )
                except ValueError as exc:
                    raise PreconditionError(str(exc)) from exc
        return weight_mode, custom_weights, class_identity

    def _note_submission(
        self,
        command: ConfigureTrainingCommand,
        recommendation: TrainingRecommendationService,
    ) -> None:
        refinements: tuple[TrainingResourceRefinement, ...] = ()
        if (
            self._resource_refinement_provider is not None
            and training_submission_resource_preview_receipt(command) is not None
        ):
            refinement_command = command
            if not command.model_name:
                current_model = self.training_runtime.resource_context().model_holder
                # Settings-only commands retain the saved model. Bind the
                # receipt comparison to that model without reapplying it.
                refinement_command = replace(
                    command,
                    model_name=snapshot_model_name(current_model),
                    model_params=model_params_snapshot(current_model),
                )
            refinements = self._resource_refinement_provider(refinement_command)
        edited_fields = training_submission_edited_fields(command)
        if refinements:
            recommendation.note_configuration_submitted(
                edited_fields,
                refinements=refinements,
            )
        else:
            recommendation.note_configuration_submitted(edited_fields)

    @staticmethod
    def _current_class_map(event_ids: dict[str, int] | None) -> dict[int, str]:
        """Read the reviewed epoch class map from the application publication."""
        if not isinstance(event_ids, dict):
            raise PreconditionError("Reviewed epoch class mapping is unavailable.")
        class_map: dict[int, str] = {}
        for name, index in event_ids.items():
            if type(index) is not int or not isinstance(name, str) or not name.strip():
                raise PreconditionError("Reviewed epoch class mapping is invalid.")
            if index in class_map:
                raise PreconditionError("Reviewed epoch class mapping is invalid.")
            class_map[index] = name.strip()
        if not class_map:
            raise PreconditionError("Reviewed epoch class mapping is unavailable.")
        return class_map

    def handle_train(self, command: Command) -> HandlerResult:
        """Admit candidate resources before publishing the saved data split."""
        if not isinstance(command, TrainCommand):
            raise TypeError("Invalid command for train")
        dataset_generation = self._dataset_generation()
        candidate = dataset_generation.prepare_saved_split_candidate()
        try:
            preflight, receipt_reused = self._resolve_train_preflight(
                command,
                datasets=candidate.datasets,
            )
        except ResourceConfirmationRequiredError:
            raise
        except Exception as exc:
            candidate_discarded = dataset_generation.discard_prepared_split()
            raise _split_failure(
                exc, state_preserved=True, split_candidate_discarded=candidate_discarded
            ) from exc

        split_preparation: dict[str, Any] | None = None
        try:
            split_preparation = dataset_generation.commit_prepared_split(candidate)
            message, diagnostics = self._start_train_after_preflight(
                command,
                preflight=preflight,
                receipt_reused=receipt_reused,
            )
        except Exception as exc:
            if split_preparation is None:
                dataset_generation.discard_prepared_split()
                raise
            try:
                dataset_generation.restore_committed_candidate(candidate)
            except Exception as rollback_exc:
                raise _split_failure(
                    rollback_exc,
                    state_preserved=False,
                    split_rollback=False,
                    rollback_failed=True,
                ) from rollback_exc
            raise _split_failure(
                exc, state_preserved=True, split_rollback=True
            ) from exc
        return message, {**diagnostics, "split_preparation": split_preparation}

    def _resolve_train_preflight(
        self,
        command: TrainCommand,
        *,
        datasets: Sequence[Any],
    ) -> tuple[ResourcePreflightResult, bool]:
        """Authorize one train command against its prepared dataset candidate."""
        context = replace(
            self.training_runtime.resource_context(), datasets=tuple(datasets)
        )
        self._validate_evaluation(context.training_option, context.datasets)
        preflight = check_training_resource_preflight(
            context.datasets, context.training_option, context.model_holder
        )
        diagnostics = {
            **preflight.diagnostics,
            "payload_type": "training_resource_preflight",
            "model_name": snapshot_model_name(context.model_holder),
            "training_batch_size": getattr(context.training_option, "bs", None),
        }
        preflight = self._resource_receipts.annotate(
            command, context, replace(preflight, diagnostics=diagnostics)
        )
        receipt_reused = self._resource_receipts.authorize(command, preflight)
        return preflight, receipt_reused

    def _start_train_after_preflight(
        self,
        command: TrainCommand,
        *,
        preflight: ResourcePreflightResult,
        receipt_reused: bool,
    ) -> tuple[str, dict[str, Any]]:
        """Start training after the application transaction commits its split."""
        context = self.training_runtime.resource_context()
        self._validate_class_weighting_start_admission(context)
        handoff_generation = self.training.start_training(
            append=command.append,
            interactive=True,
        )
        if (
            isinstance(handoff_generation, bool)
            or not isinstance(handoff_generation, int)
            or handoff_generation < 1
        ):
            raise RuntimeError(
                "Training controller returned an invalid terminal handoff generation."
            )
        run = self.training_runtime.terminal_outcome().run
        trainer_identity = require_trainer_identity(
            run.trainer_id if run is not None else None
        )
        completion_diagnostics: dict[str, Any] = {}
        if not command.interactive:
            completion_diagnostics["synchronous_completion_deferred"] = True
        return (
            "Training started.",
            {
                "append": command.append,
                "interactive": command.interactive,
                "training_handoff_generation": handoff_generation,
                "training_trainer_identity": trainer_identity,
                "resource_preflight": {
                    **preflight.to_diagnostics(),
                    "confirmation_receipt_reused": receipt_reused,
                },
                **completion_diagnostics,
            },
        )

    @staticmethod
    def _validate_class_weighting_start_admission(
        context: TrainingRuntimeContext,
    ) -> None:
        """Block stale maps or zero-count classes before runtime mutation."""
        option = context.training_option
        if not isinstance(option, TrainingOption):
            return
        try:
            # Reject an invalid stored mode even before the first fold exists.
            if not context.datasets:
                normalize_class_weight_mode(option.class_weight_mode)
            for dataset in context.datasets:
                fold_class_weighting(option, dataset)
        except (AttributeError, TypeError, ValueError) as exc:
            raise PreconditionError(str(exc)) from exc

    @staticmethod
    def _validate_evaluation(
        option: TrainingOption | None, datasets: DatasetStateSnapshot | Sequence[Any]
    ) -> None:
        """Settings may precede a split. Starting needs a checkpoint on every fold."""
        if not isinstance(option, TrainingOption):
            return
        if option.evaluation_option is TrainingEvaluation.LAST_EPOCH:
            if option.early_stopping_enabled:
                raise PreconditionError(
                    "Early stopping requires a validation evaluation option"
                )
            return

        if isinstance(datasets, DatasetStateSnapshot):
            if not option.early_stopping_enabled:
                return
            ready = has_validation_samples(datasets)
        else:
            ready = bool(datasets) and all(np.any(fold.val_mask) for fold in datasets)
            if ready and option.evaluation_option is TrainingEvaluation.VAL_AUC:
                try:
                    for fold in datasets:
                        validate_auc_selection(option, fold)
                except ValueError as exc:
                    raise PreconditionError(str(exc)) from exc
        if ready:
            return
        if option.early_stopping_enabled:
            raise PreconditionError("Early stopping requires a validation split")
        raise PreconditionError(
            "This evaluation needs validation data in every split. "
            "Choose Last epoch in Training Settings or enable validation."
        )

    def handle_discard_training_preparation(self, command: Command) -> HandlerResult:
        """Discard warning confirmation and candidate without active mutation."""
        if not isinstance(command, DiscardTrainingPreparationCommand):
            raise TypeError("Invalid command for discard_training_preparation")
        try:
            self._resource_receipts.discard(command.resource_preflight_token)
        finally:
            candidate_discarded = self._dataset_generation().discard_prepared_split()
        return (
            "Training preparation discarded.",
            {
                "candidate_discarded": candidate_discarded,
                "resource_preflight_discarded": bool(command.resource_preflight_token),
                "state_preserved": True,
            },
        )

    def complete_synchronous_training(
        self,
        expected_trainer_identity: str,
        *,
        expected_run: TrainingRunIdentity | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Verify and report the same typed outcome after worker exit."""
        outcome = self.training_runtime.terminal_outcome()
        run = outcome.run
        if (
            run is None
            or run.trainer_id != expected_trainer_identity
            or (expected_run is not None and run != expected_run)
        ):
            raise ApplicationError(
                message="Training runtime changed before completion could be verified.",
                error_type=ErrorType.TRAINING,
                recoverable=True,
                diagnostics={
                    "training_failed": True,
                    "training_trainer_identity": expected_trainer_identity,
                    "observed_training_trainer_identity": (
                        run.trainer_id if run is not None else None
                    ),
                },
            )
        diagnostics = {
            "terminal_outcome": outcome.state.value,
            "training_run": run.to_dict(),
        }
        if outcome.successful:
            return "Training completed.", diagnostics
        if outcome.state is TrainingOutcomeState.FAILED:
            failure = outcome.detail or "Training failed."
        elif outcome.state is TrainingOutcomeState.CANCELLED:
            failure = "Training was cancelled."
        elif outcome.state is TrainingOutcomeState.STOP_REQUESTED:
            failure = "Training stop was requested, but the worker has not exited."
        elif outcome.state is TrainingOutcomeState.RUNNING:
            failure = "Training did not reach a terminal outcome."
        else:
            failure = "Training outcome could not be verified."
        raise ApplicationError(
            message=failure,
            error_type=ErrorType.TRAINING,
            recoverable=True,
            diagnostics={
                "training_failed": True,
                "cuda_oom": "out of memory" in failure.lower(),
                **diagnostics,
            },
        )

    def get_resource_preview(
        self,
        request: TrainingResourcePreviewRequest,
        context: TrainingResourcePreviewContext,
    ) -> TrainingResourcePreviewResult:
        """Estimate detached draft settings without committing configuration."""
        if not isinstance(request, TrainingResourcePreviewRequest):
            raise TypeError("request must be a TrainingResourcePreviewRequest")
        if not isinstance(context, TrainingResourcePreviewContext):
            raise TypeError("context must be a TrainingResourcePreviewContext")
        owned_work_checkpoint("Preparing training preview model")
        model_holder = (
            self._build_resource_preview_model_holder(request)
            if request.model_name is not None
            else None
        )
        owned_work_checkpoint("Training preview model ready")
        result = preview_training_resources(
            request,
            context,
            model_holder=model_holder,
        )
        owned_work_checkpoint("Training resource preview ready")
        return result

    def _build_resource_preview_model_holder(
        self,
        request: TrainingResourcePreviewRequest,
    ) -> ModelHolder:
        owned_work_checkpoint("Building training preview model holder")
        holder = self.build_model_holder(
            str(request.model_name),
            dict(request.model_params),
        )
        owned_work_checkpoint("Training preview model holder ready")
        return holder

    def handle_clear_training_history(
        self, command: Command, before: ApplicationStateSnapshot
    ) -> HandlerResult:
        if not isinstance(command, ClearTrainingHistoryCommand):
            raise TypeError("Invalid command for clear_training_history")
        self.training.clear_history()
        try:
            self.training.notify("training_updated")
        except Exception:
            logger.debug("Training-history clear notification failed", exc_info=True)
        return (
            "Training history cleared.",
            {
                "plan_count_before": before.evaluation.total_plans,
                "run_count_before": before.evaluation.total_runs,
                "finished_run_count_before": before.evaluation.finished_runs,
            },
        )

    @staticmethod
    def build_model_holder(
        model_name: str,
        model_params: dict[str, Any],
        *,
        pretrained_weight_path: str | None = None,
        signal_context: dict[str, Any] | None = None,
    ) -> ModelHolder:
        """Build a detached holder through the same catalog used by configure."""
        model_spec = get_model_spec(
            model_name, signal_context=signal_context, model_params=model_params
        )
        return ModelHolder.from_spec(
            model_spec, dict(model_params), pretrained_weight_path
        )

    @staticmethod
    def _resolve_optimizer(name: str) -> type[torch.optim.Optimizer]:
        optimizers_map = {
            key.casefold(): optimizer
            for key, optimizer in get_optimizer_classes().items()
        }
        optimizer = optimizers_map.get(str(name).strip().lower())
        if optimizer is None:
            raise ValueError(f"Unknown optimizer: {name}")
        return optimizer

    @staticmethod
    def _resolve_training_device(device: str) -> tuple[bool, int | None]:
        normalized = str(device or "auto").strip().lower()
        if normalized in {"cpu", "none"}:
            return True, None
        if normalized in {"auto", "cuda", "gpu"}:
            return False, 0
        try:
            index = int(normalized.removeprefix("cuda:"))
        except ValueError:
            raise ValueError(f"Unknown training device: {device}") from None
        if index < 0:
            raise ValueError(f"Unknown training device: {device}")
        return False, index

    @staticmethod
    def _resolve_training_evaluation(
        value: str | None,
    ) -> TrainingEvaluation:
        if value is None:
            return TrainingEvaluation.LAST_EPOCH
        normalized = str(value).strip().lower()
        legacy_aliases = {
            "test_acc": TrainingEvaluation.VAL_ACC,
            "best testing performance": TrainingEvaluation.VAL_ACC,
            "test_auc": TrainingEvaluation.VAL_AUC,
            "best testing auc": TrainingEvaluation.VAL_AUC,
        }
        migrated = legacy_aliases.get(normalized)
        if migrated is not None:
            logger.warning(
                "Migrating legacy test-based model selection %r to %s",
                value,
                migrated.value,
            )
            return migrated
        for option in TrainingEvaluation:
            if normalized in {option.name.lower(), option.value.lower()}:
                return option
        raise ValueError(f"Unknown training evaluation: {value}")
