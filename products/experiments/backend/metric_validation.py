"""Validation for an experiment metric definition, shared by the metric write paths.

Inline metrics (on the experiment) and saved/shared metrics (ExperimentSavedMetric.query) are the same
metric types, so both write paths parse and validate through `parse_and_validate_metric` and check
referenced actions, including the caller's access to them, through `validate_metric_action_ids`. Other
checks that need a user or that the caller can waive (team ownership, permissions, whether a referenced
event exists) stay with the callers.
"""

from collections.abc import Collection
from datetime import datetime
from typing import Any

from django.db.models import QuerySet

import pydantic
import structlog
from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.schema import (
    Breakdown,
    BreakdownAttributionType,
    ExperimentFunnelMetric,
    ExperimentMeanMetric,
    ExperimentMetric as ExperimentMetricUnion,
    ExperimentQuantileMetric,
    ExperimentRetentionMetric,
)

from posthog.dataclasses import frozen
from posthog.models.team.team import Team
from posthog.models.user import User

from products.actions.backend.facade.api import get_actions
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.event_definitions.backend.models import EventDefinition, effective_project_id_expr
from products.experiments.backend.facade.enums import LEGACY_METRIC_KINDS
from products.experiments.backend.hogql_queries.base_query_utils import is_threshold_supported_math
from products.experiments.backend.hogql_queries.funnel_validation import FunnelDWValidator
from products.experiments.backend.hogql_queries.retention_validation import retention_metric_error
from products.experiments.backend.metric_resolution import METRIC_BUILDERS, ExperimentMetric

logger = structlog.get_logger(__name__)

# Cap reported pydantic errors so a funnel with many steps (each producing union-variant
# errors) cannot blow up the response size. The first N errors are the most actionable.
MAX_REPORTED_METRIC_ERRORS = 15

EVENTS_NODE_ID_HINT = (
    "EventsNode does not accept an 'id' field. "
    "To reference an event, use {'kind': 'EventsNode', 'event': '<event_name>'} (omit 'id'). "
    "To reference an action, switch to {'kind': 'ActionsNode', 'id': <integer_action_id>} (omit 'event')."
)


# The property types of a percentile metric source. The frontend `toPercentileSource` allows the same set.
PERCENTILE_PROPERTY_TYPES = (None, "event_properties", "numerical_event_properties")


def is_events_node_actions_node_confusion(err: dict) -> bool:
    """An `id` field was passed on an EventsNode (probably meant ActionsNode)."""
    loc = tuple(err.get("loc") or ())
    if len(loc) < 2 or err.get("type") != "extra_forbidden":
        return False
    return loc[-1] == "id" and "EventsNode" in loc


def _metric_validation_hint(safe_errors: list[dict]) -> str:
    """Return a targeted hint for an observed pydantic error pattern, or '' if none applies.

    The structural shape of valid metrics is conveyed by `safe_errors` itself (loc, type,
    msg) — adding prose duplicates the pydantic models and rots silently. Only hints
    whose facts are independent of metric shape belong here."""
    for err in safe_errors:
        if is_events_node_actions_node_confusion(err):
            return EVENTS_NODE_ID_HINT
    return ""


def _pydantic_error_message(e: pydantic.ValidationError) -> str:
    # Surface only the field locations and error types from pydantic — not the
    # echoed `input`, `ctx`, and `url` fields, which would reflect arbitrary
    # user data back into the response (potentially unbounded in size).
    safe_errors = [{"loc": err.get("loc"), "type": err.get("type"), "msg": err.get("msg")} for err in e.errors()]
    hint = _metric_validation_hint(safe_errors)
    if len(safe_errors) > MAX_REPORTED_METRIC_ERRORS:
        truncated = safe_errors[:MAX_REPORTED_METRIC_ERRORS]
        truncated.append({"truncated": f"...{len(safe_errors) - MAX_REPORTED_METRIC_ERRORS} more"})
        safe_errors = truncated
    suffix = f" {hint}" if hint else ""
    return f"{safe_errors}.{suffix}"


def _semantic_error(metric: ExperimentMetric) -> str | None:
    """Rules the pydantic schema cannot express. FunnelDWValidator raises its own structured error."""
    if isinstance(metric, ExperimentFunnelMetric):
        # The experiment exposure event is prepended as step_0 at query time,
        # so series must contain at least one user-supplied step for the funnel
        # to yield a meaningful conversion metric.
        if not metric.series:
            return (
                "funnel metrics require at least one step. "
                "The experiment exposure event is added as the initial step automatically."
            )
        FunnelDWValidator.validate_funnel_metric(metric)
    elif isinstance(metric, ExperimentMeanMetric) and metric.threshold is not None:
        # A threshold turns the per-user value into a binary "did the user reach N"
        # outcome, which only makes sense for sum/count math types.
        if not is_threshold_supported_math(getattr(metric.source, "math", None)):
            return "a threshold is only supported for sum or count (total) math types."
        # A non-positive threshold is satisfied by every user (missing users
        # accumulate to 0), producing a meaningless 100% proportion.
        if metric.threshold <= 0:
            return "threshold must be a positive number."
        # Winsorization caps continuous outliers, which is meaningless once the
        # value collapses to a binary threshold outcome.
        if metric.lower_bound_percentile is not None or metric.upper_bound_percentile is not None:
            return "a threshold cannot be combined with outlier handling (winsorization)."
    elif isinstance(metric, ExperimentRetentionMetric):
        return retention_metric_error(metric)
    elif isinstance(metric, ExperimentQuantileMetric):
        # The schema already limits the source to events or actions and the quantile to [0.01, 0.99].
        if not metric.source.math_property:
            return "percentile metrics require a numeric property (math_property) on the source."
        # The query reads `properties.<math_property>` from each event, so a session or person property reads nothing.
        if (
            metric.source.math_property == "$session_duration"
            or metric.source.math_property_type not in PERCENTILE_PROPERTY_TYPES
        ):
            return "percentile metrics need a numeric event property."
    return None


def parse_and_validate_metric(metric: object, *, error_prefix: str) -> ExperimentMetric:
    """Parse a metric payload into its schema type and apply the intrinsic metric rules.

    `error_prefix` locates the metric in the request, for example "Invalid metric at index 2: ".
    """
    if not isinstance(metric, dict):
        raise ValidationError(f"{error_prefix}must be a dict")

    kind = metric.get("kind")
    if isinstance(kind, str) and kind in LEGACY_METRIC_KINDS:
        raise ValidationError(
            f"{error_prefix}legacy metric kind '{kind}' is no longer supported. Use 'ExperimentMetric' instead."
        )
    if kind != "ExperimentMetric":
        raise ValidationError(f"{error_prefix}metric kind must be 'ExperimentMetric'")

    metric_type = metric.get("metric_type")
    if metric_type is None:
        raise ValidationError(f"{error_prefix}ExperimentMetric requires a metric_type")
    if not isinstance(metric_type, str) or metric_type not in METRIC_BUILDERS:
        raise ValidationError(
            f"{error_prefix}ExperimentMetric metric_type must be 'mean', 'funnel', 'ratio', 'retention', or 'quantile'"
        )

    try:
        # ExperimentMetric is a RootModel over a union discriminated by metric_type, so pydantic
        # reports errors for the chosen variant only, and .root is the concrete metric type.
        parsed = ExperimentMetricUnion.model_validate(metric).root
    except pydantic.ValidationError as e:
        raise ValidationError(f"{error_prefix}{_pydantic_error_message(e)}")

    error = _semantic_error(parsed)
    if error:
        raise ValidationError(f"{error_prefix}{error}")
    return parsed


class _SavedMetricLinkOverrides(pydantic.BaseModel):
    """The link metadata keys that `apply_saved_metric_overrides` applies to the saved query, typed
    as the metric schema types them. Other keys, such as `type`, are not overrides."""

    model_config = pydantic.ConfigDict(extra="ignore")

    breakdowns: list[Breakdown] | None = pydantic.Field(default=None, max_length=3)
    breakdown_limit: int | None = None
    breakdownAttributionType: BreakdownAttributionType | None = None
    breakdownAttributionValue: int | None = None


def validate_saved_metric_link_overrides(metadata: dict, *, error_prefix: str) -> None:
    """Validate the per-experiment overrides on a saved metric link.

    Every calculation applies the overrides to the saved query. An override that the metric schema
    rejects makes each calculation of that metric fail until someone edits the link.
    """
    try:
        _SavedMetricLinkOverrides.model_validate(metadata)
    except pydantic.ValidationError as e:
        raise ValidationError(f"{error_prefix}{_pydantic_error_message(e)}")


def metric_nodes(metric: dict) -> list[dict]:
    """The event, action and warehouse nodes that a stored metric definition reads."""
    nodes: list[dict] = []
    metric_type = metric.get("metric_type")
    if metric_type in ("mean", "quantile"):
        if source := metric.get("source"):
            nodes.append(source)
    elif metric_type == "funnel":
        nodes.extend(metric.get("series") or [])
    elif metric_type == "ratio":
        if num := metric.get("numerator"):
            nodes.append(num)
        if den := metric.get("denominator"):
            nodes.append(den)
    elif metric_type == "retention":
        if se := metric.get("start_event"):
            nodes.append(se)
        if ce := metric.get("completion_event"):
            nodes.append(ce)
    return nodes


def extract_entity_nodes(metrics: list[dict] | None) -> tuple[set[str], set[int]]:
    """Extract event names and action IDs from all EventsNode/ActionsNode refs in metrics."""
    event_names: set[str] = set()
    action_ids: set[int] = set()
    if not metrics:
        return event_names, action_ids

    for metric in metrics:
        nodes = metric_nodes(metric)

        for node in nodes:
            kind = node.get("kind")
            if kind == "EventsNode":
                event = node.get("event")
                # Treat None and empty/whitespace-only strings as "no event"
                # (semantically equivalent to "All events"). The pydantic
                # schema permits "" but it can't reference a real event.
                if isinstance(event, str) and event.strip():
                    event_names.add(event)
                elif event is not None and not isinstance(event, str):
                    # Pydantic should have rejected non-str/None upstream;
                    # log so we can catch any path that bypassed validation
                    # rather than silently dropping the value.
                    logger.warning(
                        "experiment_metric_unexpected_event_type",
                        event_type=type(event).__name__,
                        event_value=repr(event)[:100],
                    )
            elif kind == "ActionsNode":
                if (action_id := node.get("id")) is not None:
                    action_ids.add(int(action_id))

    return event_names, action_ids


def defined_event_names(project_id: int, event_names: Collection[str], *, seen_only: bool = False) -> set[str]:
    """The names in `event_names` that the project has an event definition for.

    Ingestion writes a definition when it first sees an event, and Wizard writes one for each event it plans, so the
    picker lists planned events before the code that sends them ships. `seen_only` leaves out a definition that
    ingestion has not seen yet, which has no `last_seen_at`.

    The scope is the project, as in the event picker: the EventDefinition list endpoint is project-scoped (see
    posthog/api/event_definition.py), so a user in a multi-team project can pick an event ingested by a sibling team.
    """
    if not event_names:
        return set()
    definitions = _event_definitions(project_id, event_names)
    if seen_only:
        definitions = definitions.filter(last_seen_at__isnull=False)
    return set(definitions.values_list("name", flat=True))


@frozen
class SeenEvent:
    # The time ingestion created the definition. A definition that Wizard planned is older than the first event.
    first_seen: datetime | None
    last_seen: datetime


def event_seen(project_id: int, event_names: Collection[str]) -> dict[str, SeenEvent]:
    """When ingestion first and last saw each of `event_names` in the project, in the scope of `defined_event_names`.
    A name without a definition, or with one that ingestion hasn't seen, is absent."""
    if not event_names:
        return {}
    definitions = _event_definitions(project_id, event_names).values_list("name", "created_at", "last_seen_at")
    return {
        name: SeenEvent(first_seen=created_at, last_seen=last_seen)
        for name, created_at, last_seen in definitions
        if last_seen is not None
    }


def event_last_seen(project_id: int, event_names: Collection[str]) -> dict[str, datetime]:
    return {name: seen.last_seen for name, seen in event_seen(project_id, event_names).items()}


def _event_definitions(project_id: int, event_names: Collection[str]) -> QuerySet[EventDefinition]:
    # `COALESCE(project_id, team_id)` falls back to `team_id` (not the caller's team id) on purpose: legacy
    # EventDefinitions (project_id IS NULL) belong to the *primary* team, and primary_team.id == project.id by
    # convention. This mirrors the picker SQL in posthog/api/event_definition.py so sibling teams can validate
    # against legacy primary-team events the picker shows.
    return EventDefinition.objects.alias(effective_project_id=effective_project_id_expr()).filter(
        effective_project_id=project_id, name__in=event_names
    )


def validate_metric_action_ids(
    metrics: list[dict] | None,
    team: Team,
    *,
    user: Any,
    known_action_ids: set[int] | None = None,
    require_existing: bool = True,
) -> None:
    """Validate that all ActionsNode IDs reference existing, non-deleted actions for the team,
    and that ``user`` has viewer access to each of them.

    Actions are explicitly created entities with stable IDs, so a reference to a
    nonexistent action is almost certainly a mistake, so we raise a hard validation error.

    ``known_action_ids`` exempts ids already persisted on the experiment or the saved
    metric, so an update is checked for what it introduces rather than for everything it
    resends. Without it, deleting a referenced action makes every later metric
    edit fail on the resent arrays. See ``update_experiment``.

    ``require_existing=False`` checks access only. Attached saved metrics use it, because a saved
    metric keeps working after one of its actions is deleted.
    """
    _, action_ids = extract_entity_nodes(metrics)
    if known_action_ids:
        action_ids -= known_action_ids
    if not action_ids:
        return

    actions = get_actions(action_ids=action_ids, team_id=team.id, include_deleted=not require_existing)
    missing = action_ids - {action.id for action in actions}
    if require_existing and missing:
        missing_str = ", ".join(str(aid) for aid in sorted(missing))
        raise ValidationError(
            f"Action(s) with ID {missing_str} not found or deleted. "
            "Each ActionsNode must reference an existing action belonging to this project."
        )

    # Synthetic principals (project secret API keys) and userless system writes bypass access control.
    if not isinstance(user, User):
        return
    # Each action is checked with its own team's rules, so an action from a sibling environment resolves correctly.
    viewable = authorization.check(
        [
            CheckRequest(
                resource=Resource(
                    type=ResourceType.ACTION,
                    id=str(action.id),
                    project_id=action.team_id,
                    created_by_id=action.created_by_id,
                ),
                action=Action.VIEW,
                subject=Subject(user_id=user.pk),
            )
            for action in actions
        ]
    )
    denied = [str(action.id) for action, allowed in zip(actions, viewable, strict=True) if not allowed]
    if denied:
        raise PermissionDenied(
            f"You don't have viewer access to action(s) {', '.join(denied)}. "
            "Remove them from the metric, or ask for access."
        )
