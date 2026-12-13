"""Real GUI-command configuration survives export and executable Python replay."""

import numpy as np
import pytest
import torch

from tests.integration import script_study as scripts
from XBrainLab.backend.application.commands import (
    ConfigureTrainingCommand,
    SaliencyCommand,
    TrainCommand,
)
from XBrainLab.backend.application.training_snapshot import training_option_snapshot


def test_partial_settings_and_pretraining_saliency_survive_replay(tmp_path):
    with scripts.analysis() as (original, service):
        scripts.ready_for_training(original, tmp_path)
        scripts.split_trials(original)
        scripts.execute(service, ConfigureTrainingCommand(model_name="EEGNet"))
        with scripts.analysis(scripts.export(service)) as (_, second):
            state = second.get_state().training
            assert (
                state.has_model
                and not state.has_training_option
                and not state.has_trainer
            )

        scripts.execute(
            service,
            ConfigureTrainingCommand(
                epoch=3,
                batch_size=2,
                learning_rate=0.002,
                optimizer="Adam",
                optimizer_params={"betas": (0.8, 0.97)},
                seed=12,
                save_checkpoints_every=1,
                evaluation_option="Best validation loss",
                early_stopping_enabled=True,
                early_stopping_patience=2,
                early_stopping_min_delta=0.01,
                class_weight_mode="custom",
                custom_class_weights={"left": 1.5, "right": 2.0},
                device="cpu",
                output_dir=str(tmp_path / "options"),
            ),
        )
        scripts.execute(
            service,
            SaliencyCommand(
                params={
                    "methods": ["SmoothGrad"],
                    "profile": "advanced",
                    "SmoothGrad": {
                        "nt_samples": 2,
                        "nt_samples_batch_size": 1,
                        "stdevs": 0.07,
                    },
                }
            ),
        )
        with scripts.analysis(scripts.export(service)) as (_, second):
            assert not second.get_state().training.has_trainer
            assert (
                second.get_state().visualization.saliency_params
                == service.get_state().visualization.saliency_params
            )
            assert training_option_snapshot(
                second.training_runtime.resource_context().training_option
            ) == training_option_snapshot(
                service.training_runtime.resource_context().training_option
            )

        scripts.execute(service, TrainCommand(confirmed=True, interactive=False))
        with scripts.analysis(scripts.export(service)) as (_, second):
            actual = second.get_state().visualization
            expected = service.get_state().visualization
            assert actual.saliency_params == expected.saliency_params
            assert (
                actual.post_training_saliency.phase
                == expected.post_training_saliency.phase
            )
            assert actual.saliency_coverage == expected.saliency_coverage


def test_training_settings_without_a_model_do_not_select_one_on_replay(tmp_path):
    with scripts.analysis() as (session, service):
        scripts.ready_for_training(session, tmp_path)
        scripts.execute(
            service,
            ConfigureTrainingCommand(
                epoch=2,
                batch_size=4,
                learning_rate=0.01,
                seed=23,
                device="cpu",
                output_dir=str(tmp_path / "draft"),
            ),
        )
        with scripts.analysis(scripts.export(service)) as (_, second):
            trained = second.get_state().training
            assert not trained.has_model and not trained.has_trainer
            assert (
                trained.training_option == service.get_state().training.training_option
            )


@pytest.mark.parametrize("append_before_gradient", [False, True])
def test_weights_retained_saliency_and_next_model_replay(
    tmp_path, append_before_gradient
):
    with scripts.analysis() as (session, service):
        scripts.ready_for_training(session, tmp_path)
        assert service.execute(ConfigureTrainingCommand(model_name="EEGNet")).ok
        model = service.training_runtime.resource_context().model_holder
        assert model is not None and session.study.epoch_data is not None
        weights = tmp_path / "initial.pt"
        torch.save(
            model.get_model(session.study.epoch_data.get_model_args()).state_dict(),
            weights,
        )
        session.train(
            model="EEGNet",
            pretrained_weight_path=weights,
            epochs=1,
            batch_size=2,
            learning_rate=0.002,
            seed=10,
            device="cpu",
            output_dir=tmp_path / "trained",
        )
        session.compute_saliency(
            methods=["SmoothGrad"],
            method_params={"SmoothGrad": {"nt_samples": 2, "stdevs": 0.02}},
        )
        if append_before_gradient:
            session.start_training()
        session.compute_saliency(methods=["Gradient"])
        assert service.execute(ConfigureTrainingCommand(model_name="SCCNet")).ok
        with scripts.analysis(scripts.export(service)) as (replay, second):
            original, restored = service.get_state(), second.get_state()
            assert restored.training.model_name == original.training.model_name
            assert replay.evaluation_metrics() == session.evaluation_metrics()
            assert (
                restored.visualization.saliency_coverage
                == original.visualization.saliency_coverage
            )
            actual = second.training_runtime.training_plan_holders()[0]
            expected = service.training_runtime.training_plan_holders()[0]
            assert actual.model_holder.pretrained_weight_path == str(weights)
            recorded = expected.get_plans()[0].eval_record
            repeated = actual.get_plans()[0].eval_record
            assert (
                repeated.saliency_method_parameters
                == recorded.saliency_method_parameters
            )
            for label, values in recorded.gradient.items():
                np.testing.assert_array_equal(repeated.gradient[label], values)
            for label, values in recorded.smoothgrad.items():
                np.testing.assert_array_equal(repeated.smoothgrad[label], values)
