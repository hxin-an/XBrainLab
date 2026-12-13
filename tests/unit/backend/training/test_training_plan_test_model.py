from threading import Event

import numpy as np
import pytest
import torch
from captum.attr import NoiseTunnel, Saliency
from torch.utils.data import DataLoader, TensorDataset

from XBrainLab.backend.exceptions import StaleSaliencyUpdateError
from XBrainLab.backend.model_base.EEGNet import EEGNet
from XBrainLab.backend.saliency import attribution
from XBrainLab.backend.training.evaluator import Evaluator
from XBrainLab.backend.training.training_plan import to_holder


@pytest.mark.parametrize("shuffle", [True, False])
def test_to_holder(shuffle):
    device = "cpu"
    length = 3000
    X = np.arange(length).reshape(-1, 1)
    y = np.arange(length)

    bs = 128
    indices = np.arange(length)
    dataloader = to_holder(X, y, indices, device, bs, shuffle, seed=7)

    # Perform assertions
    assert isinstance(dataloader, DataLoader)
    assert dataloader.batch_size == bs

    sample_x, sample_y = next(iter(dataloader))
    assert sample_x.dtype == torch.float32
    assert sample_y.dtype == torch.int64
    sequence = torch.arange(bs, dtype=torch.float32).reshape(-1, 1)
    if shuffle:
        with pytest.raises(AssertionError):
            torch.testing.assert_close(sample_x, sequence)
    else:
        torch.testing.assert_close(sample_x, sequence)


def test_to_holder_empty():
    X = np.array([])
    y = np.array([])
    indices = np.array([])
    device = "cpu"
    bs = 128
    shuffle = True
    assert to_holder(X, y, indices, device, bs, shuffle, seed=7) is None


@pytest.fixture
def identity_predictions():
    """Four one-hot classes with the first three labels deliberately shifted."""
    prediction = np.arange(4).repeat(5)
    labels = prediction.copy()
    labels[:3] = 1
    data = np.eye(4)[prediction]
    loader = to_holder(data, labels, np.arange(len(labels)), "cpu", 2, seed=7)
    model = torch.nn.Linear(4, 4)
    with torch.no_grad():
        model.weight.copy_(torch.eye(4))
        model.bias.zero_()
    return model, loader, labels, prediction


def test_model_metrics_include_misclassified_trials(identity_predictions):
    model, loader, labels, prediction = identity_predictions
    metrics = Evaluator.evaluate_metrics(model, loader, torch.nn.CrossEntropyLoss())
    assert set(metrics) == {"loss", "accuracy", "auc"}
    assert metrics["accuracy"] == 85
    # One logit equals 1. Correct predictions subtract one from log(sum(exp)).
    assert metrics["loss"] == pytest.approx(
        np.log(np.e + 3) - np.mean(labels == prediction)
    )


def test_eval_model(identity_predictions):
    model, dataloader, y, full_y = identity_predictions
    model.eval()
    saliency_params = {
        "SmoothGrad": {"nt_samples": 1, "stdevs": 0.1},
        "SmoothGrad_Squared": {"nt_samples": 1, "stdevs": 0.1},
        "VarGrad": {"nt_samples": 1, "stdevs": 0.1},
    }

    result = attribution.evaluate_with_saliency(model, dataloader, saliency_params)
    assert not model.training
    np.testing.assert_array_equal(result.label, y)
    np.testing.assert_array_equal(result.output.argmax(axis=-1), full_y)
    for store in (
        result.gradient,
        result.gradient_input,
        result.smoothgrad,
        result.smoothgrad_sq,
        result.vargrad,
    ):
        assert set(store) == set(range(model.out_features))
        for label, values in store.items():
            assert values.shape == (np.count_nonzero(y == label), model.out_features)
            assert np.isfinite(values).all()
    assert result.saliency_method_parameters == {
        "Gradient": {},
        "Gradient * Input": {},
        **{
            method: {**params, "nt_samples_batch_size": None}
            for method, params in saliency_params.items()
        },
    }
    assert set(result.saliency_noise_seeds) == set(saliency_params)
    assert len(set(result.saliency_noise_seeds.values())) == 1


@pytest.mark.parametrize(
    "methods", [["Gradient"], ["Gradient * Input"], ["Gradient", "Gradient * Input"]]
)
def test_saliency_targets_each_sample_ground_truth_label(methods):
    inputs = torch.tensor([[1.0, 2.0, -3.0], [-2.0, 3.0, 1.0], [4.0, -1.0, 2.0]])
    labels = torch.tensor([0, 1, 1])
    model = _SignedLinearModel()
    loader = DataLoader(TensorDataset(inputs, labels), batch_size=2)
    record = attribution.evaluate_with_saliency(model, loader, {"_methods": methods})

    np.testing.assert_array_equal(record.label, labels.numpy())
    np.testing.assert_array_equal(record.output, model(inputs).numpy())
    expected_gradient = np.array(
        [[1.0, -2.0, 0.5], [-1.0, 2.0, -0.5], [-1.0, 2.0, -0.5]]
    )
    for method, store, expected in (
        ("Gradient", record.gradient, expected_gradient),
        ("Gradient * Input", record.gradient_input, expected_gradient * inputs.numpy()),
    ):
        if method in methods:
            for label in (0, 1):
                np.testing.assert_allclose(
                    store[label], expected[labels.numpy() == label]
                )
        else:
            assert store == {}
    assert record.smoothgrad == record.smoothgrad_sq == record.vargrad == {}
    assert record.saliency_method_parameters == {method: {} for method in methods}
    assert record.saliency_noise_seeds == {}


def test_eegnet_saliency_matches_captum_with_outer_no_grad():
    torch.manual_seed(20260907)
    inputs = torch.randn(5, 4, 128)
    labels = torch.tensor([0, 1, 2, 0, 1])
    model = EEGNet(3, 4, 128, 64.0, f1=2, f2=4, d=1).eval()
    expected = (
        Saliency(model)
        .attribute(
            inputs.clone().requires_grad_(True),
            target=labels.tolist(),
            abs=False,
        )
        .numpy()
    )
    with torch.no_grad():
        outputs = model(inputs).numpy()
        record = attribution.evaluate_with_saliency(
            model,
            DataLoader(TensorDataset(inputs, labels), batch_size=2),
            {"_methods": ["Gradient", "Gradient * Input"]},
        )
    np.testing.assert_allclose(record.output, outputs, rtol=1e-5, atol=1e-7)
    for label in range(3):
        mask = labels.numpy() == label
        np.testing.assert_allclose(
            record.gradient[label], expected[mask], rtol=1e-5, atol=1e-7
        )
        np.testing.assert_allclose(
            record.gradient_input[label],
            (expected * inputs.numpy())[mask],
            rtol=1e-5,
            atol=1e-7,
        )
    assert all(parameter.grad is None for parameter in model.parameters())


@pytest.mark.parametrize("cancel_after_forward", [0, 1, 2])
def test_saliency_cancellation_does_not_start_later_batches_or_methods(
    cancel_after_forward,
):
    model = _SignedLinearModel()
    inputs = torch.ones(8, 3)
    labels = torch.arange(8) % 2
    loader = DataLoader(TensorDataset(inputs, labels), batch_size=2)
    cancelled = Event()
    forwards = []
    if cancel_after_forward == 0:
        cancelled.set()

    def request_cancel(_model, _inputs, _output):
        forwards.append(True)
        if len(forwards) == cancel_after_forward:
            cancelled.set()

    hook = model.register_forward_hook(request_cancel)
    try:
        with pytest.raises(StaleSaliencyUpdateError):
            attribution.evaluate_with_saliency(
                model,
                loader,
                {"_methods": ["Gradient", "SmoothGrad", "VarGrad"]},
                should_cancel=cancelled.is_set,
            )
    finally:
        hook.remove()
    assert len(forwards) == cancel_after_forward


def test_saliency_non_cancelled_callback_preserves_all_numeric_outputs():
    model = _SignedLinearModel()
    inputs = torch.tensor(
        [[1.0, 2.0, -3.0], [-2.0, 3.0, 1.0], [4.0, -1.0, 2.0], [2.0, 1.0, 3.0]]
    )
    labels = torch.tensor([0, 1, 1, 0])
    params = {
        "_methods": [
            "Gradient",
            "Gradient * Input",
            "SmoothGrad",
            "SmoothGrad_Squared",
            "VarGrad",
        ]
    }
    records = []
    for kwargs in ({}, {"should_cancel": lambda: False}):
        torch.manual_seed(20260923)
        records.append(
            attribution.evaluate_with_saliency(
                model,
                DataLoader(TensorDataset(inputs, labels), batch_size=2),
                params,
                **kwargs,
            )
        )
    before, after = records
    np.testing.assert_array_equal(before.label, after.label)
    np.testing.assert_array_equal(before.output, after.output)
    for name in (
        "gradient",
        "gradient_input",
        "smoothgrad",
        "smoothgrad_sq",
        "vargrad",
    ):
        for label in (0, 1):
            np.testing.assert_array_equal(
                getattr(before, name)[label], getattr(after, name)[label]
            )
    assert before.saliency_method_parameters == after.saliency_method_parameters
    assert before.saliency_noise_seeds == after.saliency_noise_seeds


class _SignedLinearModel(torch.nn.Module):
    def forward(self, inputs):
        score = inputs[:, 0] - (2 * inputs[:, 1]) + (0.5 * inputs[:, 2])
        return torch.stack((score, -score), dim=1)


class _SignedQuadraticModel(torch.nn.Module):
    def forward(self, inputs):
        score = (inputs * inputs).sum(dim=1)
        return torch.stack((score, -score), dim=1)


def _single_sample_loader(inputs: torch.Tensor) -> DataLoader:
    generator = torch.Generator().manual_seed(99)
    return DataLoader(
        TensorDataset(inputs, torch.tensor([0])),
        batch_size=1,
        generator=generator,
    )


def test_noise_tunnel_saliency_preserves_signed_base_gradient():
    inputs = torch.tensor([[0.2, -0.3, 0.4]], dtype=torch.float32)
    record = attribution.evaluate_with_saliency(
        _SignedLinearModel(),
        _single_sample_loader(inputs),
        {
            "_methods": ["SmoothGrad", "SmoothGrad_Squared"],
            "SmoothGrad": {"nt_samples": 4, "stdevs": 0.2},
            "SmoothGrad_Squared": {"nt_samples": 4, "stdevs": 0.2},
        },
    )

    np.testing.assert_allclose(
        record.smoothgrad[0],
        np.array([[1.0, -2.0, 0.5]], dtype=np.float32),
    )
    np.testing.assert_allclose(
        record.smoothgrad_sq[0],
        np.array([[1.0, 4.0, 0.25]], dtype=np.float32),
    )


def test_vargrad_uses_variance_of_signed_gradients():
    inputs = torch.tensor([[0.0, 0.2, -0.1]], dtype=torch.float32)
    params = {"nt_samples": 64, "stdevs": 0.5}

    torch.manual_seed(1234)
    record = attribution.evaluate_with_saliency(
        _SignedQuadraticModel(),
        _single_sample_loader(inputs),
        {"_methods": ["VarGrad"], "VarGrad": params},
    )

    torch.manual_seed(1234)
    expected_signed = NoiseTunnel(Saliency(_SignedQuadraticModel())).attribute(
        inputs.clone().requires_grad_(True),
        target=[0],
        nt_type="vargrad",
        abs=False,
        **params,
    )
    torch.manual_seed(1234)
    absolute_gradient_variance = NoiseTunnel(
        Saliency(_SignedQuadraticModel())
    ).attribute(
        inputs.clone().requires_grad_(True),
        target=[0],
        nt_type="vargrad",
        **params,
    )

    np.testing.assert_allclose(record.vargrad[0], expected_signed.numpy())
    assert not np.allclose(record.vargrad[0], absolute_gradient_variance.numpy())
