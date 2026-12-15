"""MOABB journey inputs for application and capture tests."""

import hashlib
from pathlib import Path
from typing import Any

from scripts.validation.moabb_user_journeys.registry import (
    REPO_ROOT,
    load_registry,
    materialize_dataset,
)

DATASET_IDS = (
    "ofner2017-mi-gdf",
    "physionetmi-edf-run-semantics",
    "lee2021mobile-erp-brainvision",
)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def first_dataset() -> dict[str, Any]:
    registry = load_registry().payload
    return materialize_dataset(
        registry["datasets"][0],
        data_root=REPO_ROOT / registry["resource_policy"]["data_root"],
    )


def synthetic_training_dataset(root: Path, dataset_id: str) -> dict[str, Any]:
    from scripts.validation.training_evidence_fixture import (
        write_training_ready_raw_fif,
    )

    source = write_training_ready_raw_fif(root / "training_raw.fif")
    dataset = first_dataset()
    dataset["id"] = dataset_id
    dataset["import"] = {
        "source_path": str(source),
        "source_hint": "file",
        "choices": {"label_carrier": "embedded_events"},
    }
    workflow = dataset["workflow"]
    workflow["preprocessing"] = [
        {
            "operation": "standard",
            "low_freq": 4.0,
            "high_freq": 40.0,
            "method": "z-score",
        }
    ]
    workflow["epoch"] = {"t_min": 0.0, "t_max": 1.5, "event_ids": ["left", "right"]}
    workflow["split"] = {
        "test_ratio": 0.25,
        "val_ratio": 0.25,
        "split_strategy": "trial",
        "training_mode": "individual",
    }
    workflow["training_profiles"]["smoke"]["batch_size"] = 2
    return dataset


def capture_stages(import_shot, evaluation_shot, saliency_shot, *, sample_count: int):
    return {
        "import_review": {
            "status": "observed",
            "application_service_commands": [
                "scan_source",
                "preview_interpretation",
                "validate_interpretation",
            ],
            "application_state": {"interpretation": {"has_preview": True}},
            "screenshot": import_shot,
        },
        "evaluation": {
            "status": "bounded",
            "application_service_commands": ["evaluate"],
            "split": "test",
            "sample_count": sample_count,
            "class_count": 2,
            "expected_class_labels": ["left", "right"],
            "observed_class_labels": ["left", "right"],
            "route_semantics_match": True,
            "screenshot": evaluation_shot,
        },
        "saliency": {
            "status": "bounded",
            "application_service_commands": ["saliency"],
            "method": "Gradient",
            "source_split": "test",
            "route_semantics_match": True,
            "render_evidence": {
                "axes_count": 2,
                "image_count": 2,
                "canvas_visible": True,
                "explanation_context": "dataset - Fold 1 - Run 1",
            },
            "screenshot": saliency_shot,
        },
    }
