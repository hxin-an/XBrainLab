# pyright: reportUnsupportedDunderAll=false
"""Lightweight Application Service public contract.

The package root is imported by UI modules that only need command dataclasses
or result envelopes. Keep this initializer free of runtime services so opening
the Dataset panel does not import training, torch, sklearn, or visualization.
"""

from __future__ import annotations

from typing import Any

from XBrainLab.backend import _load_export

_EXPORT_MODULES: dict[str, str] = {
    # commands
    "ApplyInterpretationCommand": ".commands",
    "ApplyMontageCommand": ".commands",
    "ApplySmartParseCommand": ".commands",
    "ClearDatasetsCommand": ".commands",
    "ClearTrainingHistoryCommand": ".commands",
    "Command": ".commands",
    "CommandName": ".commands",
    "ConfigureTrainingCommand": ".commands",
    "CreateEpochCommand": ".commands",
    "DiscardTrainingPreparationCommand": ".commands",
    "EvaluateCommand": ".commands",
    "SaveDatasetSplitCommand": ".commands",
    "LabelImportPlan": ".commands",
    "MetadataUpdate": ".commands",
    "NewSessionCommand": ".commands",
    "PreprocessCommand": ".commands",
    "PreprocessOperation": ".commands",
    "PreviewInterpretationCommand": ".commands",
    "QueryStateCommand": ".commands",
    "ReloadInterpretationRecipeCommand": ".commands",
    "RemoveFilesCommand": ".commands",
    "ResetPreprocessCommand": ".commands",
    "ResetSessionCommand": ".commands",
    "ReviewInterpretationCommand": ".commands",
    "SaliencyCommand": ".commands",
    "SaveInterpretationRecipeCommand": ".commands",
    "ScanSourceCommand": ".commands",
    "StopTrainingCommand": ".commands",
    "TrainCommand": ".commands",
    "UpdateMetadataCommand": ".commands",
    "ValidateInterpretationCommand": ".commands",
    "VisualizeCommand": ".commands",
    "command_name": ".commands",
    # results
    "ChangedState": ".results",
    "CommandResult": ".results",
    "CommandStatus": ".results",
    "ErrorType": ".results",
    # typed Evaluation render publication
    "EvaluationCrossFoldIdentity": ".evaluation_render",
    "EvaluationNumericSummary": ".evaluation_render",
    "EvaluationPlanIdentity": ".evaluation_render",
    "EvaluationRenderData": ".evaluation_render",
    "EvaluationRenderPublication": ".evaluation_render",
    "EvaluationRenderRequest": ".evaluation_render",
    "EvaluationRunIdentity": ".evaluation_render",
    "EvaluationSummaryIdentity": ".evaluation_render",
    # typed Preprocess render publication
    "PreprocessRenderData": ".preprocess_render",
    "PreprocessRenderPublication": ".preprocess_render",
    "PreprocessRenderRequest": ".preprocess_render",
    "PreprocessSignalState": ".preprocess_render",
    "SignalEvent": ".preprocess_render",
    "SignalSeries": ".preprocess_render",
    # typed dataset-splitting publications
    "DatasetSplitChoice": ".dataset_split_preview",
    "DatasetSplitContext": ".dataset_split_preview",
    "DatasetSplitContextPublication": ".dataset_split_preview",
    "DatasetSplitContextRequest": ".dataset_split_preview",
    "DatasetSplitPreviewPublication": ".dataset_split_preview",
    "DatasetSplitPreviewReceipt": ".dataset_split_preview",
    "DatasetSplitPreviewRequest": ".dataset_split_preview",
    "DatasetSplitPreviewRow": ".dataset_split_preview",
    "DatasetSplitRule": "..splitting.specification",
    "DatasetSplitSpecification": "..splitting.specification",
    # typed visualization render publication
    "SaliencyCrossFoldIdentity": ".saliency_render",
    "SaliencyPlanIdentity": ".saliency_render",
    "SaliencyRenderData": ".saliency_render",
    "SaliencyRenderPublication": ".saliency_render",
    "SaliencyRenderRequest": ".saliency_render",
    "SaliencyRunIdentity": ".saliency_render",
    # capabilities
    "CapabilityPolicy": ".capabilities",
    "CommandCapability": ".capabilities",
    "build_capability_policy": ".capabilities",
    "build_workflow_projection": ".workflow_projection",
    # errors
    "ApplicationError": ".errors",
    "ConfirmationRequiredError": ".errors",
    "PreconditionError": ".errors",
    "map_exception": ".errors",
    # state snapshots
    "ActiveDatasetSnapshot": ".state",
    "ActiveTrainingSnapshot": ".state",
    "ApplicationStateSnapshot": ".state",
    "APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT": ".view_publication",
    "ApplicationViewPublication": ".view_publication",
    "WorkflowProjection": ".workflow_projection",
    "DatasetStateSnapshot": ".state",
    "DatasetSplitLifecycle": ".state",
    "EpochStateSnapshot": ".state",
    "ErrorSnapshot": ".state",
    "EvaluationStateSnapshot": ".state",
    "InterpretationStateSnapshot": ".state",
    "PreprocessedStateSnapshot": ".state",
    "RawStateSnapshot": ".state",
    "TrainingStateSnapshot": ".state",
    "VisualizationStateSnapshot": ".state",
    # typed Training recommendation contract
    "TrainingRecommendation": ".training_recommendation",
    "TrainingRecommendationContext": ".training_recommendation",
    "TrainingRecommendationField": ".training_recommendation",
    "TrainingRecommendationReason": ".training_recommendation",
    "TrainingRecommendationValues": ".training_recommendation",
    "TrainingSettingProvenance": ".training_recommendation",
    # data interpretation value objects
    "AppliedInterpretation": "XBrainLab.backend.load_data.applied",
    "FileMetadataResolution": "XBrainLab.backend.load_data.metadata",
    "ImportRecipe": "XBrainLab.backend.load_data.recipe",
    "InterpretationCandidate": "XBrainLab.backend.load_data.candidate",
    "InterpretationDecision": "XBrainLab.backend.load_data.applied",
    "InterpretationPreview": "XBrainLab.backend.load_data.review",
    "MetadataFieldResolution": "XBrainLab.backend.load_data.metadata",
    "ScanResult": "XBrainLab.backend.load_data.scan",
    "ValidationDecision": "XBrainLab.backend.load_data.review",
    # runtime exports stay lazy to keep command-contract imports lightweight
    "ApplicationService": ".service",
    "get_application_service": ".runtime",
}

__all__ = list(_EXPORT_MODULES)
__all__.sort()


def __getattr__(name: str) -> Any:
    """Load public exports on demand without broad startup imports."""
    value = _load_export(name, __name__, _EXPORT_MODULES)
    globals()[name] = value
    return value
