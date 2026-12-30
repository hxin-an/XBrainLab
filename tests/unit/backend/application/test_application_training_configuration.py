"""Application boundary: training configuration behavior."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _positive_epoch_data,
    _prepare_saved_training_split,
    _publish_mock_training_identity,
    _valid_model_holder,
    _valid_training_option,
)
from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
)
from XBrainLab.backend.application import (
    ApplicationService,
    CommandName,
    ConfigureTrainingCommand,
    ErrorType,
    ResetPreprocessCommand,
    TrainCommand,
)
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.application.owned_work import (
    OwnedWorkPhase,
)
from XBrainLab.backend.application.resource_guard import (
    TrainingResourcePreviewRequest,
    TrainingResourcePreviewResult,
    TrainingResourceRefinement,
)
from XBrainLab.backend.application.training_submission import (
    attach_training_submission_provenance,
)
from XBrainLab.backend.study import Study


@pytest.fixture
def service() -> Iterator[ApplicationService]:
    with closing(ApplicationService(Study())) as instance:
        yield instance


def _publish_epochs(service: ApplicationService):
    service.study.data_manager.epoch_data = _positive_epoch_data()
    service.get_state()
    return service.get_view_publication()


def _cpu_preview_request(publication) -> TrainingResourcePreviewRequest:
    return TrainingResourcePreviewRequest(
        request_generation=1,
        publication_generation=publication.generation,
        model_name=None,
        model_params={},
        device="cpu",
        batch_size=16,
        optimizer="Adam",
    )


def _hold_cpu_preview(
    service: ApplicationService, timeout: float, *, unknown: bool = False
):
    """Delay returning the CPU estimate until the caller has changed the study."""
    started, release = Event(), Event()
    coordinator = service.training_resource_preview
    estimate = coordinator._estimate

    def hold(draft, context):
        result = estimate(draft, context)
        started.set()
        assert release.wait(timeout)
        if unknown:
            return replace(result, estimated_vram_bytes=1024, risk_level="unknown")
        return result

    coordinator._estimate = hold
    return started, release


def test_training_recommendation_previews_model_family_without_committing_model(
    service: ApplicationService,
):
    with patch(
        "XBrainLab.backend.application.training_service.get_model_spec",
        side_effect=AssertionError(
            "recommendation preview must not resolve or instantiate a model"
        ),
    ) as model_lookup:
        recommendation = service.get_training_recommendation(
            prospective_model_name="braindecode.eegconformer",
            prospective_model_params={},
        )

    assert recommendation.recommended_values.epochs == 40
    assert recommendation.recommended_values.learning_rate == 0.0003
    assert recommendation.recommended_values.optimizer == "AdamW"
    assert service.get_state().training.model_name is None
    model_lookup.assert_not_called()


def test_training_model_signal_context_is_detached_from_epoch_state(
    service: ApplicationService,
):
    source = {
        "n_classes": 4,
        "channels": 22,
        "samples": 256,
        "sfreq": 128.0,
        "chs_info": [],
    }
    epoch = _positive_epoch_data()
    epoch.get_model_args = lambda: source
    service.study.data_manager.epoch_data = epoch

    context = service.get_training_model_signal_context()

    assert context == source
    assert context is not source
    assert service.get_view_publication().state.training.model_name is None


def test_training_recommendation_previews_device_in_backend_owned_context(
    service: ApplicationService,
):
    fingerprints = []
    for device in ("cpu", "cuda:0"):
        recommendation = service.get_training_recommendation(
            prospective_model_name="braindecode.deep4net",
            prospective_model_params={"n_filters_time": 25},
            prospective_device=device,
        )
        assert recommendation.recommended_values.batch_size == 8
        assert not any("GPU memory" in warning for warning in recommendation.warnings)
        fingerprints.append(recommendation.context_fingerprint)
    assert fingerprints[0] != fingerprints[1]
    assert service.get_state().training.model_name is None


def test_training_resource_preview_is_typed_generation_bound_and_non_mutating(
    service: ApplicationService,
):
    publication = service.get_view_publication()
    request = _cpu_preview_request(publication)

    with pytest.raises(ApplicationError, match="requires prepared EEG epochs"):
        service.get_training_resource_preview(request)
    assert service.get_view_publication() == publication

    stale = replace(request, request_generation=2, publication_generation=999)
    with pytest.raises(ApplicationError, match="Training context changed"):
        service.get_training_resource_preview(stale)


def test_training_resource_preview_begin_is_nonblocking_and_exactly_owned(
    service: ApplicationService,
) -> None:
    publication = _publish_epochs(service)
    request = _cpu_preview_request(publication)

    estimate_started, release_estimate = _hold_cpu_preview(
        service, THREAD_WATCHDOG_SECONDS
    )
    ticket = service.begin_training_resource_preview(request)
    assert estimate_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    snapshot = service.training_resource_preview_background_work_snapshot()

    assert ticket.done is False
    active = service.get_owned_operation(ticket.operation_id)
    assert active.kind.value == "training_resource_preview"
    assert active.phase is OwnedWorkPhase.RUNNING
    assert snapshot["remaining_workers"] == 1
    assert snapshot["alive_workers"] == 1
    assert snapshot["active_jobs"] == 1

    service.request_shutdown_fence()
    release_estimate.set()
    with pytest.raises(ApplicationError, match="closing"):
        ticket.result(timeout=THREAD_WATCHDOG_SECONDS)
    assert service.get_owned_operation(ticket.operation_id).phase is (
        OwnedWorkPhase.CANCELLED
    )
    assert service.training_resource_preview.wait_for_idle(
        timeout=THREAD_WATCHDOG_SECONDS
    )
    assert service.release_shutdown_fence() is True

    retried = service.begin_training_resource_preview(
        replace(request, request_generation=2)
    )
    assert retried.result(timeout=THREAD_WATCHDOG_SECONDS).request_generation == 2
    assert service.get_owned_operation(retried.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )


def _small_eegnet():
    return ConfigureTrainingCommand(
        model_name="EEGNet",
        model_params={"f1": 2, "f2": 4, "d": 1},
        epoch=2,
        batch_size=2,
        learning_rate=0.001,
        optimizer="Adam",
        device="cpu",
    )


def test_lazy_training_service_import_configures_after_epoch_preparation(
    service: ApplicationService,
) -> None:
    publication = _publish_epochs(service)

    assert "training_commands" not in vars(service)

    configured = service.execute(
        _small_eegnet(),
        expected_publication_generation=publication.generation,
    )

    assert configured.ok is True
    assert configured.state.training.model_name == "EEGNet (XBrainLab)"
    assert configured.state.training.training_option is not None
    assert configured.state.training.training_option["batch_size"] == 2
    assert "training_commands" in vars(service)


def test_configure_training_rejects_early_stopping_without_proven_validation(
    service: ApplicationService,
) -> None:
    result = service.execute(
        replace(
            _small_eegnet(),
            evaluation_option="Best validation loss",
            early_stopping_enabled=True,
        )
    )

    assert result.failed is True
    assert "Early stopping requires a validation split" in result.message
    assert service.study.training_manager.training_option is None


def test_training_resource_preview_rejects_epoch_mutation_after_estimation(
    service: ApplicationService,
) -> None:
    failures: list[BaseException] = []
    service.study.data_manager.loaded_data_list = [
        _minimal_raw(Path("/tmp/training-preview-stale.fif"))
    ]
    publication = _publish_epochs(service)
    request = _cpu_preview_request(publication)

    estimate_started, release_estimate = _hold_cpu_preview(service, 2.0, unknown=True)

    def query_preview() -> None:
        try:
            service.get_training_resource_preview(request)
        except BaseException as exc:
            failures.append(exc)

    query = Thread(target=query_preview, name="test-training-preview-client")
    query.start()
    assert estimate_started.wait(timeout=2.0)

    reset = service.execute(ResetPreprocessCommand(confirmed=True))
    assert reset.ok is True
    assert reset.state.epoch.available is False
    release_estimate.set()
    query.join(timeout=2.0)

    assert not query.is_alive()
    assert len(failures) == 1
    assert isinstance(failures[0], ApplicationError)
    assert "Training context changed" in str(failures[0])


@pytest.mark.parametrize(
    "submit_receipt", [False, True], ids=["coincidental-match", "accepted-refinement"]
)
def test_only_receipted_adjustment_survives_configure_snapshot_and_reopen(
    service: ApplicationService,
    submit_receipt,
):
    publication = _publish_epochs(service)
    request = _cpu_preview_request(publication)
    refinement = TrainingResourceRefinement.batch_size(
        requested=16,
        refined=4,
    )
    service.training_resource_preview._estimate = lambda draft, _context: (
        TrainingResourcePreviewResult(
            request_generation=draft.request_generation,
            publication_generation=draft.publication_generation,
            requested_batch_size=draft.batch_size,
            suggested_batch_size=4,
            estimated_vram_bytes=1024,
            available_vram_bytes=2048,
            risk_level="warning",
            vram_known=True,
            warning="Batch size was resource-adjusted." if submit_receipt else None,
            refinement=refinement,
        )
    )

    preview = service.get_training_resource_preview(request)
    assert preview.refinement == refinement
    assert preview.receipt is not None
    command = ConfigureTrainingCommand(
        epoch=3, batch_size=4, learning_rate=0.001, optimizer="Adam", device="cpu"
    )
    if submit_receipt:
        command = attach_training_submission_provenance(
            command, frozenset(), resource_preview_receipt=preview.receipt
        )
    configured = service.execute(
        command, expected_publication_generation=publication.generation
    )
    assert configured.ok is True
    for recommendation in (
        configured.state.training.recommendation,
        service.get_training_recommendation(),
    ):
        assert recommendation is not None
        assert recommendation.values.batch_size == 4
        assert (
            recommendation.provenance["batch_size"].value == "resource_adjusted"
        ) is submit_receipt


def test_get_training_recommendation_does_not_touch_payload_or_resource_queries(
    service: ApplicationService,
):
    class UnreadableDataset:
        @property
        def epoch_data(self):
            pytest.fail("Recommendation reached the live EEG payload")

        def get_epoch_data(self):
            return self.epoch_data

    service.study.data_manager.datasets = [UnreadableDataset()]
    publication = service.get_view_publication()
    targets = (
        "XBrainLab.backend.application.resource_guard.ResourceChecker.check_training_config_safe",
        "XBrainLab.backend.application.resource_guard.ResourceChecker.get_gpu_vram_status",
        "XBrainLab.backend.application.resource_guard.estimate_training_resources",
        "XBrainLab.backend.training.model_holder.ModelHolder.get_model",
        "XBrainLab.backend.application.training_service.get_model_spec",
    )
    with ExitStack() as stack:
        guards = [
            stack.enter_context(
                patch(
                    target,
                    side_effect=AssertionError(f"Recommendation called {target}"),
                )
            )
            for target in targets
        ]
        recommendation = service.get_training_recommendation()

    assert recommendation.is_starting_point is True
    assert service.get_view_publication().revision == publication.revision
    for guard in guards:
        guard.assert_not_called()


def _train_capability(*, n_times, sfreq, model_name="EEGNet", **dataset):
    with closing(ApplicationService(Study())) as instance:
        state = instance.get_state()
    ready_for_train = replace(
        state,
        epoch=replace(
            state.epoch, available=True, exists=True, n_times=n_times, sfreq=sfreq
        ),
        dataset=replace(
            state.dataset,
            available=True,
            count=1,
            **dataset,
        ),
        training=replace(
            state.training,
            has_model=True,
            model_name=model_name,
            model_params={},
            has_training_option=True,
        ),
        active_dataset=replace(
            state.active_dataset,
            has_raw_data=True,
            has_epoch_data=True,
            has_datasets=True,
            has_saved_split=True,
        ),
        active_training=replace(
            state.active_training,
            has_model=True,
            has_training_option=True,
        ),
    )

    return build_capability_policy(ready_for_train).get(CommandName.TRAIN)


def test_train_capability_blocks_short_epoch_for_selected_model():
    train = _train_capability(
        n_times=100, sfreq=250, active_split_summary={"audit": {"issues": []}}
    )
    assert train.available is False
    assert any("EEGNet needs at least" in reason for reason in train.reasons)


@pytest.mark.parametrize("provider", ["Braindecode", "Local recovery"])
def test_train_rechecks_model_selected_before_short_epochs(provider):
    train = _train_capability(
        n_times=167,
        sfreq=128,
        model_name=f"DeepSleepNet ({provider})",
        active_split_summary={"audit": {"issues": []}},
    )
    assert not train.available
    assert any("200 samples" in reason for reason in train.reasons)


def test_custom_window_rejection_preserves_previous_model(service):
    epoch = _positive_epoch_data()
    epoch.get_model_args = lambda: {"samples": 167, "sfreq": 128.0, "channels": 4}
    service.study.data_manager.epoch_data = epoch
    service.get_state()
    command = ConfigureTrainingCommand(
        model_name="legacy.braindecode.fblightconvnet",
        model_params={"win_len": 125},
    )
    accepted = service.execute(command)
    assert accepted.ok, accepted.message
    before = service.get_state().training
    rejected = service.execute(replace(command, model_params={"win_len": 500}))
    assert not rejected.ok
    assert "500 samples" in rejected.message
    assert service.get_state().training == before


def test_train_capability_blocks_split_audit_errors():
    train = _train_capability(
        n_times=512,
        sfreq=128,
        split_spec_saved=True,
        last_split_attempt={
            "status": "failed",
            "audit": {
                "issues": [
                    {
                        "severity": "error",
                        "message": "train split is missing class label(s) 1.",
                    }
                ]
            },
        },
    )
    assert train.available is False
    assert (
        "Resolve dataset split audit before training: train split is missing "
        "class label(s) 1."
    ) in train.reasons


def test_train_resource_warning_is_returned_before_training_starts(
    service: ApplicationService, monkeypatch
):
    option = _valid_training_option(batch_size=4)
    _prepare_saved_training_split(service)
    service.study.training_manager.apply_configuration(
        model_holder=_valid_model_holder(), training_option=option
    )
    start_training = MagicMock(return_value=1)
    monkeypatch.setattr(service.training, "start_training", start_training)
    monkeypatch.setattr(
        "XBrainLab.backend.application.resource_guard.available_ram_bytes",
        # The tiny split with a parameter-free Identity model needs 2,040 B.
        lambda: 3_000,
    )

    warning = service.execute(TrainCommand(confirmed=True))

    assert warning.failed is True
    assert warning.error_type == ErrorType.CONFIRMATION_REQUIRED
    assert warning.diagnostics["resource_preflight"]["risk_level"] == "warning"
    receipt = warning.diagnostics["resource_preflight"]["confirmation_token"]
    assert receipt
    start_training.assert_not_called()

    _publish_mock_training_identity(service)
    continued = service.execute(
        TrainCommand(
            confirmed=True,
            resource_preflight_confirmed=True,
            resource_preflight_token=receipt,
        ),
    )

    assert continued.ok is True
    assert continued.diagnostics["resource_preflight"]["risk_level"] == "warning"
    start_training.assert_called_once()
