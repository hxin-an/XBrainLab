"""Exercise the public script training APIs against real model and evaluator output."""

from pathlib import Path

import pytest

from tests.integration.pipeline.test_application_service_fif_visualization_smoke import (
    _write_command_spine_fif,
)
from XBrainLab import Session
from XBrainLab.backend.application.commands import (
    CreateEpochCommand,
    SaveDatasetSplitCommand,
)
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.application.saliency_render import (
    SaliencyPlanIdentity,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
)
from XBrainLab.backend.training.evaluator import Evaluator
from XBrainLab.backend.training.record import EvalRecord


def _ready_for_training(session: Session, root: Path) -> None:
    source = root / "motor_raw.fif"
    _write_command_spine_fif(source)
    session.import_data(
        source,
        choices={
            "label_carrier": "embedded_events",
            "internal_event_selection": {
                "label_event_codes": ["left", "right"],
                "class_map": {"left": "left", "right": "right"},
            },
        },
        confirmed=True,
    )
    service = get_application_service(session.study)
    for command in (
        CreateEpochCommand(t_min=0.0, t_max=1.3, event_ids=["left", "right"]),
        SaveDatasetSplitCommand(test_ratio=0.25, val_ratio=0.25),
    ):
        result = service.execute(command)
        assert result.ok, result.message


def test_python_training_metrics_and_saliency_match_persisted_eegnet_run(
    tmp_path, monkeypatch
):
    session = Session()
    output = tmp_path / "training"
    try:
        _ready_for_training(session, tmp_path)
        session.train(
            model="EEGNet (XBrainLab)",
            epochs=1,
            batch_size=2,
            learning_rate=0.001,
            optimizer="Adam",
            device="cpu",
            seed=42,
            output_dir=output,
        )
        records = list(output.rglob("record"))
        assert len(records) == 1
        saved = EvalRecord.load(str(records[0].parent))
        assert saved is not None
        expected = saved.get_per_class_metrics()
        metrics = session.evaluation_metrics(fold=1, run=1, split="test")
        assert metrics == expected
        assert metrics["macro_avg"]["support"] == len(saved.label) == 3
        metrics[0].clear()
        assert session.evaluation_metrics() == expected
        for split, count in (("Train", 6), ("Validation", 3)):
            assert (
                session.evaluation_metrics(split=split)["macro_avg"]["support"] == count
            )
        with pytest.raises(ApplicationError):
            session.evaluation_metrics(run=2)
        with pytest.raises(ApplicationError):
            session.evaluation_metrics(fold=2)
        session.compute_saliency(methods=["Gradient", "Gradient * Input"])
        service = get_application_service(session.study)
        generation = service.get_view_publication().generation
        for method in ("Gradient", "Gradient * Input"):
            data = service.get_saliency_render(
                SaliencyRenderRequest(
                    publication_generation=generation,
                    run=SaliencyRunIdentity(SaliencyPlanIdentity(0), 0),
                    method=method,
                )
            ).data
            assert set(data.saliency_by_class) == {0, 1}
            assert all(array.size for array in data.saliency_by_class.values())
        assert session.evaluation_metrics() == expected

        def fail_evaluation(*_args, **_kwargs):
            raise RuntimeError("injected evaluator failure")

        monkeypatch.setattr(Evaluator, "evaluate_with_saliency", fail_evaluation)
        with pytest.raises(ApplicationError):
            session.compute_saliency(methods=["SmoothGrad"])
        assert session.evaluation_metrics() == expected
    finally:
        session.close()


def test_python_analysis_requires_trained_data_and_uses_gui_numbers(tmp_path):
    session = Session()
    try:
        with pytest.raises(ApplicationError, match="training"):
            session.compute_saliency(methods=["Gradient"])
        with pytest.raises(ApplicationError, match="training"):
            session.evaluation_metrics()
        for fold, run in ((0, 1), (1, False), (1.5, 1)):
            with pytest.raises(ValueError, match="Fold and Run"):
                session.evaluation_metrics(fold=fold, run=run)
        with pytest.raises(ApplicationError):
            session.train(
                model="EEGNet",
                epochs=1,
                batch_size=2,
                learning_rate=0.001,
                output_dir=tmp_path,
            )
        assert not list(tmp_path.rglob("record"))
    finally:
        session.close()


def test_resource_preflight_prevents_script_training(tmp_path, monkeypatch):
    session = Session()
    try:
        _ready_for_training(session, tmp_path)
        monkeypatch.setattr(
            "XBrainLab.backend.application.resource_guard.available_ram_bytes",
            lambda: 1,
        )
        with pytest.raises(ApplicationError) as caught:
            session.train(
                model="EEGNet",
                epochs=1,
                batch_size=2,
                learning_rate=0.001,
                device="cpu",
                output_dir=tmp_path / "blocked",
            )
        assert (
            caught.value.diagnostics["resource_preflight"]["risk_level"] == "blocking"
        )
        assert not list(tmp_path.rglob("record"))
    finally:
        session.close()
