"""Preprocessing and epoch command handlers for the application command spine."""

from __future__ import annotations

import hmac
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from typing import Any

from XBrainLab.backend import preprocessor
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.dataset.state import (
    DatasetChannelSelectionPort,
    PreparedChannelSelection,
)
from XBrainLab.backend.preprocessor.epoch_validation import reviewed_event_targets
from XBrainLab.backend.preprocessor.normalize import (
    NORMALIZATION_RUNTIME_KEY,
    NORMALIZATION_SCOPE,
)
from XBrainLab.backend.preprocessor.state import (
    PreparedPreprocessData,
    PreprocessProductPort,
    PreprocessStep,
)
from XBrainLab.backend.preprocessor.time_epoch import summarize_epoch_boundaries
from XBrainLab.backend.utils.check import finite_float_or_none

from .commands import (
    Command,
    CommandName,
    CreateEpochCommand,
    PreprocessCommand,
    PreprocessOperation,
)
from .epoch_context import (
    EPOCH_DIALOG_CONTEXT_UNAVAILABLE_MESSAGE,
    EPOCH_HINT_KEY,
    EpochDialogContext,
    build_epoch_confirmation_requirement,
    build_epoching_context,
    require_epoch_context_available,
    validated_epoch_handoff,
)
from .errors import (
    ConfirmationRequiredError,
    PreconditionError,
)
from .pipeline_transaction import PipelineStateIdentity, PipelineStateTransaction
from .preprocess_preparation import (
    PreparedPreprocessCommand,
    PreprocessMutationPlan,
)
from .resource_guard import RISK_UNKNOWN, ResourceChecker
from .results import HandlerResult, unpack_handler_result
from .state import (
    ApplicationStateSnapshot,
    InterpretationStateSnapshot,
    PreparedCommandBoundary,
)
from .view_publication import ApplicationViewPublication

EPOCH_BOUNDARY_AUTO_EXCLUDE_MAX_RATIO = 0.01


def _resample_step(rate: float) -> PreprocessStep:
    return PreprocessStep("Resampling EEG recordings", preprocessor.Resample, (rate,))


def _rereference_step(channels: str | list[str]) -> PreprocessStep:
    return PreprocessStep(
        "Rereferencing EEG recordings", preprocessor.Rereference, (channels,)
    )


def _normalize_step(method: str) -> PreprocessStep:
    return PreprocessStep(
        "Normalizing EEG recordings", preprocessor.Normalize, (method,)
    )


class PreprocessCommandService:
    """Handle preprocessing, montage, and epoch creation commands."""

    def __init__(
        self,
        *,
        preprocess: PreprocessProductPort,
        dataset: DatasetChannelSelectionPort,
        pipeline_transaction: PipelineStateTransaction | None = None,
        project_epoch: Callable[[], None] | None = None,
    ) -> None:
        self.preprocess = preprocess
        self.dataset = dataset
        self._pipeline_transaction = pipeline_transaction
        self._project_epoch = project_epoch

    def begin_prepared_command(
        self,
        command: PreprocessCommand | CreateEpochCommand,
        *,
        application_boundary: PreparedCommandBoundary,
    ) -> PreprocessMutationPlan:
        """Capture identities for a transform that will run outside the lock."""
        if self._pipeline_transaction is None:
            raise RuntimeError(
                "Prepared preprocessing requires a pipeline transaction."
            )
        if not isinstance(application_boundary, PreparedCommandBoundary):
            raise TypeError("application_boundary must be PreparedCommandBoundary")
        if isinstance(command, PreprocessCommand):
            operation = PreprocessOperation(command.operation)
            if operation is PreprocessOperation.SET_MONTAGE:
                raise TypeError(
                    f"{operation.value} does not use prepared preprocessing."
                )
        elif not isinstance(command, CreateEpochCommand):
            raise TypeError("Invalid command for prepared preprocessing")
        training_boundary = self._pipeline_transaction.begin_downstream_replacement()
        training_startup_snapshot = (
            self._pipeline_transaction.capture_training_startup_snapshot()
        )
        pipeline_snapshot = self._pipeline_transaction.capture()
        return PreprocessMutationPlan.capture(
            command,
            application=application_boundary,
            training=training_boundary,
            training_startup_snapshot=training_startup_snapshot,
            pipeline_snapshot=pipeline_snapshot,
        )

    def prepare_command(
        self,
        plan: PreprocessMutationPlan,
    ) -> PreparedPreprocessCommand:
        """Transform captured EEG holders without touching the active Study."""
        if not isinstance(plan, PreprocessMutationPlan):
            raise TypeError("plan must be PreprocessMutationPlan")
        prepared_data: PreparedChannelSelection | PreparedPreprocessData
        handler_result: HandlerResult
        if isinstance(plan.command, PreprocessCommand):
            operation = PreprocessOperation(plan.command.operation)
            if operation in {
                PreprocessOperation.CHANNEL_SELECTION,
                PreprocessOperation.SELECT_CHANNELS,
            }:
                channels = self._require(plan.command.channels, "channels")
                prepared_data = self.dataset.prepare_channel_selection(
                    channels,
                    source_data=plan.pipeline_snapshot.loaded_data,
                )
                handler_result = f"Selected {len(channels)} channel(s)."
            else:
                prepared_data, handler_result = self._prepare_preprocess(
                    plan.command,
                    source_data=plan.pipeline_snapshot.preprocessed_data,
                )
        else:
            prepared_data, handler_result = self._prepare_epoch(
                plan.command,
                state=plan.application.state,
                source_data=plan.pipeline_snapshot.preprocessed_data,
            )
        if isinstance(prepared_data, PreparedChannelSelection):
            inputs = plan.pipeline_snapshot.loaded_data
            outputs = prepared_data.selected_data
        else:
            inputs = plan.pipeline_snapshot.preprocessed_data
            outputs = prepared_data.data
        # A compound command or deferred normalization can add several history rows.
        for source, recording in zip(inputs, outputs, strict=True):
            if isinstance(recording, Raw) and isinstance(source, Raw):
                recording.record_preprocess_command(source, plan.command)
        message, diagnostics = unpack_handler_result(handler_result)
        return PreparedPreprocessCommand.create(
            plan=plan,
            prepared_data=prepared_data,
            message=message,
            diagnostics=diagnostics,
        )

    def commit_prepared_command(
        self,
        prepared: PreparedPreprocessCommand,
    ) -> HandlerResult:
        """Revalidate captured pipeline identity and publish one short commit."""
        if not isinstance(prepared, PreparedPreprocessCommand):
            raise TypeError("prepared must be PreparedPreprocessCommand")
        if self._pipeline_transaction is None:
            raise RuntimeError(
                "Prepared preprocessing commit requires a pipeline transaction."
            )
        plan = prepared.plan
        current_pipeline = self._pipeline_transaction.capture()
        if (
            PipelineStateIdentity.from_snapshot(current_pipeline)
            != plan.pipeline_identity
        ):
            raise PreconditionError(
                "EEG pipeline state changed while preprocessing was prepared. "
                "Review the current data and retry.",
                diagnostics={
                    "code": "stale_prepared_preprocess",
                    "stale_prepared_preprocess": True,
                    "state_preserved": True,
                },
            )

        expected_source_identity = (
            plan.pipeline_identity.loaded_data
            if isinstance(prepared.prepared_data, PreparedChannelSelection)
            else plan.pipeline_identity.preprocessed_data
        )
        if prepared.prepared_data.source_identity != expected_source_identity:
            raise PreconditionError(
                "Prepared EEG source identity no longer matches the active pipeline.",
                diagnostics={
                    "code": "stale_prepared_preprocess",
                    "stale_prepared_preprocess": True,
                    "state_preserved": True,
                },
            )

        def publish() -> None:
            if isinstance(prepared.prepared_data, PreparedChannelSelection):
                self.dataset.commit_prepared_channel_selection(prepared.prepared_data)
            else:
                self.preprocess.commit_prepared(prepared.prepared_data)
                if isinstance(plan.command, CreateEpochCommand) and self._project_epoch:
                    self._project_epoch()

        trainer_retired = self._pipeline_transaction.commit_pipeline_replacement(
            plan.training,
            publish=publish,
            training_snapshot=plan.training_startup_snapshot,
            pipeline_snapshot=plan.pipeline_snapshot,
        )
        return prepared.message, {
            **prepared.diagnostics,
            "trainer_cleared": trainer_retired,
        }

    def handle_preprocess(self, command: Command) -> HandlerResult:
        if not isinstance(command, PreprocessCommand):
            raise TypeError("Invalid command for preprocess")
        operation = PreprocessOperation(command.operation)
        if operation == PreprocessOperation.SET_MONTAGE:
            montage_name = self._require(command.montage_name, "montage_name")
            raise ConfirmationRequiredError(
                "set_montage requires UI confirmation and remains on the "
                f"app confirmation path for '{montage_name}'.",
            )
        raise ValueError(f"Unsupported preprocess operation: {operation}")

    def _prepare_preprocess(
        self,
        command: PreprocessCommand,
        *,
        source_data: Sequence[Any],
    ) -> tuple[PreparedPreprocessData, HandlerResult]:
        """Prepare one non-raw preprocessing command without publication."""
        operation = PreprocessOperation(command.operation)
        if operation == PreprocessOperation.BANDPASS:
            low_freq = self._require(command.low_freq, "low_freq")
            high_freq = self._require(command.high_freq, "high_freq")
            self._validate_bandpass(low_freq, high_freq)
            self._require_frequency_below_nyquist(
                source_data=source_data,
                operation=operation,
                frequency=high_freq,
                message_prefix="Band-pass filtering up to",
                cutoff_label="high cutoff",
                diagnostic_code="bandpass_high_frequency_at_or_above_nyquist",
            )
            notch_freqs = [command.notch_freq] if command.notch_freq else None
            return (
                self.preprocess.prepare(
                    source_data,
                    PreprocessStep(
                        "Filtering EEG recordings",
                        preprocessor.Filtering,
                        (low_freq, high_freq, notch_freqs),
                    ),
                ),
                f"Applied bandpass filter: {low_freq}-{high_freq} Hz.",
            )
        if operation == PreprocessOperation.NOTCH:
            freq = self._require(command.notch_freq, "notch_freq")
            self._require_frequency_below_nyquist(
                source_data=source_data,
                operation=operation,
                frequency=freq,
                message_prefix="Notch filtering at",
                cutoff_label="notch frequency",
                diagnostic_code="notch_frequency_at_or_above_nyquist",
            )
            return (
                self.preprocess.prepare(
                    source_data,
                    PreprocessStep(
                        "Filtering EEG recordings",
                        preprocessor.Filtering,
                        (None, None, [freq]),
                    ),
                ),
                f"Applied notch filter: {freq} Hz.",
            )
        if operation == PreprocessOperation.RESAMPLE:
            rate = self._require(command.rate, "rate")
            self._validate_resampling_rate(rate)
            return (
                self.preprocess.prepare(source_data, _resample_step(rate)),
                f"Resampled data to {rate} Hz.",
            )
        if operation == PreprocessOperation.NORMALIZE:
            method = self._require(command.method, "method")
            return (
                self.preprocess.prepare(source_data, _normalize_step(method)),
                self._normalization_result(str(method), source_data),
            )
        if operation == PreprocessOperation.REREFERENCE:
            ref_channels: str | list[str]
            if command.channels:
                ref_channels = command.channels
                method = ", ".join(command.channels)
            else:
                method = self._require(command.method, "method")
                ref_channels = "average" if method == "average" else [method]
            return (
                self.preprocess.prepare(source_data, _rereference_step(ref_channels)),
                f"Applied reference: {method}.",
            )
        if operation == PreprocessOperation.STANDARD:
            low_freq = command.low_freq if command.low_freq is not None else 4
            high_freq = command.high_freq if command.high_freq is not None else 40
            self._validate_bandpass(low_freq, high_freq)
            if command.rate is not None:
                self._validate_resampling_rate(command.rate)
            reference: str | list[str] | None = None
            if command.channels:
                is_average = (
                    len(command.channels) == 1
                    and command.channels[0].lower() == "average"
                )
                reference = "average" if is_average else list(command.channels)
            following: list[PreprocessStep] = []
            if command.notch_freq:
                following.append(
                    PreprocessStep(
                        "Applying EEG notch filter",
                        preprocessor.Filtering,
                        (None, None, [command.notch_freq]),
                    )
                )
            if command.rate:
                following.append(_resample_step(command.rate))
            if reference:
                following.append(_rereference_step(reference))
            if command.method:
                following.append(_normalize_step(command.method))
            prepared = self.preprocess.prepare(
                source_data,
                PreprocessStep(
                    "Applying EEG bandpass filter",
                    preprocessor.Filtering,
                    (low_freq, high_freq),
                ),
                *following,
            )
            if command.method:
                message, diagnostics = self._normalization_result(
                    command.method, source_data
                )
                return prepared, (
                    f"Standard preprocessing applied. {message}",
                    diagnostics,
                )
            return prepared, "Standard preprocessing applied."
        raise ValueError(
            f"Unsupported prepared preprocess operation: {operation.value}"
        )

    @staticmethod
    def _validate_bandpass(low_freq: float, high_freq: float) -> None:
        low = finite_float_or_none(low_freq)
        high = finite_float_or_none(high_freq)
        if low is None or high is None or not 0 <= low < high:
            raise PreconditionError(
                "Band-pass cutoffs must be finite and satisfy "
                "0 <= low_freq < high_freq."
            )

    @staticmethod
    def _validate_resampling_rate(rate: float) -> None:
        frequency = finite_float_or_none(rate)
        if frequency is None or frequency <= 0:
            raise PreconditionError(
                "Resampling requires a finite rate greater than zero."
            )

    @staticmethod
    def _lowest_reliable_sampling_rate(source_data: Sequence[Any]) -> float | None:
        reliable_rates: list[float] = []
        for data in source_data:
            getter = getattr(data, "get_sfreq", None)
            if not callable(getter):
                continue
            with suppress(Exception):
                sampling_rate = finite_float_or_none(getter())
                if sampling_rate is not None and sampling_rate > 0:
                    reliable_rates.append(sampling_rate)
        return min(reliable_rates, default=None)

    @classmethod
    def _require_frequency_below_nyquist(
        cls,
        *,
        source_data: Sequence[Any],
        operation: PreprocessOperation,
        frequency: Any,
        message_prefix: str,
        cutoff_label: str,
        diagnostic_code: str,
    ) -> None:
        sampling_rate = cls._lowest_reliable_sampling_rate(source_data)
        requested_frequency = finite_float_or_none(frequency)
        if (
            sampling_rate is None
            or requested_frequency is None
            or requested_frequency < sampling_rate / 2
        ):
            return
        nyquist = sampling_rate / 2
        raise PreconditionError(
            f"{message_prefix} {requested_frequency:g} Hz cannot run because the "
            f"lowest sampling rate is {sampling_rate:g} Hz (Nyquist limit "
            f"{nyquist:g} Hz). Use a {cutoff_label} below {nyquist:g} Hz. If "
            "this data was resampled, reset preprocessing, apply "
            f"{operation.value.replace('_', '-')} filtering before resampling, "
            "then resample again.",
            diagnostics={
                "code": diagnostic_code,
                "operation": operation.value,
                "requested_frequency": requested_frequency,
                "sampling_rate": sampling_rate,
                "nyquist": nyquist,
                "state_preserved": True,
            },
        )

    def _prepare_epoch(
        self,
        command: CreateEpochCommand,
        *,
        state: ApplicationStateSnapshot,
        source_data: Sequence[Any],
    ) -> tuple[PreparedPreprocessData, HandlerResult]:
        """Validate and materialize epochs against the admitted state snapshot."""
        preprocessed_data = list(source_data)
        handoff, epoch_context = self.build_epoch_setup(
            state,
            source_data=preprocessed_data,
        )
        event_ids = self._event_ids_for_epoch_command(command, handoff=handoff)
        self._enforce_epoch_confirmation(
            command,
            epoch_context=epoch_context,
            effective_event_ids=event_ids,
        )
        resource_check = ResourceChecker.check_epoch_materialization_safe(
            preprocessed_data,
            selected_event_names=event_ids,
            tmin=command.t_min,
            tmax=command.t_max,
        )
        if resource_check.blocking or resource_check.risk_level == RISK_UNKNOWN:
            raise PreconditionError(
                resource_check.message,
                diagnostics={
                    "resource_preflight": resource_check.to_diagnostics(),
                },
            )
        boundary_summary = summarize_epoch_boundaries(
            preprocessed_data,
            event_ids,
            tmin=command.t_min,
            tmax=command.t_max,
        )
        event_label_aliases_by_source = self._event_label_aliases_by_source(
            handoff,
            preprocessed_data,
        )
        boundary_diagnostics = boundary_summary.to_diagnostics()
        if boundary_summary.excluded_event_count:
            if boundary_summary.remaining_event_count <= 0:
                raise PreconditionError(
                    "The selected epoch window exceeds recording bounds for every "
                    "selected event. Shorten the EEG epoch window before continuing.",
                    diagnostics={"epoch_boundary_check": boundary_diagnostics},
                )
            if boundary_summary.excluded_ratio > EPOCH_BOUNDARY_AUTO_EXCLUDE_MAX_RATIO:
                raise PreconditionError(
                    "The selected epoch window would exclude "
                    f"{boundary_summary.excluded_event_count} of "
                    f"{boundary_summary.selected_event_count} selected events "
                    "because they are too close to a recording boundary. Shorten "
                    "the epoch window or review the selected events.",
                    diagnostics={"epoch_boundary_check": boundary_diagnostics},
                )
        prepared = self.preprocess.prepare(
            source_data,
            PreprocessStep(
                "Creating EEG epochs",
                preprocessor.TimeEpoch,
                (
                    command.baseline,
                    event_ids,
                    command.t_min,
                    command.t_max,
                    bool(boundary_summary.excluded_event_count),
                ),
                {"event_label_aliases_by_source": event_label_aliases_by_source},
            ),
            lock_dataset=True,
        )
        message = f"Created EEG epochs from {command.t_min}s to {command.t_max}s."
        diagnostics: dict[str, Any] = {
            "epoch_boundary_check": boundary_diagnostics,
        }
        if boundary_summary.excluded_event_count:
            message += (
                f" Excluded {boundary_summary.excluded_event_count} boundary "
                "event(s) that could not contain the complete window."
            )
        applied = self._applied_deferred_normalization_count_for(prepared.data)
        if not applied and not boundary_summary.excluded_event_count:
            return prepared, message
        if not applied:
            return prepared, (message, diagnostics)
        diagnostics.update(
            {
                "normalization_scope": NORMALIZATION_SCOPE,
                "deferred_normalization_applied_count": applied,
                "recording_statistics_used": False,
            }
        )
        return prepared, (message, diagnostics)

    def epoch_dialog_context(
        self, publication: ApplicationViewPublication, *, changing: bool
    ) -> EpochDialogContext:
        """Build a dialog only from the admitted publication and its EEG recordings."""
        capability = publication.effective_capabilities.get(CommandName.CREATE_EPOCH)
        if changing or not publication.usable:
            return EpochDialogContext.unavailable(
                reason=(
                    publication.public_unavailable_reason
                    or EPOCH_DIALOG_CONTEXT_UNAVAILABLE_MESSAGE
                ),
                capability=capability,
                publication_generation=publication.generation,
            )
        state = publication.state
        if (
            not isinstance(state, ApplicationStateSnapshot)
            or state.state_reliable is not True
            or state.read_errors
            or not isinstance(state.interpretation, InterpretationStateSnapshot)
        ):
            return EpochDialogContext.unavailable(
                capability=capability,
                publication_generation=publication.generation,
            )
        handoff, setup = self.build_epoch_setup(
            state,
            source_data=self.preprocess.get_preprocessed_data_list(),
        )
        return EpochDialogContext(
            capability=capability,
            epoch_handoff=handoff,
            epoch_setup=setup,
            publication_generation=publication.generation,
            usable=True,
            unavailable_reason=None,
        )

    def build_epoch_setup(
        self,
        state: ApplicationStateSnapshot,
        *,
        source_data: list[Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build the one validated epoch setup used by dialog and execution."""
        handoff = self._epoch_handoff_from_state(state)
        epoch_context = build_epoching_context(
            source_data,
            epoch_handoff=handoff,
        )
        require_epoch_context_available(epoch_context)
        return handoff, epoch_context

    def _event_ids_for_epoch_command(
        self,
        command: CreateEpochCommand,
        *,
        handoff: dict[str, Any],
    ) -> list[str] | dict[str, int] | None:
        if not handoff:
            return command.event_ids
        defaults = [
            str(item)
            for item in handoff.get("default_epoch_events", [])
            if str(item).strip()
        ]
        blockers = [
            str(item)
            for item in handoff.get("supervised_blockers", [])
            if str(item).strip()
        ]
        event_ids = command.event_ids
        if event_ids is None and blockers:
            raise PreconditionError("; ".join(blockers))
        if event_ids is None and defaults:
            return defaults
        if not defaults or not event_ids or not isinstance(event_ids, (list, dict)):
            return event_ids

        targets = reviewed_event_targets(
            defaults,
            self._normalized_event_label_aliases(handoff.get("event_label_aliases")),
        )
        missing = [str(key) for key in event_ids if str(key) not in targets]
        if missing and handoff.get("supervised_ready"):
            raise PreconditionError(
                "EEG epoch target is not in the reviewed import labels: "
                + ", ".join(missing)
                + ".",
            )
        if isinstance(event_ids, dict):
            return {
                name: int(value)
                for key, value in event_ids.items()
                for name in targets.get(str(key), [str(key)])
            }
        return list(
            dict.fromkeys(
                name for key in event_ids for name in targets.get(str(key), [str(key)])
            )
        )

    def _enforce_epoch_confirmation(
        self,
        command: CreateEpochCommand,
        *,
        epoch_context: Mapping[str, Any],
        effective_event_ids: list[str] | dict[str, int] | None,
    ) -> None:
        requirement = build_epoch_confirmation_requirement(
            epoch_context,
            t_min=command.t_min,
            t_max=command.t_max,
            event_ids=(
                command.event_ids
                if command.event_ids is not None
                else effective_event_ids
            ),
        )
        if requirement is None:
            return
        if hmac.compare_digest(
            str(command.confirmation_receipt or ""),
            str(requirement["receipt"]),
        ):
            return
        error = ConfirmationRequiredError(requirement["message"])
        error.diagnostics["confirmation_requirement"] = requirement
        raise error

    @classmethod
    def _epoch_handoff_from_state(
        cls,
        state: ApplicationStateSnapshot,
    ) -> dict[str, Any]:
        """Validate one already-admitted immutable application state."""

        if not isinstance(state, ApplicationStateSnapshot):
            raise cls._epoch_handoff_precondition("invalid_state")
        read_errors = state.read_errors
        if not isinstance(read_errors, list) or any(
            not isinstance(error, str) for error in read_errors
        ):
            raise cls._epoch_handoff_precondition("invalid_state")
        if state.state_reliable is not True or read_errors:
            raise cls._epoch_handoff_precondition("state_unreliable")
        if not isinstance(state.interpretation, InterpretationStateSnapshot):
            raise cls._epoch_handoff_precondition("invalid_state")
        try:
            return validated_epoch_handoff(state.interpretation.epoch_handoff)
        except (TypeError, ValueError) as exc:
            raise cls._epoch_handoff_precondition("invalid_handoff") from exc

    @staticmethod
    def _epoch_handoff_precondition(reason: str) -> PreconditionError:
        return PreconditionError(
            "Creating EEG epochs is unavailable because workflow state could not "
            "be verified.",
            diagnostics={"epoch_handoff_error": reason},
        )

    @classmethod
    def _event_label_aliases_by_source(
        cls,
        handoff: dict[str, Any],
        preprocessed_data: list[Any],
    ) -> list[dict[str, str]] | None:
        """Resolve reviewed class names without flattening per-run semantics."""
        global_aliases = cls._normalized_event_label_aliases(
            handoff.get("event_label_aliases"),
        )
        aliases_by_source: list[dict[str, str]] = []
        source_semantics_resolved: list[bool] = []
        for data in preprocessed_data:
            source_aliases: dict[str, str] | None = None
            getter = getattr(data, "get_runtime_detail", None)
            if callable(getter):
                try:
                    hint = getter(EPOCH_HINT_KEY)
                except Exception as exc:
                    if handoff.get("run_dependent_mapping") is True:
                        raise PreconditionError(
                            "Creating EEG epochs is unavailable because reviewed "
                            "per-recording class labels could not be read."
                        ) from exc
                else:
                    if isinstance(hint, Mapping) and "event_label_aliases" in hint:
                        source_aliases = cls._normalized_event_label_aliases(
                            hint.get("event_label_aliases"),
                        )
            aliases_by_source.append(
                dict(source_aliases if source_aliases is not None else global_aliases)
            )
            source_semantics_resolved.append(
                bool(aliases_by_source[-1])
                or cls._source_events_are_already_semantic(data, handoff)
            )

        if handoff.get("run_dependent_mapping") is True and any(
            not resolved for resolved in source_semantics_resolved
        ):
            raise PreconditionError(
                "Creating EEG epochs is unavailable because reviewed per-recording "
                "class labels are incomplete. Review each run's event meanings again."
            )
        if not any(aliases_by_source):
            return None
        return aliases_by_source

    @staticmethod
    def _source_events_are_already_semantic(
        data: Any,
        handoff: Mapping[str, Any],
    ) -> bool:
        reviewed_labels = {
            str(label).strip()
            for label in handoff.get("usable_class_labels", [])
            if str(label).strip()
        }
        if not reviewed_labels:
            return False
        try:
            _events, event_id = data.get_event_list()
        except Exception:
            return False
        if not isinstance(event_id, Mapping):
            return False
        source_event_names = {
            str(name).strip() for name in event_id if str(name).strip()
        }
        unresolved_targets = {
            str(name).strip()
            for name in handoff.get("default_epoch_events", [])
            if str(name).strip() and str(name).strip() not in reviewed_labels
        }
        return bool(source_event_names & reviewed_labels) and not bool(
            source_event_names & unresolved_targets
        )

    @staticmethod
    def _normalized_event_label_aliases(value: object) -> dict[str, str]:
        if not isinstance(value, Mapping):
            return {}
        aliases: dict[str, str] = {}
        for raw_event, display_label in value.items():
            event_name = str(raw_event).strip()
            label_name = str(display_label).strip()
            if event_name and label_name and event_name != label_name:
                aliases[event_name] = label_name
        return aliases

    @staticmethod
    def _normalization_result(
        method: str,
        data_list: Sequence[Any],
    ) -> tuple[str, dict[str, Any]]:
        raw_count = sum(bool(data.is_raw()) for data in data_list)
        epoch_count = len(data_list) - raw_count
        display_method = method[:1].upper() + method[1:]
        if raw_count and epoch_count:
            message = (
                f"Normalization using {method} was applied to {epoch_count} "
                f"epoched item(s) and queued for {raw_count} raw item(s)."
            )
        elif raw_count:
            message = (
                f"{display_method} normalization will be applied independently "
                "to each EEG epoch when epochs are created."
            )
        else:
            message = (
                f"Normalized data using {method} independently within each EEG epoch."
            )
        return (
            message,
            {
                "normalization_method": method,
                "normalization_scope": NORMALIZATION_SCOPE,
                "raw_requests_deferred": raw_count,
                "epoched_items_normalized": epoch_count,
                "recording_statistics_used": False,
            },
        )

    @staticmethod
    def _applied_deferred_normalization_count_for(
        data_list: Sequence[Any],
    ) -> int:
        applied = 0
        for data in data_list:
            get_detail = getattr(data, "get_runtime_detail", None)
            if not callable(get_detail):
                continue
            detail = get_detail(NORMALIZATION_RUNTIME_KEY)
            if (
                isinstance(detail, dict)
                and detail.get("status") == "applied"
                and detail.get("requested_on") == "raw"
                and detail.get("scope") == NORMALIZATION_SCOPE
            ):
                applied += 1
        return applied

    @staticmethod
    def _require(value: Any, name: str) -> Any:
        if value is None:
            raise PreconditionError(f"{name} is required.")
        return value
