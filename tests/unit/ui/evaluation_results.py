"""Detached Evaluation results for real Study-backed panel and worker tests."""

import threading
from dataclasses import replace

import numpy as np

from tests.unit.ui.publication_support import PublicationPort, detached_publication
from XBrainLab.backend.application import (
    ApplicationViewPublication,
    EvaluateCommand,
    EvaluationRenderData,
    EvaluationRenderPublication,
    EvaluationRenderRequest,
    EvaluationSummaryIdentity,
)
from XBrainLab.backend.application.results import ChangedState, CommandResult
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import TrainingReadBoundary, TrainingStateToken
from XBrainLab.ui.application_capabilities import ApplicationUiRuntime
from XBrainLab.ui.panels.evaluation.panel import EvaluationPanel


def per_class_metrics():
    return {
        0: {
            "precision": 0.8,
            "recall": 0.9,
            "f1-score": 0.85,
            "support": 10,
        },
        1: {
            "precision": 0.7,
            "recall": 0.6,
            "f1-score": 0.65,
            "support": 10,
        },
        "macro_avg": {
            "precision": 0.75,
            "recall": 0.75,
            "f1-score": 0.75,
            "support": 20,
        },
    }


def evaluation_result(
    *,
    available: bool = True,
    empty_plan: bool = False,
    second_run_finished: bool = False,
    second_run_splits: tuple[str, ...] = ("training", "validation", "test"),
    model_summary: tuple[EvaluationSummaryIdentity, str] | None = None,
    model_summary_status: str | None = None,
    generation: int = 4,
    fold_set_count: int = 1,
    ready_fold_set_count: int | None = None,
) -> CommandResult:
    ready_count = (
        fold_set_count if ready_fold_set_count is None else ready_fold_set_count
    )
    plans = [
        {
            "identity": {"plan_index": plan_index},
            "name": f"Plan {chr(ord('A') + plan_index)}",
            "run_count": 2,
            "finished_run_count": 1 + int(second_run_finished),
            "evaluation_splits": ["test"],
            "runs": [
                {
                    "identity": {
                        "plan_index": plan_index,
                        "run_index": run_index,
                    },
                    "name": f"Repeat-{run_index}",
                    "finished": run_index == 0 or second_run_finished,
                    "evaluation_split": "test" if run_index == 0 else None,
                    "evaluation_splits": (
                        ["training", "validation", "test"]
                        if run_index == 0
                        else list(second_run_splits)
                        if second_run_finished
                        else []
                    ),
                }
                for run_index in range(2)
            ],
        }
        for plan_index in range(2 * fold_set_count)
    ]
    if empty_plan:
        plans = [{"identity": {"plan_index": 0}, "name": "EEGNet", "runs": []}]
        ready_count = 0
    diagnostics = {
        "payload_type": "evaluation_summary",
        "available": available,
        "plans": plans if available else [],
        "cross_fold_choices": (
            [
                {
                    "identity": {
                        "members": [
                            {
                                "plan_index": fold_set_index * 2 + member_offset,
                                "run_index": run_index,
                            }
                            for member_offset in range(2)
                        ]
                    },
                    "display_name": (
                        "All Folds"
                        if fold_set_count == 1
                        else f"Fold Set {fold_set_index + 1}"
                    ),
                    "run_label": f"Run {run_index + 1}",
                    "evaluation_splits": ["test"],
                    "fold_count": 2,
                    "sample_count": 40,
                }
                for fold_set_index in range(ready_count)
                for run_index in range(1 + int(second_run_finished))
            ]
            if available
            else []
        ),
        "evaluation_publication_generation": generation,
    }
    if model_summary is not None:
        identity, text = model_summary
        diagnostics["model_summary"] = {
            "identity": identity.to_dict(),
            "status": model_summary_status or ("ready" if text else "unavailable"),
            "text": text,
        }
    return CommandResult.success_result(
        command_name="evaluate",
        message="Evaluation summary ready.",
        state={},
        changed_state=ChangedState(),
        diagnostics=diagnostics,
    )


def detached_render(request: EvaluationRenderRequest):
    summary_identity = EvaluationSummaryIdentity.for_selection(request.selection)
    support = {"training": 30, "validation": 12, "test": 20}[request.split]
    metrics = per_class_metrics()
    metrics[0]["support"] = support
    metrics["macro_avg"]["support"] = support * 2
    return EvaluationRenderPublication(
        request=request,
        generation=request.publication_generation,
        training_boundary=TrainingReadBoundary(
            trainer_identity="evaluation-panel-test",
            token=TrainingStateToken(generation=9, stable=True),
        ),
        data=EvaluationRenderData(
            labels=np.array([0, 1]),
            outputs=np.array([[0.9, 0.1], [0.2, 0.8]]),
            metrics=metrics,
            class_labels={0: "Left hand", 1: "Right hand"},
            summary_identity=summary_identity,
            evaluation_split=request.split,
        ),
        split_specification_fingerprint="split-specification-sha256",
        split_epoch_revision=12,
    )


def evaluation_publication(
    *,
    generation: int = 4,
    revision: int | None = None,
    trainer_identity: str | None = "evaluation-panel-test",
) -> ApplicationViewPublication:
    initial = detached_publication()
    effective_revision = generation if revision is None else revision
    state = replace(
        initial.state,
        dataset=replace(
            initial.state.dataset,
            split_specification_fingerprint="split-specification-sha256",
            split_epoch_revision=12,
        ),
        evaluation=replace(
            initial.state.evaluation,
            available=True,
            total_runs=effective_revision,
        ),
    )
    return replace(
        initial,
        generation=generation,
        revision=effective_revision,
        state=state,
        training_boundary=(
            TrainingReadBoundary(
                trainer_identity=trainer_identity,
                token=TrainingStateToken(
                    generation=generation,
                    stable=True,
                ),
            )
            if trainer_identity is not None
            else TrainingReadBoundary.no_trainer()
        ),
    )


class EvaluationResults(PublicationPort):
    """Supply only the data reads. Dispatch, cancellation and cleanup belong to Study."""

    def __init__(
        self,
        publication=None,
        *,
        study=None,
        query=None,
        summary=lambda: "",
        render=detached_render,
        **catalog,
    ):
        super().__init__(publication or evaluation_publication())
        self.catalog = catalog
        self.query = query
        self.summary = summary
        self.generations = []
        self.render = render
        self.commands = []
        self.requests = []
        self.thread_ids = []
        self.service = get_application_service(study or Study())
        self.service.get_view_publication = self.get_view_publication
        self.service._execute_command = self._read_catalog
        self.service.evaluation_render.publish = self._render

    def _read_catalog(
        self,
        command,
        *,
        expected_publication_generation=None,
        reviewed_preprocess_boundary=None,
        **kwargs,
    ):
        assert reviewed_preprocess_boundary is None
        assert isinstance(command, EvaluateCommand)
        assert expected_publication_generation == self.publication.generation
        self.commands.append(command)
        self.generations.append(expected_publication_generation)
        if self.query is not None:
            return self.query(command)
        if command.summary_identity is not None:
            text = self.summary()
            return evaluation_result(
                generation=self.publication.generation,
                model_summary=(command.summary_identity, text),
                model_summary_status="ready" if text else "pending",
            )
        assert command == EvaluateCommand()
        return evaluation_result(generation=self.publication.generation, **self.catalog)

    def _render(self, request):
        self.requests.append(request)
        self.thread_ids.append(threading.get_ident())
        return self.render(request)

    def panel(self, parent=None):
        runtime = ApplicationUiRuntime(self.service.study)
        panel = EvaluationPanel(
            parent=parent,
            query_port=runtime,
            publication_port=self,
            action_port=runtime,
        )
        panel.destroyed.connect(lambda *_: self.service.close())
        return panel
