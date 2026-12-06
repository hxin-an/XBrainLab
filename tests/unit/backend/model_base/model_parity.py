"""Shared numerical checks for the bundled and installed Braindecode providers."""

import importlib

import torch


def resolve_model_class(module_name, class_name, *, bundled):
    package = (
        "XBrainLab.backend.model_base.legacy_braindecode" if bundled else "braindecode"
    )
    return getattr(
        importlib.import_module(f"{package}.models.{module_name}"), class_name
    )


def copy_upstream_weights(upstream, legacy):
    upstream_state = upstream.state_dict()
    legacy_state = legacy.state_dict()
    assert list(legacy_state) == list(upstream_state)
    assert {
        key: (tuple(value.shape), value.dtype) for key, value in legacy_state.items()
    } == {
        key: (tuple(value.shape), value.dtype) for key, value in upstream_state.items()
    }
    legacy.load_state_dict(upstream_state, strict=True)


def assert_same_output(upstream, legacy, inputs):
    with torch.inference_mode():
        expected = upstream(inputs)
        actual = legacy(inputs)

    torch.testing.assert_close(actual, expected, rtol=1e-6, atol=1e-7)


def assert_finite_backward(model, inputs):
    loss = model(inputs).square().mean()
    loss.backward()

    gradients = [
        parameter.grad for parameter in model.parameters() if parameter.requires_grad
    ]
    assert gradients
    finite_gradients = [gradient for gradient in gradients if gradient is not None]
    assert finite_gradients
    assert all(torch.isfinite(gradient).all() for gradient in finite_gradients)
