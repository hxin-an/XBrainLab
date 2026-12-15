"""Journey evidence construction and artifact integrity helpers."""

from __future__ import annotations

import math
from copy import deepcopy
from pathlib import Path
from typing import Any

from scripts.dev.evidence_io import write_json_atomic

from .storage import file_sha256, utc_now


def empty_dataset_evidence(
    dataset: dict[str, Any],
    *,
    source_artifacts: list[dict[str, Any]],
    execution_profile: str,
) -> dict[str, Any]:
    """Create required fields before executing any product command."""
    identity = dataset["identity"]
    workflow = dataset["workflow"]
    model = dict(workflow["training_profiles"][execution_profile])
    model["actual_device"] = None
    return {
        "dataset": {
            "id": dataset["id"],
            "moabb_class": dataset["moabb_class"],
            "moabb_code": dataset["moabb_code"],
            "paradigm": dataset["paradigm"],
            "source_format": dataset["source_format"],
            "source": identity["repository_url"],
            "source_adapter": identity["moabb_adapter_url"],
            "license": identity["license"],
            "dataset_doi": identity["dataset_doi"],
            "paper_doi": identity["paper_doi"],
        },
        "selection": dict(dataset["selection"]),
        "source_artifacts": list(source_artifacts),
        "import": {
            "recipe": {
                "source_path": dataset["import"]["source_path"],
                "source_hint": dataset["import"]["source_hint"],
                "choices": dataset["import"]["choices"],
            },
            "recipe_artifact": None,
            "validation_decision": None,
            "applied": False,
        },
        "preprocessing": [],
        "epoch": dict(workflow["epoch"]),
        "split": dict(workflow["split"]),
        "model": model,
        "seed": int(workflow["seed"]),
        "metrics": {},
        "training_curves": [],
        "quality_acceptance": {
            "specification": deepcopy(workflow["quality_acceptance"]),
            "evaluations": [],
            "passed": False,
            "status": "not_evaluated",
        },
        "quality_evidence_status": "pending",
        "saliency": {
            "methods": list(workflow["saliency"]["methods"]),
            "params": {
                key: value
                for key, value in workflow["saliency"].items()
                if key != "max_artifact_bytes"
            },
            "artifacts": [],
        },
        "screenshots": [],
        "timings": {},
        "command_trace": [],
        "failures": [],
        "claim_boundary": list(dataset["claim_boundary"]),
    }


def artifact_record(path: Path, **metadata: Any) -> dict[str, Any]:
    """Hash an existing artifact; never create placeholder evidence."""
    if not path.is_file():
        raise FileNotFoundError(f"Artifact is missing: {path}")
    return {
        "path": str(path.resolve()),
        "size_bytes": path.stat().st_size,
        "sha256": file_sha256(path),
        **metadata,
    }


def persist_training_curves(
    output_path: Path,
    *,
    training_history: dict[str, Any],
) -> dict[str, Any] | None:
    """Persist actual multi-point history; one-point smoke is not a curve."""
    rows = training_history.get("rows")
    if not has_training_curve(rows):
        return None
    write_json_atomic(
        output_path,
        {
            "schema_version": "1.0.0",
            "created_at": utc_now(),
            "rows": rows,
        },
    )
    return artifact_record(output_path, kind="training_curves")


def showcase_quality_complete(dataset_evidence: dict[str, Any]) -> bool:
    """Require accepted held-out metrics and verified product saliency artifacts."""
    if not dataset_evidence["training_curves"]:
        return False
    if not str(dataset_evidence.get("model", {}).get("actual_device") or ""):
        return False
    if not _reproducibility_verified(dataset_evidence):
        return False
    acceptance = dataset_evidence.get("quality_acceptance", {})
    if not isinstance(acceptance, dict) or acceptance.get("passed") is not True:
        return False
    requested_methods = set(dataset_evidence.get("saliency", {}).get("methods", []))
    artifacts = dataset_evidence.get("saliency", {}).get("artifacts", [])
    verified_methods = {
        artifact.get("method")
        for artifact in artifacts
        if isinstance(artifact, dict)
        and artifact.get("source") == "application_service_saliency_render"
        and _artifact_still_matches(artifact)
    }
    return bool(requested_methods) and requested_methods.issubset(verified_methods)


def _reproducibility_verified(dataset_evidence: dict[str, Any]) -> bool:
    model = dataset_evidence.get("model", {})
    if not isinstance(model, dict):
        return False
    reproducibility = model.get("reproducibility")
    resolved_state = model.get("resolved_training_state")
    training_option = (
        resolved_state.get("training_option")
        if isinstance(resolved_state, dict)
        else None
    )
    base_seed = dataset_evidence.get("seed")
    repeat_count = model.get("repeat", 1)
    if (
        type(base_seed) is not int
        or type(repeat_count) is not int
        or repeat_count < 1
        or not isinstance(reproducibility, dict)
        or not isinstance(training_option, dict)
    ):
        return False
    expected_seeds = [base_seed + index for index in range(repeat_count)]
    return (
        reproducibility.get("base_seed") == base_seed
        and reproducibility.get("derivation") == "base_seed + zero_based_repeat_index"
        and reproducibility.get("configured_training_state_verified") is True
        and reproducibility.get("persisted_train_records_verified") is True
        and reproducibility.get("repeat_seeds") == expected_seeds
        and training_option.get("seed") == base_seed
        and training_option.get("repeat_seeds") == expected_seeds
    )


def evaluate_quality_acceptance(
    specification: dict[str, Any],
    evaluations: list[dict[str, Any]],
) -> dict[str, Any]:
    """Apply predeclared baseline-relative or fixed rules to held-out metrics."""
    evaluated: list[dict[str, Any]] = []
    for evaluation in evaluations:
        metrics = evaluation.get("metrics", {})
        baselines = evaluation.get("baselines", {})
        rule_results: list[dict[str, Any]] = []
        for rule in specification["rules"]:
            metric_name = rule["metric"]
            threshold = rule["threshold"]
            threshold_name = threshold["name"]
            metric_value = metrics.get(metric_name)
            threshold_value = (
                threshold.get("value")
                if threshold.get("kind") == "fixed"
                else baselines.get(threshold_name)
            )
            passed = _compare_metric(
                metric_value,
                threshold_value,
                operator=rule["operator"],
            )
            rule_results.append(
                {
                    "metric": metric_name,
                    "value": metric_value,
                    "operator": rule["operator"],
                    "threshold_name": threshold_name,
                    "threshold_value": threshold_value,
                    "passed": passed,
                    "rationale": rule["rationale"],
                }
            )
        evaluated.append(
            {
                **evaluation,
                "acceptance_rules": rule_results,
                "passed": evaluation.get("valid") is True
                and evaluation.get("split") == specification["held_out_split"]
                and evaluation.get("test_prediction_read_count") == 1
                and bool(rule_results)
                and all(result["passed"] for result in rule_results),
            }
        )
    passed = bool(evaluated) and all(item["passed"] for item in evaluated)
    return {
        "specification": deepcopy(specification),
        "evaluations": evaluated,
        "passed": passed,
        "status": "accepted" if passed else "threshold_not_met",
    }


def has_training_curve(rows: object) -> bool:
    """Require two observations of one train/validation metric in the same run."""
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, dict):
            continue
        # Current snapshots nest the metrics. Older exports used flat names.
        nested = "metrics" in row
        metrics = row.get("metrics", {})
        if not isinstance(metrics, dict):
            continue
        for split in ("train", "validation"):
            series = metrics.get(split) if nested else row
            if isinstance(series, dict) and any(
                _observed_series(series.get(name if nested else f"{split}_{name}"))
                for name in ("loss", "accuracy", "auc")
            ):
                return True
    return False


def _observed_series(values: object) -> bool:
    if not isinstance(values, list):
        return False
    points = 0
    for value in values:
        if value is None:
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            return False
        points += 1
    return points >= 2


def _compare_metric(value: Any, threshold: Any, *, operator: str) -> bool:
    if isinstance(value, bool) or isinstance(threshold, bool):
        return False
    if not isinstance(value, (int, float)) or not isinstance(threshold, (int, float)):
        return False
    if not math.isfinite(float(value)) or not math.isfinite(float(threshold)):
        return False
    if operator == ">":
        return float(value) > float(threshold)
    if operator == ">=":
        return float(value) >= float(threshold)
    return False


def _artifact_still_matches(artifact: dict[str, Any]) -> bool:
    try:
        path = Path(str(artifact["path"]))
        return (
            path.is_file()
            and path.stat().st_size == artifact["size_bytes"]
            and file_sha256(path) == artifact["sha256"]
        )
    except (KeyError, OSError, TypeError, ValueError):
        return False
