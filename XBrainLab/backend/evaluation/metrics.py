"""Classification metrics for saved predictions."""

import numpy as np


def calculate_confusion(output: np.ndarray, label: np.ndarray) -> np.ndarray:
    """Calculate the confusion matrix from model outputs and ground truth labels.

    Args:
        output: Model output array of shape ``(n, num_classes)``.
        label: Ground truth label array of shape ``(n,)``.

    Returns:
        A confusion matrix of shape ``(num_classes, num_classes)`` where
        entry ``[i][j]`` is the count of samples with true label ``i``
        predicted as label ``j``.

    """
    predicted = output.argmax(axis=1)
    class_count = output.shape[1]
    count_type = np.uint64 if len(label) > np.iinfo(np.uint32).max else np.uint32
    confusion = np.zeros((class_count, class_count), dtype=count_type)
    for true_class in range(class_count):
        confusion[true_class] = np.bincount(
            predicted[label == true_class], minlength=class_count
        )
    return confusion


def per_class_metrics(output: np.ndarray, label: np.ndarray) -> dict:
    """Get per-class precision, recall, f1-score, and support.

    Returns:
        Dictionary where keys are class indices and values are dicts containing:
        'precision', 'recall', 'f1-score', 'support'

    """
    if len(label) == 0:
        raise ValueError(
            "Found empty input array (e.g., `y_true` or `y_pred`) while a "
            "minimum of 1 sample is required."
        )
    confusion = calculate_confusion(output, label)
    correct = confusion.diagonal()
    predicted = confusion.sum(axis=0)
    support = confusion.sum(axis=1)
    # A missing class has zero correct predictions. Dividing by one in that
    # case keeps its score at zero, including in the fixed-class macro mean.
    precision = correct / np.maximum(predicted, 1)
    recall = correct / np.maximum(support, 1)
    f1 = 2.0 * correct / np.maximum(predicted + support, 1)
    metrics: dict[int | str, dict[str, float | int]] = {
        index: {
            "precision": float(precision[index]),
            "recall": float(recall[index]),
            "f1-score": float(f1[index]),
            "support": int(count),
        }
        for index, count in enumerate(support)
    }
    metrics["macro_avg"] = {
        "precision": float(precision.mean()),
        "recall": float(recall.mean()),
        "f1-score": float(f1.mean()),
        "support": int(support.sum()),
    }
    return metrics
