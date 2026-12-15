import unittest

import numpy as np

from tests.unit.backend.training.plan_fixtures import prediction_record


class TestEvalMetrics(unittest.TestCase):
    def test_per_class_metrics(self):
        labels = np.array([0, 0, 0, 1, 1, 1, 2, 2, 2, 2])
        outputs = np.eye(3)[[0, 0, 1, 1, 1, 2, 2, 2, 2, 0]]
        metrics = prediction_record(labels, outputs).get_per_class_metrics()

        # Each class has one false positive and one false negative.
        self.assertAlmostEqual(metrics[0]["precision"], 2 / 3)
        self.assertAlmostEqual(metrics[0]["recall"], 2 / 3)
        self.assertEqual(metrics[0]["support"], 3)

        # Verify Class 2
        self.assertEqual(metrics[2]["precision"], 0.75)
        self.assertEqual(metrics[2]["recall"], 0.75)
        self.assertEqual(metrics[2]["support"], 4)

        expected_macro_p = (2 / 3 + 2 / 3 + 0.75) / 3
        self.assertAlmostEqual(metrics["macro_avg"]["precision"], expected_macro_p)
        self.assertEqual(metrics["macro_avg"]["support"], 10)

    def test_perfect_classification_metrics_are_one_for_every_class(self):
        labels = np.array([0, 1, 2, 0, 1, 2])
        outputs = np.eye(3)[labels]
        record = prediction_record(labels, outputs)

        metrics = record.get_per_class_metrics()

        for class_index in range(3):
            self.assertEqual(
                metrics[class_index],
                {
                    "precision": 1.0,
                    "recall": 1.0,
                    "f1-score": 1.0,
                    "support": 2,
                },
            )
        self.assertEqual(
            metrics["macro_avg"],
            {
                "precision": 1.0,
                "recall": 1.0,
                "f1-score": 1.0,
                "support": 6,
            },
        )

    def test_asymmetric_errors_have_distinct_precision_recall_and_f1(self):
        # Confusion rows: [2, 1, 1], [0, 1, 1], [0, 1, 0].
        # This separates precision, recall, F1 and macro from weighted averages.
        labels = np.array([0, 0, 0, 0, 1, 1, 2])
        outputs = np.eye(3)[[0, 0, 1, 2, 1, 2, 1]]
        record = prediction_record(labels, outputs)

        metrics = record.get_per_class_metrics()

        expected = {
            0: (1.0, 1 / 2, 2 / 3, 4),
            1: (1 / 3, 1 / 2, 2 / 5, 2),
            2: (0.0, 0.0, 0.0, 1),
            "macro_avg": (4 / 9, 1 / 3, 16 / 45, 7),
        }
        self.assertEqual(set(metrics), set(expected))
        for key, (precision, recall, f1, support) in expected.items():
            with self.subTest(key=key):
                self.assertAlmostEqual(metrics[key]["precision"], precision)
                self.assertAlmostEqual(metrics[key]["recall"], recall)
                self.assertAlmostEqual(metrics[key]["f1-score"], f1)
                self.assertEqual(metrics[key]["support"], support)

    def test_missing_classes_keep_fixed_class_metrics_at_zero(self):
        labels = np.array([0, 0])
        outputs = np.array(
            [
                [1.0, 0.0, 0.0],
                [1.0, 0.0, 0.0],
            ]
        )
        record = prediction_record(labels, outputs)

        metrics = record.get_per_class_metrics()

        self.assertEqual(
            metrics[0],
            {
                "precision": 1.0,
                "recall": 1.0,
                "f1-score": 1.0,
                "support": 2,
            },
        )
        for class_index in (1, 2):
            self.assertEqual(
                metrics[class_index],
                {
                    "precision": 0.0,
                    "recall": 0.0,
                    "f1-score": 0.0,
                    "support": 0,
                },
            )
        self.assertEqual(
            metrics["macro_avg"],
            {
                "precision": 1 / 3,
                "recall": 1 / 3,
                "f1-score": 1 / 3,
                "support": 2,
            },
        )

    def test_empty_labels_preserve_sklearn_input_precondition(self):
        record = prediction_record(np.array([], dtype=int), np.empty((0, 3)))

        with self.assertRaisesRegex(ValueError, "Found empty input array"):
            record.get_per_class_metrics()
