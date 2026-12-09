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
    class_num = output.shape[1]
    confusion = calculate_confusion(output, label)

    metrics: dict[int | str, dict[str, float | int]] = {}
    precision_scores: list[float] = []
    recall_scores: list[float] = []
    f1_scores: list[float] = []
    total_support = 0
    for class_index in range(class_num):
        true_positive = int(confusion[class_index, class_index])
        predicted_count = int(confusion[:, class_index].sum())
        support = int(confusion[class_index].sum())
        precision = true_positive / predicted_count if predicted_count else 0.0
        recall = true_positive / support if support else 0.0
        f1_denominator = predicted_count + support
        f1_score = 2.0 * true_positive / f1_denominator if f1_denominator else 0.0
        metrics[class_index] = {
            "precision": precision,
            "recall": recall,
            "f1-score": f1_score,
            "support": support,
        }
        precision_scores.append(precision)
        recall_scores.append(recall)
        f1_scores.append(f1_score)
        total_support += support

    # Calculate macro average
    metrics["macro_avg"] = {
        "precision": float(np.mean(precision_scores)),
        "recall": float(np.mean(recall_scores)),
        "f1-score": float(np.mean(f1_scores)),
        "support": total_support,
    }

    return metrics
