"""The experiments and shared metrics that use an event, matched in Postgres."""

from django.db.models import Exists, OuterRef, Q

from posthog.models.jsonb_path import jsonb_path_exists
from posthog.resource_references.contracts import REFERENCING_RESOURCE_FIELDS, EventMatch, ReferencingResource

from products.experiments.backend.models.experiment import Experiment, ExperimentSavedMetric, ExperimentToSavedMetric

# A metric query uses the event through an EventsNode that names it, or through an ActionsNode of an action
# that fires on it. The nodes can sit at any depth: in a funnel's series, or in a ratio's numerator.
_METRIC_JSONPATH = (
    '$.** ? ((@.kind == "EventsNode" && @.event == $event)'
    ' || (@.kind == "ActionsNode" && (@.id == $action_ids[*] || @.id == $action_id_strs[*])))'
)
# A custom exposure event, or the activation event. An action in either place is an ActionsNode, which
# `_METRIC_JSONPATH` finds.
_EXPOSURE_EVENT_JSONPATH = "$ ? (@.exposure_config.event == $event || @.activation_config.event == $event)"


def metrics_use_event(match: EventMatch) -> Q:
    """Experiments whose inline, secondary or shared metrics use the event."""
    variables = match.jsonpath_vars()
    # Correlated to the outer experiment, so the check reads only that experiment's links and never
    # scans the shared metrics of other projects.
    shared = ExperimentToSavedMetric.objects.filter(
        jsonb_path_exists("saved_metric__query", _METRIC_JSONPATH, variables), experiment_id=OuterRef("pk")
    )
    return (
        Q(jsonb_path_exists("metrics", _METRIC_JSONPATH, variables))
        | Q(jsonb_path_exists("metrics_secondary", _METRIC_JSONPATH, variables))
        | Q(Exists(shared))
    )


def experiments_referencing_event(*, project_id: int, match: EventMatch, limit: int) -> list[ReferencingResource]:
    variables = match.jsonpath_vars()
    uses_exposure = Q(jsonb_path_exists("exposure_criteria", _METRIC_JSONPATH, variables)) | Q(
        jsonb_path_exists("exposure_criteria", _EXPOSURE_EVENT_JSONPATH, variables)
    )
    rows = (
        Experiment.objects.filter(team__project_id=project_id, archived=False)
        .exclude(deleted=True)
        .filter(metrics_use_event(match) | uses_exposure)
        .order_by("-created_at", "id")
        .values(*REFERENCING_RESOURCE_FIELDS)
    )
    return [ReferencingResource.from_row(row) for row in rows[:limit]]


def shared_metrics_referencing_event(*, project_id: int, match: EventMatch, limit: int) -> list[ReferencingResource]:
    rows = (
        ExperimentSavedMetric.objects.filter(team__project_id=project_id)
        .filter(jsonb_path_exists("query", _METRIC_JSONPATH, match.jsonpath_vars()))
        .order_by("-created_at", "id")
        .values(*REFERENCING_RESOURCE_FIELDS)
    )
    return [ReferencingResource.from_row(row) for row in rows[:limit]]
