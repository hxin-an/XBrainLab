"""Shared numerical checks for the bundled and installed Braindecode providers."""

import importlib
from copy import deepcopy
from pathlib import Path

import torch


def resolve_model_class(module_name, class_name, *, bundled):
    package = (
        "XBrainLab.backend.model_base.legacy_braindecode" if bundled else "braindecode"
    )
    return getattr(
        importlib.import_module(f"{package}.models.{module_name}"), class_name
    )


def assert_offline(module_name, *extra):
    module = importlib.import_module(
        f"XBrainLab.backend.model_base.legacy_braindecode.models.{module_name}"
    )
    assert module.__file__ is not None
    source = Path(module.__file__).read_text(encoding="utf-8")
    for token in (
        "Hugging Face Hub",
        "HuggingFace",
        "from_pretrained",
        "_hub_mixin_config",
        "hf_hub_download",
        "huggingface_hub",
        "requests.get",
        "push_to_hub",
        "torch.hub",
        "load_state_dict_from_url",
        *extra,
    ):
        assert token not in source, (module_name, token)


def inputs_for(seed, *shape):
    return torch.randn(*shape, generator=torch.Generator().manual_seed(seed))


def four_channel_kwargs(overrides: dict[str, object]) -> dict[str, object]:
    """Give each constructor pair fresh mutable settings, including nested lists."""
    return {"n_chans": 4, "n_outputs": 3, "n_times": 256, **deepcopy(overrides)}


def assert_parity(module_name, class_name, kwargs, inputs, *, seed, **forward):
    upstream_class = resolve_model_class(module_name, class_name, bundled=False)
    legacy_class = resolve_model_class(module_name, class_name, bundled=True)
    torch.manual_seed(seed)
    upstream = upstream_class(**kwargs).eval()
    legacy = legacy_class(**kwargs).eval()

    upstream_state = upstream.state_dict()
    legacy_state = legacy.state_dict()
    assert list(legacy_state) == list(upstream_state)
    assert {
        key: (tuple(value.shape), value.dtype) for key, value in legacy_state.items()
    } == {
        key: (tuple(value.shape), value.dtype) for key, value in upstream_state.items()
    }
    legacy.load_state_dict(upstream_state, strict=True)

    with torch.inference_mode():
        expected = upstream(inputs, **forward)
        actual = legacy(inputs, **forward)

    torch.testing.assert_close(actual, expected, rtol=1e-6, atol=1e-7)


def assert_finite_backward(
    module_name, class_name, kwargs, inputs, *, all_parameters=False, **forward
):
    model = resolve_model_class(module_name, class_name, bundled=True)(**kwargs).train()
    loss = model(inputs, **forward).square().mean()
    loss.backward()

    gradients = [
        parameter.grad for parameter in model.parameters() if parameter.requires_grad
    ]
    assert gradients
    finite_gradients = [gradient for gradient in gradients if gradient is not None]
    assert finite_gradients
    if all_parameters:
        assert len(finite_gradients) == len(gradients)
    assert all(gradient.isfinite().all() for gradient in finite_gradients)
