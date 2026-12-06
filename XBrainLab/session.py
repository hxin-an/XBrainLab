"""Run reviewed EEG workflows, training and analysis from Python on one Study."""

from __future__ import annotations

from collections.abc import Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any, TypedDict, Unpack
from uuid import uuid4

from .backend.application.commands import (
    ApplyMontageCommand,
    ApplySmartParseCommand,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    MetadataUpdate,
    PreprocessCommand,
    PreprocessOperation,
    ReloadInterpretationRecipeCommand,
    RemoveFilesCommand,
    ResetPreprocessCommand,
    ReviewInterpretationCommand,
    SaliencyCommand,
    SaveDatasetSplitCommand,
    TrainCommand,
    UpdateMetadataCommand,
)
from .backend.application.dataset_split_preview import (
    DatasetSplitPreviewRequest,
    DatasetSplitRule,
    DatasetSplitSpecification,
)
from .backend.application.errors import ApplicationError, PreconditionError
from .backend.application.evaluation_render import (
    EvaluationPlanIdentity,
    EvaluationRenderRequest,
    EvaluationRunIdentity,
)
from .backend.application.results import CommandResult, ErrorType
from .backend.application.runtime import (
    get_application_service,
    get_initialized_application_service,
)
from .backend.application.saliency_policy import RECOMMENDED_SALIENCY_METHODS
from .backend.dataset.data_splitter import DEFAULT_SPLIT_SEED
from .backend.dataset.option import SplitByType, SplitUnit, TrainingType
from .backend.study import Study
from .backend.training_state_contract import (
    PostTrainingSaliencyPhase,
    TrainingOutcomeState,
)

# A desktop script run owns only the Sessions constructed in its execution context.
_script_sessions: ContextVar[list[Session] | None] = ContextVar(
    "xbrainlab_script_sessions", default=None
)


def _require_success(result: CommandResult) -> None:
    if result.failed:
        raise ApplicationError(
            result.message,
            result.error_type,
            result.recoverable,
            result.diagnostics,
        )


class _TrainingOptions(TypedDict, total=False):
    optimizer: str
    optimizer_params: dict[str, Any]
    seed: int | None
    repeat: int
    device: str
    evaluation_option: str | None
    model_params: dict[str, Any] | None
    pretrained_weight_path: str | Path
    save_checkpoints_every: int
    class_weight_mode: str
    custom_class_weights: dict[str, float]
    early_stopping_enabled: bool
    early_stopping_patience: int
    early_stopping_min_delta: float


class Session:
    """An independent EEG analysis that Python and the desktop can share."""

    def __init__(self) -> None:
        self._study = Study()
        sessions = _script_sessions.get()
        if sessions is not None:
            sessions.append(self)

    def close(self) -> None:
        """Release this study's active runtime and its background work."""
        service = get_initialized_application_service(self.study)
        if service is not None:
            service.close()
            if not service.is_closed:
                raise RuntimeError("The study still has active background work.")

    @property
    def study(self) -> Study:
        """Access the Study used by all operations and the desktop window."""
        return self._study

    def import_data(
        self,
        source: str | Path,
        *,
        choices: dict[str, Any] | None = None,
        source_hint: str = "auto",
        label_sources: str | Path | Sequence[str | Path] = (),
        confirmed: bool = False,
        expected_content_sha256: str | None = None,
    ) -> None:
        """Review and apply an EEG file, folder or BIDS source.

        Supply the import wizard's choices to reproduce label and metadata
        decisions. Set confirmed=True to approve semantic choices or replace
        prior data. Resource warnings still require review in the desktop.
        Pass expected_content_sha256 only to require a specific reviewed digest.
        """
        if isinstance(label_sources, (str, Path)):
            label_sources = [label_sources]
        self._apply_review(
            ReviewInterpretationCommand(
                source_path=str(source),
                source_hint=source_hint,
                choices=choices if choices is not None else {},
                label_sources=[str(label) for label in label_sources],
            ),
            confirmed,
            expected_content_sha256,
        )

    def set_recording_metadata(self, updates: Sequence[dict[str, Any]]) -> None:
        """Edit subject or session for zero-based rows in the current recording list."""
        service = get_application_service(self.study)
        _require_success(
            service.execute(
                UpdateMetadataCommand(
                    updates=[MetadataUpdate(**item) for item in updates]
                ),
                expected_publication_generation=service.get_view_publication().generation,
            )
        )

    def apply_filename_metadata(self, results: dict[str, list[str]]) -> None:
        """Apply reviewed filename-parser results as subject/session pairs by path."""
        _require_success(
            get_application_service(self.study).execute(ApplySmartParseCommand(results))
        )

    def remove_recordings(self, indices: Sequence[int]) -> None:
        """Remove zero-based rows from the study. Source files stay on disk."""
        service = get_application_service(self.study)
        _require_success(
            service.execute(
                RemoveFilesCommand(list(indices)),
                expected_publication_generation=service.get_view_publication().generation,
            )
        )

    def select_channels(self, channels: Sequence[str]) -> None:
        """Keep the named channels in the supplied order, as in the Import panel."""
        if isinstance(channels, (str, bytes)):
            raise ValueError("Supply a sequence of channel names.")
        _require_success(
            get_application_service(self.study).execute(
                PreprocessCommand(
                    PreprocessOperation.SELECT_CHANNELS, channels=list(channels)
                )
            )
        )

    def set_electrode_layout(
        self,
        *,
        channels: Sequence[str],
        positions_m: Sequence[Sequence[float]],
        name: str | None = None,
        electrode_names: Sequence[str] | None = None,
        keep_bids_layout: bool | None = None,
    ) -> None:
        """Apply reviewed channel-to-electrode positions in metres."""
        if isinstance(channels, (str, bytes)) or isinstance(
            electrode_names, (str, bytes)
        ):
            raise ValueError("Supply channel and electrode names as sequences.")
        service = get_application_service(self.study)
        if (
            keep_bids_layout is True
            and not service.bids_montage_preparation.wait_for_idle(timeout=60)
        ):
            raise PreconditionError(
                "Wait for BIDS electrode layout preparation to finish."
            )
        _require_success(
            service.execute(
                ApplyMontageCommand(
                    channels=list(channels),
                    positions=[(x, y, z) for x, y, z in positions_m],
                    montage_name=name,
                    keep_bids_layout=keep_bids_layout,
                    electrode_names=None
                    if electrode_names is None
                    else list(electrode_names),
                ),
                expected_publication_generation=service.get_view_publication().generation,
            )
        )

    def wait_for_bids_layout(self) -> None:
        """Wait for reviewed BIDS geometry before deriving epochs or training inputs."""
        service = get_application_service(self.study)
        if not service.bids_montage_preparation.wait_for_idle(timeout=60):
            raise PreconditionError("BIDS electrode layout preparation did not finish.")
        view = service.get_view_publication()
        if not view.usable or view.state.electrode_layout.source != "bids":
            raise PreconditionError(
                "The expected BIDS electrode layout is unavailable."
            )

    def reset_preprocess(self, *, confirmed: bool = False) -> None:
        """Reset derived EEG to the loaded recordings, as in the Preprocess panel."""
        _require_success(
            get_application_service(self.study).execute(
                ResetPreprocessCommand(confirmed=confirmed)
            )
        )

    def restore_bids_layout(self) -> None:
        """Restore a prepared automatic BIDS layout after a manual override."""
        service = get_application_service(self.study)
        _require_success(
            service.execute(
                ApplyMontageCommand(restore_bids=True),
                expected_publication_generation=service.get_view_publication().generation,
            )
        )

    def load_recipe(self, path: str | Path, *, confirmed: bool = False) -> None:
        """Rescan and apply a saved import recipe to this session.

        A source difference flagged by the saved recipe requires fresh review
        in the desktop. confirmed=True approves semantic choices or replacement.
        """
        self._apply_review(ReloadInterpretationRecipeCommand(str(path)), confirmed)

    def _apply_review(
        self,
        command: ReviewInterpretationCommand | ReloadInterpretationRecipeCommand,
        confirmed: bool,
        expected_content_sha256: str | None = None,
    ) -> None:
        service = get_application_service(self.study)
        result, applied = service.review_and_apply_interpretation(
            command,
            confirmed=confirmed,
            expected_content_sha256=expected_content_sha256,
        )
        _require_success(result)
        if (
            applied.error_type == ErrorType.CONFIRMATION_REQUIRED
            and not applied.diagnostics.get("resource_preflight")
        ):
            decision = result.diagnostics["validation_decision"]
            reasons = decision.get("required_confirmations", [])
            if result.state.raw.count:
                reasons = [*reasons, "This import replaces the currently loaded data."]
            message = " ".join([*reasons, "After review, pass confirmed=True."])
            raise ApplicationError(message, applied.error_type, diagnostics=decision)
        _require_success(applied)

    def create_epochs(
        self,
        *,
        start_s: float,
        end_s: float,
        event_names: Sequence[str] | None = None,
        event_codes: dict[str, int] | None = None,
        confirmation_receipt: str | None = None,
        baseline: tuple[float | None, float | None] | None = None,
    ) -> None:
        """Extract epochs relative to reviewed event names or an explicit code map.

        A BIDS duration warning raises an ApplicationError with the current
        confirmation_requirement. Review its message for this exact window and
        event selection before passing its receipt as confirmation_receipt.
        """
        if event_codes is not None:
            if event_names is not None:
                raise ValueError("Supply event_names or event_codes, not both.")
            if not event_codes or not all(
                isinstance(name, str) and name.strip() and type(code) is int
                for name, code in event_codes.items()
            ):
                raise ValueError("event_codes must map event names to integer codes.")
        if event_names is not None and (
            not isinstance(event_names, Sequence)
            or isinstance(event_names, (str, bytes))
            or not event_names
            or not all(isinstance(name, str) and name.strip() for name in event_names)
        ):
            raise ValueError(
                "event_names must contain one or more reviewed event names."
            )
        service = get_application_service(self.study)
        result = service.execute(
            CreateEpochCommand(
                t_min=start_s,
                t_max=end_s,
                baseline=baseline,
                event_ids=event_codes if event_names is None else list(event_names),
                confirmation_receipt=confirmation_receipt,
            ),
            expected_publication_generation=service.get_view_publication().generation,
        )
        _require_success(result)

    def split_data(
        self,
        *,
        training_mode: str,
        test_by: str,
        test_ratio: float | None = None,
        test_count: int | None = None,
        test_folds: int | None = None,
        validation_by: str | None = None,
        validation_ratio: float | None = None,
        validation_count: int | None = None,
        seed: int = DEFAULT_SPLIT_SEED,
    ) -> None:
        """Preview and save a desktop split by ratio, count, or test folds.

        Specify one test amount. Omit validation_by and its amount to disable
        validation. Counts refer to the grouping selected by the *_by argument.
        """
        modes = {
            mode.value.lower().replace(" ", "_"): mode.value for mode in TrainingType
        }
        if training_mode not in modes:
            raise ValueError("training_mode must be 'full_data' or 'individual'.")

        def rule(
            by: str, ratio: float | None, count: int | None, folds: int | None = None
        ) -> DatasetSplitRule:
            strategies = {unit.name.lower(): unit.value for unit in SplitByType}
            if by not in strategies:
                raise ValueError("Split by 'trial', 'session', or 'subject'.")
            amounts = [
                (SplitUnit.RATIO, ratio),
                (SplitUnit.NUMBER, count),
                (SplitUnit.KFOLD, folds),
            ]
            selected = [
                (unit, amount) for unit, amount in amounts if amount is not None
            ]
            if len(selected) != 1:
                raise ValueError("Supply exactly one split amount for each grouping.")
            unit, amount = selected[0]
            return DatasetSplitRule(strategies[by], unit.value, str(amount))

        has_validation_amount = (
            validation_ratio is not None or validation_count is not None
        )
        if has_validation_amount != (validation_by is not None):
            raise ValueError("Supply validation_by and its amount together.")
        specification = DatasetSplitSpecification(
            train_type=modes[training_mode],
            is_cross_validation=test_folds is not None,
            test_splitters=(rule(test_by, test_ratio, test_count, test_folds),),
            val_splitters=(rule(validation_by, validation_ratio, validation_count),)
            if validation_by is not None
            else (),
            seed=seed,
        )
        service = get_application_service(self.study)
        generation = service.get_view_publication().generation
        preview = service.get_dataset_split_preview(
            DatasetSplitPreviewRequest(uuid4().hex, generation, specification)
        )
        result = service.execute(
            SaveDatasetSplitCommand(
                split_config=specification.to_payload(), preview_receipt=preview.receipt
            ),
            expected_publication_generation=generation,
        )
        _require_success(result)

    def filter(
        self, low_freq: float, high_freq: float, *, notch_freq: float | None = None
    ) -> None:
        """Apply a band-pass and optional notch filter in Hz."""
        self._preprocess(
            PreprocessCommand(
                PreprocessOperation.BANDPASS,
                low_freq=low_freq,
                high_freq=high_freq,
                notch_freq=notch_freq,
            )
        )

    def notch(self, frequency: float) -> None:
        """Apply a standalone notch filter in Hz."""
        self._preprocess(
            PreprocessCommand(PreprocessOperation.NOTCH, notch_freq=frequency)
        )

    def normalize(self, method: str) -> None:
        """Normalize each epoch and channel. Raw EEG waits for epoching."""
        self._preprocess(
            PreprocessCommand(PreprocessOperation.NORMALIZE, method=method)
        )

    def rereference(self, reference: str | list[str] = "average") -> None:
        """Reference EEG to the average or to one or more named channels."""
        command = (
            PreprocessCommand(PreprocessOperation.REREFERENCE, method=reference)
            if isinstance(reference, str)
            else PreprocessCommand(PreprocessOperation.REREFERENCE, channels=reference)
        )
        self._preprocess(command)

    def standard_preprocess(
        self,
        *,
        low_freq: float | None = None,
        high_freq: float | None = None,
        notch_freq: float | None = None,
        rate: int | None = None,
        channels: list[str] | None = None,
        normalization: str | None = None,
    ) -> None:
        """Apply the standard backend pipeline as one operation."""
        self._preprocess(
            PreprocessCommand(
                PreprocessOperation.STANDARD,
                low_freq=low_freq,
                high_freq=high_freq,
                notch_freq=notch_freq,
                rate=rate,
                channels=channels,
                method=normalization,
            )
        )

    def _preprocess(self, command: PreprocessCommand) -> None:
        _require_success(get_application_service(self.study).execute(command))

    def resample(self, rate: int) -> None:
        """Resample the current signals to the requested frequency in Hz."""
        self._preprocess(PreprocessCommand(PreprocessOperation.RESAMPLE, rate=rate))

    def _save_training_configuration(
        self,
        model: str | None,
        epochs: int | None,
        batch_size: int | None,
        learning_rate: float | None,
        output_dir: str | Path | None,
        options: _TrainingOptions,
    ) -> CommandResult:
        fields: dict[str, Any] = dict(options)
        if fields.get("model_params") is None:
            fields.pop("model_params", None)
        if output_dir is not None:
            fields["output_dir"] = str(output_dir)
        if fields.get("pretrained_weight_path") is not None:
            fields["pretrained_weight_path"] = str(fields["pretrained_weight_path"])
        result = get_application_service(self.study).execute(
            ConfigureTrainingCommand(
                model_name=model,
                epoch=epochs,
                batch_size=batch_size,
                learning_rate=learning_rate,
                **fields,
            )
        )
        _require_success(result)
        return result

    def configure_training(
        self,
        *,
        model: str | None = None,
        epochs: int | None = None,
        batch_size: int | None = None,
        learning_rate: float | None = None,
        output_dir: str | Path | None = None,
        **options: Unpack[_TrainingOptions],
    ) -> None:
        """Select a model, save training settings, or both, without starting a run."""
        self._save_training_configuration(
            model, epochs, batch_size, learning_rate, output_dir, options
        )

    def train(
        self,
        *,
        model: str,
        epochs: int,
        batch_size: int,
        learning_rate: float,
        output_dir: str | Path,
        **options: Unpack[_TrainingOptions],
    ) -> None:
        """Configure and train on the saved split; wait for verified completion."""
        configured = self._save_training_configuration(
            model, epochs, batch_size, learning_rate, output_dir, options
        )
        self._start_training(configured)

    def start_training(self) -> None:
        """Train with the currently saved model and settings."""
        self._start_training()

    def _start_training(self, configured: CommandResult | None = None) -> None:
        service = get_application_service(self.study)
        publication = service.get_view_publication()
        if not publication.usable or (
            configured is not None and publication.state != configured.state
        ):
            raise PreconditionError("The study changed after configuring training.")
        trained = service.execute(
            TrainCommand(confirmed=True, interactive=False),
            expected_publication_generation=publication.generation,
        )
        _require_success(trained)

    def evaluation_metrics(
        self, *, fold: int = 1, run: int = 1, split: str = "test"
    ) -> dict[int | str, dict[str, int | float]]:
        """Read the Evaluation panel's per-class and macro metrics for one run.

        Fold and run start at 1, as displayed in the desktop. Integer keys are
        class indices. Values contain precision, recall, f1-score and support.
        """
        if type(fold) is not int or fold < 1 or type(run) is not int or run < 1:
            raise ValueError(
                "Use the positive Fold and Run numbers shown in Evaluation."
            )
        if not isinstance(split, str):
            raise ValueError("Choose Train, Validation or Test.")
        service = get_application_service(self.study)
        publication = service.get_view_publication()
        dataset = publication.state.dataset
        trainer = publication.training_boundary.trainer_identity
        fingerprint = dataset.split_specification_fingerprint
        revision = dataset.split_epoch_revision
        if not publication.usable or not trainer or not fingerprint or revision is None:
            raise PreconditionError(
                "A completed training result is required for evaluation."
            )
        split = split.strip().lower()
        request = EvaluationRenderRequest(
            publication_generation=publication.generation,
            selection=EvaluationRunIdentity(EvaluationPlanIdentity(fold - 1), run - 1),
            trainer_identity=trainer,
            split_specification_fingerprint=fingerprint,
            split_epoch_revision=revision,
            split="training" if split == "train" else split,
        )
        data = service.get_evaluation_render(request).data
        return {key: dict(values) for key, values in data.metrics.items()}

    @staticmethod
    def _saliency_parameters(
        methods: Sequence[str],
        method_params: dict[str, dict[str, Any]] | None,
        profile: str | None,
    ) -> dict[str, Any]:
        if isinstance(methods, (str, bytes)) or not isinstance(methods, Sequence):
            raise ValueError("Provide a sequence of saliency method names.")
        if method_params and not set(method_params).issubset(methods):
            raise ValueError("Provide parameters only for selected saliency methods.")
        params: dict[str, Any] = {"methods": list(methods), **(method_params or {})}
        if profile is None:
            if tuple(methods) == RECOMMENDED_SALIENCY_METHODS:
                params["profile"] = "recommended"
        else:
            params["profile"] = profile
        return params

    def configure_saliency(
        self,
        *,
        methods: Sequence[str],
        method_params: dict[str, dict[str, Any]] | None = None,
        profile: str | None = None,
    ) -> None:
        """Set saliency parameters before training, without computing results."""
        service = get_application_service(self.study)
        publication = service.get_view_publication()
        if publication.state.training.has_trainer:
            raise PreconditionError("Use compute_saliency() for trained results.")
        result = service.execute(
            SaliencyCommand(
                params=self._saliency_parameters(methods, method_params, profile)
            ),
            expected_publication_generation=publication.generation,
        )
        _require_success(result)

    def compute_saliency(
        self,
        *,
        methods: Sequence[str],
        method_params: dict[str, dict[str, Any]] | None = None,
        profile: str | None = None,
    ) -> None:
        """Compute selected methods using their noise settings and wait for results."""
        params = self._saliency_parameters(methods, method_params, profile)
        service = get_application_service(self.study)
        publication = service.get_view_publication()
        outcome = publication.state.training.terminal_outcome
        if (
            not publication.usable
            or outcome.state is not TrainingOutcomeState.COMPLETED
        ):
            raise PreconditionError("Complete training before computing saliency.")
        result = service.execute(
            SaliencyCommand(params=params),
            expected_publication_generation=publication.generation,
        )
        _require_success(result)
        schedule = result.diagnostics.get("post_training_saliency_schedule", {})
        if schedule.get("disposition") != "scheduled":
            raise PreconditionError("Saliency computation could not be scheduled.")
        generation = schedule["status"]["generation"]
        if not service.wait_for_background_tasks():
            raise ApplicationError("The final saliency results could not be delivered.")
        completed = service.get_view_publication()
        status = completed.state.visualization.post_training_saliency
        if (
            not completed.usable
            or status.generation != generation
            or status.run != outcome.run
        ):
            raise PreconditionError("The saliency run changed before completion.")
        if status.phase is not PostTrainingSaliencyPhase.SUCCEEDED:
            raise ApplicationError(
                status.message or "Saliency computation did not complete."
            )

    def show_ui(self) -> None:
        """Open this study in the desktop and return when its window closes."""
        from .ui.session_window import show_study  # noqa: PLC0415

        show_study(self.study)
