"""MOABB journey inputs for application and capture tests."""

import hashlib
from pathlib import Path
from typing import Any

from PIL import Image

from scripts.validation.moabb_ui_evidence import capture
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


def capture_dataset(root, dataset, source, *, sample_count, profile):
    """Measure real fixture PNGs and use the capture script's dataset schema."""
    target = root / dataset["id"]
    target.mkdir(parents=True, exist_ok=True)

    def shot(name, color):
        path = target / name
        Image.new("RGB", (96, 64), color).save(path)
        return capture._screenshot_record(path, output_root=root)

    record = capture._empty_dataset_record(
        dataset, source_artifacts=[source], plan_id="plan-123", profile=profile
    )
    record["stages"] = _capture_stages(
        shot("import-review.png", "#184f78"),
        shot("evaluation.png", "#507818"),
        shot("saliency.png", "#781850"),
        sample_count=sample_count,
    )
    return record


def attach_execution(root, record, journey):
    """Hash the journey after it has been written to the capture directory."""
    import json

    path = root / record["dataset_id"] / "journey-evidence.json"
    path.write_text(json.dumps(journey), encoding="utf-8")
    record["execution"] = capture._execution_record(
        journey,
        evidence_path=path,
        output_root=root,
        profile=record["execution"]["profile"],
    )


def _capture_stages(import_shot, evaluation_shot, saliency_shot, *, sample_count: int):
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
