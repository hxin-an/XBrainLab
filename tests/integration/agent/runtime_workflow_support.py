"""Local launch and real training command inputs for Assistant workflow tests."""

from scripts.validation.training_evidence_fixture import (
    prepare_training_dataset_ready_state,
    write_training_ready_raw_fif,
)
from tests.assistant_runtime import local_launch_spec
from XBrainLab.backend.application import (
    ApplyMontageCommand,
    ConfigureTrainingCommand,
    TrainCommand,
    get_application_service,
)
from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
    AssistantRuntimeSnapshot,
)
from XBrainLab.llm.agent.turn import (
    AssistantGenerationDispatchAcknowledgement,
    AssistantGenerationDispatchPhase,
    AssistantGenerationRequest,
)
from XBrainLab.llm.agent.worker import AgentWorker
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.runtime_selection import (
    AssistantRuntimeLaunchSpec,
)


def local_test_launch_spec() -> AssistantRuntimeLaunchSpec:
    model_id = LLMConfig.default_local_model_id()
    config = LLMConfig(model_name=model_id)
    return local_launch_spec(config, "Local runtime ready.")


def emit_runtime_ready(worker, launch_spec: AssistantRuntimeLaunchSpec) -> None:
    worker.runtime_snapshot_changed.emit(
        AssistantRuntimeSnapshot(
            phase=AssistantRuntimePhase.READY,
            initialized=True,
            backend_mode=launch_spec.backend_mode,
            model_id=launch_spec.model_id,
            activation_id=launch_spec.activation_id,
        )
    )


def acknowledge_generation(worker, generation_id):
    for phase in (
        AssistantGenerationDispatchPhase.ACCEPTED,
        AssistantGenerationDispatchPhase.STARTED,
    ):
        worker.generation_dispatch_acknowledged.emit(
            AssistantGenerationDispatchAcknowledgement(
                generation_id=generation_id, phase=phase
            )
        )


class OfflineWorker(AgentWorker):
    """Acknowledge dispatch without loading a model. Tests provide the reply."""

    def initialize_agent(self, launch_spec: AssistantRuntimeLaunchSpec) -> None:
        pass

    def reinitialize_agent(self, launch_spec: AssistantRuntimeLaunchSpec) -> None:
        pass

    def generate_from_messages(self, request: AssistantGenerationRequest) -> None:
        acknowledge_generation(self, request.generation_id)


def synthetic_montage():
    return ApplyMontageCommand(
        channels=["C3", "C4", "Cz", "Pz"],
        positions=[
            (-0.06, 0.0, 0.04),
            (0.06, 0.0, 0.04),
            (0.0, 0.04, 0.08),
            (0.0, -0.08, 0.02),
        ],
        montage_name="synthetic-4ch",
    )


def start_cpu_training(study, tmp_path, *, epochs=1):
    """Start an owned CPU job; the test must await or cancel the returned operation."""
    source = write_training_ready_raw_fif(tmp_path / "training_raw.fif")
    prepared = prepare_training_dataset_ready_state(study, source, tmp_path / "output")
    assert prepared["ok"], prepared["commands"]
    service = get_application_service(study)
    for command in (
        ConfigureTrainingCommand(
            model_name="EEGNet",
            epoch=epochs,
            batch_size=2,
            learning_rate=0.001,
            device="cpu",
            seed=43,
            output_dir=str(tmp_path / "output"),
        ),
        synthetic_montage(),
    ):
        result = service.execute(command)
        assert result.ok, result.message
    command = TrainCommand(confirmed=True, interactive=True)
    operation = service.begin_owned_operation(command)
    result = service.execute(command, operation_id=operation.operation_id)
    assert result.ok, result.message
    return operation.operation_id
