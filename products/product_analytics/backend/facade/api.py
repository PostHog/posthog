"""
Facade for product_analytics.

The public entry point core and other products import product-analytics
functionality from; ``facade.models`` carries the sanctioned model-class
crossings. Functions here stay thin and delegate to ``backend.logic``.

Saved query variables and insight-view tracking cross as data: callers pass a team id and get
``InsightVariableDefinition`` contracts back, so no caller has to hold ``InsightVariable`` or
``InsightViewed``. Variable reads scope by ``team_id=``, which ``RootTeamMixin`` widens to the
project's root team, because that is the team ``RootTeamMixin.save()`` writes the rows against.
"""

from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.db import transaction
from django.db.models import Prefetch, Q, QuerySet

from pydantic import JsonValue

from posthog.exceptions_capture import capture_exception
from posthog.models import Team, User

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.product_analytics.backend import logic
from products.product_analytics.backend.facade.contracts import (
    AgentInsightRead,
    ChartExplanation,
    ChartExplanationAuthor,
    InsightActionReference,
    InsightDashboardContext,
    InsightSeries,
    InsightSummary,
    InsightVariableDefinition,
    SavedInsightDefinition,
    SavedTrendsInsight,
    ViewableInsight,
    ViewableInsightQuery,
)
from products.product_analytics.backend.models.insight import Insight
from products.product_analytics.backend.models.insight_explanation import InsightExplanation
from products.product_analytics.backend.models.insight_variable import InsightVariable

if TYPE_CHECKING:
    from posthog.models.user import User


def _to_variable_definition(variable: InsightVariable) -> InsightVariableDefinition:
    return InsightVariableDefinition(
        id=variable.id,
        name=variable.name,
        code_name=variable.code_name,
        type=variable.type,
        default_value=variable.default_value,
        is_multi=variable.is_multi,
    )


def insight_variables_for_team(team_id: int) -> list[InsightVariableDefinition]:
    """Every saved query variable on the team's project, ordered by name."""
    return [_to_variable_definition(variable) for variable in logic.insight_variables_for_team(team_id)]


def insight_variables_by_ids(team_id: int, ids: Collection[str | UUID]) -> list[InsightVariableDefinition]:
    """The team's saved query variables with these ids.

    Ids reach the query as given: a value that is not a UUID raises, rather than being dropped,
    so a caller that accepts unvalidated ids keeps whatever error it raises today.
    """
    return [_to_variable_definition(variable) for variable in logic.insight_variables_by_ids(team_id, ids)]


def insight_variables_by_code_names(team_id: int, code_names: Collection[str]) -> list[InsightVariableDefinition]:
    """The team's saved query variables with these code names."""
    return [
        _to_variable_definition(variable) for variable in logic.insight_variables_by_code_names(team_id, code_names)
    ]


def create_insight_variable(
    *,
    team_id: int,
    name: str,
    type: str,
    code_name: str | None = None,
    default_value: JsonValue = None,
    is_multi: bool = False,
) -> InsightVariableDefinition:
    """Add a saved query variable to the team. Runs in the caller's transaction."""
    variable = logic.create_insight_variable(
        team_id=team_id, name=name, type=type, code_name=code_name, default_value=default_value, is_multi=is_multi
    )
    return _to_variable_definition(variable)


def _to_chart_explanation(explanation: InsightExplanation) -> ChartExplanation:
    author = explanation.created_by
    return ChartExplanation(
        id=explanation.id,
        insight_id=explanation.insight_id,
        data=explanation.data,
        created_by=ChartExplanationAuthor(
            id=author.id, first_name=author.first_name, last_name=author.last_name, email=author.email
        )
        if author is not None
        else None,
        created_at=explanation.created_at,
    )


def create_insight_explanation(
    *, team_id: int, insight_id: int, user_id: int, data: dict[str, Any]
) -> ChartExplanation:
    """Save a new chart explanation of the insight. Pass the insight's own team."""
    return _to_chart_explanation(
        logic.create_insight_explanation(team_id=team_id, insight_id=insight_id, user_id=user_id, data=data)
    )


def update_insight_explanation(
    *, team_id: int, insight_id: int, explanation_id: UUID, user_id: int, data: dict[str, Any]
) -> ChartExplanation | None:
    """Replace the data of an explanation this person saved of this insight, so its link shows the fix.
    None when they saved no explanation with this id."""
    explanation = logic.update_insight_explanation(
        team_id=team_id, insight_id=insight_id, explanation_id=explanation_id, user_id=user_id, data=data
    )
    return _to_chart_explanation(explanation) if explanation is not None else None


def get_insight_explanation(*, team_id: int, insight_id: int, explanation_id: UUID) -> ChartExplanation | None:
    """The saved chart explanation with this id, only when it belongs to this insight."""
    explanation = logic.insight_explanation(team_id=team_id, insight_id=insight_id, explanation_id=explanation_id)
    return _to_chart_explanation(explanation) if explanation is not None else None


def lock_insight_for_evaluation(*, team_id: int, insight_id: int) -> bool:
    """Hold the insight definition stable while saving a dependent evaluation.

    Call inside a transaction, before locking dependent rows. Returns False if the insight
    does not exist in this team. The lock remains until the caller's transaction ends.
    """
    return logic.lock_insight_for_evaluation(team_id=team_id, insight_id=insight_id)


def store_backfilled_query_metadata(
    *, insight_id: int, query_at_read: dict[str, Any], query_metadata: dict[str, Any]
) -> bool:
    """Store metadata a backfill computed from ``query_at_read``, without holding a lock while it computed.

    Writes only while the insight still lacks current metadata and its query is still ``query_at_read``,
    so a save that landed after the backfill read the insight wins. Returns whether the write happened.
    """
    return logic.store_backfilled_query_metadata(
        insight_id=insight_id, query_at_read=query_at_read, query_metadata=query_metadata
    )


def record_insight_view(*, insight_id: int, team_id: int | None = None, user_id: int | None = None) -> None:
    """Mark an insight as viewed now, moving the timestamp if this viewer already has a row.

    Shared and embedded renders have no viewer, so ``team_id`` and ``user_id`` are both optional:
    left out, the view is recorded against the anonymous row for the insight.
    """
    logic.record_insight_view(insight_id=insight_id, team_id=team_id, user_id=user_id)


def record_insight_views(*, team_id: int, user_id: int, last_viewed_at_by_insight_id: Mapping[int, datetime]) -> None:
    """Record this viewer's view of each insight at the given time, in a single statement.

    A viewer who already has a row for one of the insights keeps it and gets the timestamp moved.
    Runs in the caller's transaction.
    """
    logic.record_insight_views(
        team_id=team_id, user_id=user_id, last_viewed_at_by_insight_id=last_viewed_at_by_insight_id
    )


def record_agent_insight_read(*, team: Team, user_id: int, insight_id: int) -> None:
    try:
        logic.record_agent_insight_read(team=team, user_id=user_id, insight_id=insight_id)
    except Exception as error:
        capture_exception(error, {"team_id": team.id, "insight_id": insight_id})


def insight_reads_by_agents(
    *, team_id: int, user_id: int, since: date, min_days: int, limit: int
) -> list[AgentInsightRead]:
    return [
        AgentInsightRead(short_id=short_id, read_days=tuple(read_days))
        for short_id, read_days in logic.insight_reads_by_agents(
            team_id=team_id, user_id=user_id, since=since, min_days=min_days, limit=limit
        )
    ]


def delete_agent_insight_reads_for_teams(team_ids: Collection[int]) -> None:
    logic.delete_agent_insight_reads_for_teams(team_ids)


def with_last_viewed_at(insights: QuerySet) -> QuerySet:
    """Annotate an insight queryset with ``last_viewed_at``, the most recent view by anyone."""
    return logic.with_last_viewed_at(insights)


def insight_serializer_alerts_prefetch(*, insight_path: str) -> Prefetch:
    """The alerts prefetch that `InsightSerializer` reads, for a queryset that reaches insights through
    `insight_path`, such as `insight` for dashboard tiles.

    The serializer reads each insight's alerts from `_prefetched_alerts`. Without this prefetch it
    serializes `alerts: []`, so a caller that serializes insights it did not load through the insight
    view needs it.
    """
    # The alerts facade imports this module, so a module-level import would be circular.
    from products.alerts.backend.facade.api import insight_alerts_prefetch  # noqa: PLC0415

    return insight_alerts_prefetch(to_attr="_prefetched_alerts", insight_path=insight_path)


def recently_viewed_insights(*, team_id: int, user_id: int, limit: int) -> list[Insight]:
    """The insights this viewer looked at most recently, newest first, deleted ones left out.

    Each one carries the viewer's own ``last_viewed_at`` rather than the team-wide latest.
    """
    return logic.recently_viewed_insights(team_id=team_id, user_id=user_id, limit=limit)


def insight_short_ids_built_by(*, team: Team, user_id: int, since: datetime, limit: int) -> list[str]:
    """Short ids of saved insights in the project that the user created or last edited since `since`, newest first."""
    return list(
        Insight.objects.filter(team__project_id=team.project_id, deleted=False, saved=True)
        .filter(
            Q(created_by_id=user_id, created_at__gte=since)
            | Q(last_modified_by_id=user_id, last_modified_at__gte=since)
        )
        .order_by("-last_modified_at")
        .values_list("short_id", flat=True)[:limit]
    )


def insights_including_soft_deleted_for_team(*, team_id: int, insight_ids: Collection[int]) -> list[Insight]:
    return logic.insights_including_soft_deleted_for_team(team_id=team_id, insight_ids=insight_ids)


def live_insight_ids_by_team(*, team_ids: Collection[int], insight_ids: Collection[int]) -> dict[int, set[int]]:
    """Which of the given insights in these teams are not deleted, by team, in one query."""
    live: dict[int, set[int]] = {}
    if not team_ids or not insight_ids:
        return live
    # Every row stays inside `team_ids`, which the caller resolved; the ids only narrow that set.
    # nosemgrep: idor-lookup-without-team
    rows = Insight.objects.filter(team_id__in=list(team_ids), id__in=list(insight_ids))
    for team_id, insight_id in rows.values_list("team_id", "id"):
        live.setdefault(team_id, set()).add(insight_id)
    return live


def _visible_insight_rows(
    insight_ids: Collection[int],
    *,
    project_id: int,
    access_control: UserAccessControl | None,
    include_deleted: bool,
    fields: tuple[str, ...],
) -> list[dict[str, Any]]:
    manager = Insight.objects_including_soft_deleted if include_deleted else Insight.objects
    queryset = manager.filter(team__project_id=project_id, id__in=list(insight_ids))
    if not include_deleted:
        queryset = queryset.filter(deleted=False)
    rows = list(queryset.values("id", "team_id", "created_by_id", *fields))
    if access_control is None:
        return rows
    denied = set(
        access_control.denied_object_ids(
            "insight", [(str(row["id"]), row["team_id"], row["created_by_id"]) for row in rows], "viewer"
        )
    )
    return [row for row in rows if str(row["id"]) not in denied]


def existing_insight_ids(
    insight_ids: Collection[int],
    *,
    project_id: int,
    access_control: UserAccessControl | None = None,
    include_deleted: bool = False,
) -> set[int]:
    rows = _visible_insight_rows(
        insight_ids, project_id=project_id, access_control=access_control, include_deleted=include_deleted, fields=()
    )
    return {row["id"] for row in rows}


def insight_summaries(
    insight_ids: Collection[int], *, project_id: int, access_control: UserAccessControl
) -> list[InsightSummary]:
    rows = _visible_insight_rows(
        insight_ids,
        project_id=project_id,
        access_control=access_control,
        include_deleted=True,
        fields=("short_id", "name", "derived_name", "created_at", "last_modified_at", "deleted"),
    )
    return [
        InsightSummary(
            id=row["id"],
            short_id=row["short_id"],
            name=row["name"] or row["derived_name"] or "Untitled insight",
            created_at=row["created_at"],
            last_modified_at=row["last_modified_at"],
            deleted=row["deleted"],
        )
        for row in rows
    ]


def saved_trends_insights(
    *,
    team_ids: Collection[int],
    insight_ids: Collection[int],
    intervals: Collection[str],
    excluded_displays: Collection[str],
) -> list[SavedTrendsInsight]:
    """The saved trends insights among ``insight_ids``, in one query.

    Only insights of ``team_ids`` with an interval in ``intervals`` and a display outside ``excluded_displays`` are kept.
    """
    return logic.saved_trends_insights(
        team_ids=team_ids, insight_ids=insight_ids, intervals=intervals, excluded_displays=excluded_displays
    )


def insight_ids_viewed_since(*, team_ids: Collection[int], since: datetime) -> set[int]:
    """Insights of these teams that a signed-in person viewed since the given time, in one query.

    Shared and embedded views have no viewer, so they do not count.
    """
    return logic.insight_ids_viewed_since(team_ids=team_ids, since=since)


def insight_ids_modified_since(*, team_ids: Collection[int], since: datetime) -> set[int]:
    """Saved insights of these teams created or edited since the given time, in one query."""
    return logic.insight_ids_modified_since(team_ids=team_ids, since=since)


def insight_ids_by_short_ids(*, team_id: int, short_ids: Collection[str]) -> set[int]:
    """Ids of the live insights of this team with these short ids, in one query. Unknown short ids are left out."""
    return logic.insight_ids_by_short_ids(team_id=team_id, short_ids=short_ids)


def insight_ids_by_short_ids_including_deleted(*, team_id: int, short_ids: Collection[str]) -> set[int]:
    """Ids of this team's insights with these short ids, deleted ones included, in one query."""
    if not short_ids:
        return set()
    return set(
        Insight.objects_including_soft_deleted.filter(team_id=team_id, short_id__in=list(short_ids)).values_list(
            "id", flat=True
        )
    )


def insight_queries_including_deleted(*, project_id: int, insight_ids: Collection[int]) -> dict[int, JsonValue]:
    """The saved query of each of these insights in the project's environments, deleted ones included."""
    if not insight_ids:
        return {}
    rows = Insight.objects_including_soft_deleted.filter(team__project_id=project_id, id__in=list(insight_ids))
    return dict(rows.values_list("id", "query"))


def insight_short_ids_hidden_from_user(
    *, project_id: int, user_id: int, insight_ids: Collection[int]
) -> dict[int, str]:
    """The short id of each of these insights in the project's environments that the user may not view, deleted
    ones included. Each insight resolves under the rules of its own environment."""
    if not insight_ids:
        return {}
    rows = list(
        Insight.objects_including_soft_deleted.filter(
            team__project_id=project_id, id__in=list(insight_ids)
        ).values_list("id", "short_id", "team_id", "created_by_id")
    )
    subject = Subject(user_id=user_id)
    can_view = authorization.check(
        [
            CheckRequest(
                resource=Resource(
                    type=ResourceType.INSIGHT, id=str(insight_id), project_id=team_id, created_by_id=created_by_id
                ),
                action=Action.VIEW,
                subject=subject,
            )
            for insight_id, _, team_id, created_by_id in rows
        ]
    )
    return {insight_id: short_id for (insight_id, short_id, _, _), allowed in zip(rows, can_view) if not allowed}


def insight_ids_named_like(*, team_id: int, search: str) -> set[int]:
    """Live insights of this team whose name contains ``search``, ignoring case, in one query.

    The generated name counts only for an insight without a saved name, so a match is the name the insight shows.
    """
    return logic.insight_ids_named_like(team_id=team_id, search=search)


def recent_viewers_by_insight(
    *, team_id: int, insight_ids: Collection[int], since: datetime, max_per_insight: int
) -> dict[int, list["User"]]:
    """The people who most recently looked at each of these insights, newest first.

    One query for the whole batch, so a caller rendering a list of insights does not go per-row.
    """
    return logic.recent_viewers_by_insight(
        team_id=team_id, insight_ids=insight_ids, since=since, max_per_insight=max_per_insight
    )


def viewer_counts_by_insight(*, team_id: int, insight_ids: Collection[int], since: datetime) -> dict[int, int]:
    """How many people looked at each of these insights since the given time, in one query.

    Shared and embedded views have no viewer, so they are not counted. Insights nobody viewed are left out.
    """
    return logic.viewer_counts_by_insight(team_id=team_id, insight_ids=insight_ids, since=since)


def insights_referencing_action(*, team_id: int, action_id: int, limit: int) -> list[InsightActionReference]:
    """Up to `limit` live saved insights of the team whose query or filters reference the action."""
    return logic.insights_referencing_action(team_id=team_id, action_id=action_id, limit=limit)


def count_insights_referencing_actions(*, team_id: int, action_ids: Sequence[int]) -> dict[int, int]:
    """For each action, how many live saved insights of the team reference it. An action without one is absent."""
    return logic.count_insights_referencing_actions(team_id=team_id, action_ids=action_ids)


def map_stale_to_latest(stale_variables: dict, latest_variables: list[InsightVariableDefinition]) -> dict:
    """Refresh an insight's stored variables against the team's latest variable definitions."""
    return logic.map_stale_to_latest(stale_variables, latest_variables)


def get_query_specific_instructions(kind: str) -> str:
    """Analysis guidance for a query kind, used by LLM insight and subscription summaries."""
    return logic.get_query_specific_instructions(kind)


def get_or_create_saved_insight(
    *,
    team_id: int,
    user_id: int | None,
    short_id: str,
    name: str | None,
    description: str | None,
    query: dict[str, object] | None,
    revive_deleted: bool = True,
    saved: bool = True,
) -> tuple[int, bool]:
    """Create an insight, optionally restoring a soft-deleted short-ID collision.

    `saved=False` keeps the insight out of the saved insights list, for an insight that only a hidden dashboard shows.
    """
    return logic.get_or_create_saved_insight(
        team_id=team_id,
        user_id=user_id,
        short_id=short_id,
        name=name,
        description=description,
        query=query,
        revive_deleted=revive_deleted,
        saved=saved,
    )


def create_sample_insight(*, team_id: int, name: str, description: str, query: dict[str, Any]) -> int:
    """Create an insight that PostHog generates for a dashboard, with no author, and return its id."""
    return logic.create_sample_insight(team_id=team_id, name=name, description=description, query=query)


def create_saved_insight(
    *, team_id: int, user_id: int, name: str, description: str, query: dict[str, JsonValue]
) -> int:
    """Create a saved insight with a new short id, authored by this user, and return its id."""
    return logic.create_saved_insight(team_id=team_id, user_id=user_id, name=name, description=description, query=query)


def update_insight_description_and_query(
    *, team_id: int, insight_id: int, description: str, query: dict[str, Any]
) -> None:
    """Replace the description and query of a live insight as the system, with no access check.

    Does nothing when the team has no live insight with this id.
    """
    logic.update_insight_description_and_query(
        team_id=team_id, insight_id=insight_id, description=description, query=query
    )


def saved_insight_for_update(*, team: Team, user: User, short_id: str) -> SavedInsightDefinition | None:
    access_control = UserAccessControl(user=user, team=team, organization_id=str(team.organization_id))
    if not access_control.check_access_level_for_resource("insight", "editor"):
        return None
    insight = Insight.objects.filter(team=team, short_id=short_id, deleted=False).first()
    if insight is None:
        return None
    if not access_control.check_access_level_for_object(insight, "editor"):
        return None
    return SavedInsightDefinition(
        id=insight.pk, short_id=insight.short_id, name=insight.name, query=insight.query or {}
    )


def user_can_view_insight(*, team: Team, user: User, insight_id: int) -> bool:
    """Whether the user may view the insight, which can live in any environment of the team's project."""
    insight = Insight.objects.filter(pk=insight_id, team__project_id=team.project_id, deleted=False).first()
    if insight is None:
        return False
    access_control = UserAccessControl(user=user, team=team, organization_id=str(team.organization_id))
    return access_control.check_access_level_for_object(insight, "viewer")


def insight_ids_created_by(*, team_id: int, user_id: int, insight_ids: Collection[int] | None = None) -> set[int]:
    """The ids of this team's insights the user created, deleted ones included, among ``insight_ids`` when given.
    Access control exempts a creator from object rules on their own insights."""
    insights = Insight.objects.filter(team_id=team_id, created_by_id=user_id)
    if insight_ids is not None:
        insights = insights.filter(id__in=insight_ids)
    return set(insights.values_list("id", flat=True))


def viewable_insight_ids(*, access_control: UserAccessControl, team_id: int, insight_ids: Collection[int]) -> set[int]:
    """The ids among ``insight_ids`` of this team's insights the user may view, deleted ones included, as the
    alert API's read gate narrows them."""
    if not insight_ids:
        return set()
    insights = access_control.filter_queryset_by_access_level(
        Insight.objects.filter(team_id=team_id, id__in=insight_ids), resource="insight"
    )
    return set(insights.values_list("id", flat=True))


def viewable_insights(*, team: Team, user: User, insight_ids: Collection[int]) -> list[ViewableInsight]:
    """The live insights of this team among ``insight_ids`` that the user may view, in one query."""
    if not insight_ids:
        return []
    access_control = UserAccessControl(user=user, team=team, organization_id=str(team.organization_id))
    insights = access_control.filter_queryset_by_access_level(
        Insight.objects.filter(team_id=team.id, id__in=insight_ids, deleted=False), resource="insight"
    )
    return [
        ViewableInsight(id=insight_id, short_id=short_id, name=name or derived_name)
        for insight_id, short_id, name, derived_name in insights.values_list("id", "short_id", "name", "derived_name")
    ]


def viewable_saved_queries(*, team: Team, user: User, short_ids: Collection[str]) -> list[ViewableInsightQuery]:
    """The stored queries of this team's live insights among ``short_ids`` that the user may view."""
    if not short_ids:
        return []
    access_control = UserAccessControl(user=user, team=team, organization_id=str(team.organization_id))
    insights = access_control.filter_queryset_by_access_level(
        Insight.objects.filter(team_id=team.id, short_id__in=short_ids, deleted=False), resource="insight"
    )
    return [
        ViewableInsightQuery(short_id=short_id, query=query)
        for short_id, query in insights.values_list("short_id", "query")
        if isinstance(query, dict) and query
    ]


def save_saved_insight_query(
    *, team: Team, user: User, insight_id: int, expected_query: dict[str, Any], query: dict[str, Any]
) -> str | None:
    from posthog.api.sharing_publish_gate import insight_query_access_error  # noqa: PLC0415, I001 — avoids HogQL import cycle

    with transaction.atomic():
        insight = Insight.objects.select_for_update().filter(team=team, pk=insight_id, deleted=False).first()
        if insight is None:
            return "Insight not found. Read it again and retry."
        if insight.query != expected_query:
            return "This insight changed while generating the update. Read it again and retry."
        access_control = UserAccessControl(user=user, team=team, organization_id=str(team.organization_id))
        if not access_control.check_access_level_for_resource(
            "insight", "editor"
        ) or not access_control.check_access_level_for_object(insight, "editor"):
            return "You no longer have permission to edit this insight."
        if error := insight_query_access_error(user, insight, query, access_control):
            return error
        insight.query = query
        insight.saved = True
        insight.last_modified_by = user
        insight.save(update_fields=["query", "saved", "last_modified_by", "updated_at"])
    return None


def viewable_insight_definitions(
    *, team: Team, user: User, short_ids: Collection[str]
) -> dict[str, SavedInsightDefinition]:
    access_control = UserAccessControl(user=user, team=team, organization_id=str(team.organization_id))
    insights = list(Insight.objects.filter(team__project_id=team.project_id, short_id__in=short_ids, deleted=False))
    denied = set(
        access_control.denied_object_ids(
            "insight", ((str(insight.pk), insight.team_id, insight.created_by_id) for insight in insights), "viewer"
        )
    )
    return {
        insight.short_id: SavedInsightDefinition(
            id=insight.pk,
            short_id=insight.short_id,
            name=insight.name or insight.derived_name,
            query=insight.query or {},
        )
        for insight in insights
        if str(insight.pk) not in denied
    }


def viewable_insights_are_trends(*, team: Team, user: User, short_ids: Collection[str]) -> dict[str, bool]:
    """Whether each insight the person can view is a trends insight, by short ID. Other insights are left out."""
    return {
        short_id: (definition.query.get("source") or {}).get("kind") == "TrendsQuery"
        for short_id, definition in viewable_insight_definitions(team=team, user=user, short_ids=short_ids).items()
    }


def insight_query_complete(*, team: Team, query_id: str) -> bool:
    from products.product_analytics.backend import insight_series

    return insight_series.query_complete(team=team, query_id=query_id)


def insight_series_supported(*, query: dict[str, Any], dashboard: InsightDashboardContext | None = None) -> bool:
    from products.product_analytics.backend import insight_series

    return insight_series.supports_series(query=query, dashboard=dashboard)


def get_insight_series(
    *,
    team: Team,
    user: User,
    short_id: str,
    dashboard: InsightDashboardContext | None = None,
    blocking: bool = False,
    wait_until: float | None = None,
    raise_on_pending: bool = False,
) -> InsightSeries | None:
    insight = Insight.objects.filter(team__project_id=team.project_id, short_id=short_id, deleted=False).first()
    if insight is None:
        return None
    access_control = UserAccessControl(user=user, team=team, organization_id=str(team.organization_id))
    if access_control.denied_object_ids(
        "insight", [(str(insight.pk), insight.team_id, insight.created_by_id)], "viewer"
    ):
        return None
    from products.product_analytics.backend import (  # noqa: PLC0415 -- insight_series imports the query runner, which imports this facade
        insight_series,
    )

    return insight_series.insight_series(
        team,
        user,
        short_id=insight.short_id,
        name=insight.name or insight.derived_name,
        query=insight.query or {},
        dashboard=dashboard,
        blocking=blocking,
        wait_until=wait_until,
        raise_on_pending=raise_on_pending,
    )
