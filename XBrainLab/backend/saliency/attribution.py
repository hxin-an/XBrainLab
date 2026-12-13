"""Compute requested EEG attribution methods on the selected run and split."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np
import torch
import torch.utils.data as torch_data
from captum.attr import NoiseTunnel, Saliency

from ..exceptions import StaleSaliencyUpdateError
from ..training.record.eval import EvalRecord
from ..training.utils import (
    model_device,
    move_batch_to_model_device,
    require_finite_array,
    require_finite_tensor,
)
from .artifact_integrity import normalize_saliency_method_parameters
from .methods import ADVANCED_SALIENCY_METHODS, ALL_SALIENCY_METHODS


def _noise_seed(model: torch.nn.Module) -> int:
    """Capture the active generator seed before NoiseTunnel attribution."""
    device = model_device(model)
    if getattr(device, "type", None) == "cuda":
        return int(torch.cuda.initial_seed())
    return int(torch.initial_seed())


def selected_saliency_methods(saliency_params: dict) -> set[str]:
    value = saliency_params.get("_methods")
    if value is None:
        value = saliency_params.get("methods")

    if isinstance(value, str):
        raw_methods = [value]
    elif isinstance(value, (list, tuple, set)):
        raw_methods = list(value)
    else:
        return set(ALL_SALIENCY_METHODS)

    valid_methods = set(ALL_SALIENCY_METHODS)
    selected = {str(method).strip() for method in raw_methods}
    selected &= valid_methods
    return selected or valid_methods


def _captum_output_to_numpy(value: Any) -> np.ndarray:
    """Return the first tensor attribution as a CPU numpy array."""
    if isinstance(value, tuple):
        value = value[0]
    result = value.detach().cpu().numpy()
    require_finite_array(
        result,
        context="Saliency attribution",
    )
    return result


def evaluate_with_saliency(
    model: torch.nn.Module,
    data_loader: torch_data.DataLoader,
    saliency_params: dict,
    *,
    evaluation_split: str = "unknown",
    should_cancel: Callable[[], bool] | None = None,
) -> EvalRecord:
    """Evaluate model and compute saliency maps using multiple attribution methods.

    Computes Gradient, Gradient*Input, SmoothGrad, SmoothGrad Squared,
    and VarGrad saliency maps for each batch in the data loader.

    Args:
        model: The PyTorch model to evaluate (should be in eval mode).
        data_loader: DataLoader providing input-label pairs.
        saliency_params: Dictionary of parameters for each saliency method,
            keyed by method name (e.g., ``'SmoothGrad'``,
            ``'SmoothGrad_Squared'``, ``'VarGrad'``).
        evaluation_split: Source split recorded with the result.
        should_cancel: Existing job cancellation predicate, checked between
            batches and methods; an in-flight Torch/Captum call completes.

    Returns:
        An :class:`EvalRecord` containing labels, outputs, and per-class
        saliency maps for all attribution methods.

    """

    def check_cancelled() -> None:
        # Reuse the holder/manager's cancellation authority. An in-flight
        # Torch/Captum call is not preempted, but no later work is started.
        if should_cancel is not None and should_cancel():
            raise StaleSaliencyUpdateError

    check_cancelled()
    model.eval()

    selected_methods = selected_saliency_methods(saliency_params)
    compute_gradient = "Gradient" in selected_methods
    compute_gradient_input = "Gradient * Input" in selected_methods
    compute_any_gradient = compute_gradient or compute_gradient_input
    noise_types = {
        "SmoothGrad": "smoothgrad",
        "SmoothGrad_Squared": "smoothgrad_sq",
        "VarGrad": "vargrad",
    }
    active_noise = {
        method: kind
        for method, kind in noise_types.items()
        if method in selected_methods
    }
    effective_parameters: dict[str, dict[str, Any]] = {
        method: normalize_saliency_method_parameters(
            method,
            saliency_params.get(method),
        )
        for method in selected_methods
    }
    noise_seed = _noise_seed(model) if active_noise else None

    output_list = []
    label_list = []

    by_class: dict[str, dict[int, list[np.ndarray]]] = {
        method: {} for method in selected_methods
    }

    noise_tunnel_inst = NoiseTunnel(Saliency(model)) if active_noise else None

    previous_axes = None
    for inputs, labels in data_loader:
        check_cancelled()
        batch_inputs, batch_labels = move_batch_to_model_device(
            model,
            inputs,
            labels,
        )
        with torch.set_grad_enabled(compute_any_gradient):
            if compute_any_gradient:
                batch_inputs.requires_grad_(True)
            outputs = model(batch_inputs)
            require_finite_tensor(
                outputs,
                context="Saliency evaluation model output",
            )
            check_cancelled()
            if compute_any_gradient:
                # Reuse the logits graph for signed true-label attribution.
                selected_outputs = outputs.gather(1, batch_labels[:, None]).sum()
                batch_gradient = _captum_output_to_numpy(
                    torch.autograd.grad(selected_outputs, batch_inputs)[0]
                )

        output_list.append(outputs.detach().cpu().numpy())
        label_list.append(batch_labels.detach().cpu().numpy())

        if selected_methods:
            batch_inputs.requires_grad_(True)
        batch: dict[str, np.ndarray] = {}

        if compute_any_gradient:
            if compute_gradient:
                batch["Gradient"] = batch_gradient
            if compute_gradient_input:
                batch_inputs_array = batch_inputs.detach().cpu().numpy()
                batch["Gradient * Input"] = np.multiply(
                    batch_inputs_array, batch_gradient
                )
        if noise_tunnel_inst is not None:
            target_labels = label_list[-1].tolist()
            for method, noise_type in active_noise.items():
                check_cancelled()
                result = noise_tunnel_inst.attribute(
                    batch_inputs,
                    target=target_labels,
                    nt_type=noise_type,
                    abs=False,
                    **effective_parameters[method],
                )
                batch[method] = _captum_output_to_numpy(result)

        # Keep evaluation order within each true label. Store only class rows,
        # so even a large record never needs a full mixed-class attribution copy.
        # Empty classes need one template. A new dtype or axis layout must
        # still participate in NumPy's promotion and concatenation checks.
        axes = {
            method: (values.dtype, values.shape[1:]) for method, values in batch.items()
        }
        same_axes = axes == previous_axes
        for index in range(outputs.shape[-1]):
            mask = label_list[-1] == index
            if same_axes and not mask.any():
                continue
            for method in batch:
                by_class[method].setdefault(index, []).append(batch[method][mask])
        previous_axes = axes
        batch.clear()

    check_cancelled()
    labels = np.concatenate(label_list)
    outputs = np.concatenate(output_list)
    stores: dict[str, dict[int, np.ndarray]] = {}
    for method, classes in by_class.items():
        stores[method] = {}
        for index, parts in classes.items():
            stores[method][index] = (
                parts[0] if len(parts) == 1 else np.concatenate(parts)
            )
            parts.clear()

    return EvalRecord(
        labels,
        outputs,
        stores.get("Gradient", {}),
        stores.get("Gradient * Input", {}),
        stores.get("SmoothGrad", {}),
        stores.get("SmoothGrad_Squared", {}),
        stores.get("VarGrad", {}),
        evaluation_split=evaluation_split,
        saliency_method_parameters=effective_parameters,
        saliency_noise_seeds=(
            {
                method: noise_seed
                for method in selected_methods
                if method in ADVANCED_SALIENCY_METHODS and noise_seed is not None
            }
        ),
    )
