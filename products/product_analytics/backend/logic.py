import json
from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.contrib.postgres.aggregates import ArrayAgg
from django.db import connection, router
from django.db.models import Count, Max, OuterRef, Q, QuerySet, Subquery, TextField, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce
from django.utils.timezone import now

from pydantic import JsonValue

from posthog.ingress.dispatch.database import bounded_statement_timeout
from posthog.resource_references.contracts import ReferencingResource

from products.actions.backend.facade.enums import ACTION_REFERENCE_JSONPATH, ACTIONS_ARRAY_JSONPATH
from products.product_analytics.backend.facade.contracts import (
    InsightActionReference,
    InsightVariableDefinition,
    SavedTrendsInsight,
)
from products.product_analytics.backend.models.insight import Insight, InsightAgentRead, InsightViewed
from products.product_analytics.backend.models.insight_explanation import InsightExplanation
from products.product_analytics.backend.models.insight_variable import InsightVariable

if TYPE_CHECKING:
    from posthog.models.team import Team
    from posthog.models.user import User

# The columns `InsightVariableDefinition` carries; `values` and `values_query` stay on the row.
VARIABLE_DEFINITION_FIELDS = ("id", "name", "code_name", "type", "default_value", "is_multi")


def insight_variables_for_team(team_id: int) -> QuerySet[InsightVariable]:
    return InsightVariable.objects.filter(team_id=team_id).only(*VARIABLE_DEFINITION_FIELDS).order_by("name")


def insight_variables_by_ids(team_id: int, ids: Collection[str | UUID]) -> QuerySet[InsightVariable]:
    return InsightVariable.objects.filter(team_id=team_id, id__in=ids).only(*VARIABLE_DEFINITION_FIELDS)


def insight_variables_by_code_names(team_id: int, code_names: Collection[str]) -> QuerySet[InsightVariable]:
    return InsightVariable.objects.filter(team_id=team_id, code_name__in=code_names).only(*VARIABLE_DEFINITION_FIELDS)


def create_insight_variable(
    *, team_id: int, name: str, type: str, code_name: str | None, default_value: Any, is_multi: bool
) -> InsightVariable:
    return InsightVariable.objects.create(
        team_id=team_id, name=name, type=type, code_name=code_name, default_value=default_value, is_multi=is_multi
    )


def lock_insight_for_evaluation(*, team_id: int, insight_id: int) -> bool:
    return (
        Insight.objects_including_soft_deleted.select_for_update(no_key=True)
        .filter(id=insight_id, team_id=team_id)
        .values_list("id", flat=True)
        .first()
        is not None
    )


def store_backfilled_query_metadata(
    *, insight_id: int, query_at_read: dict[str, Any], query_metadata: dict[str, Any]
) -> bool:
    needs_metadata = Q(query_metadata__isnull=True) | Q(query_metadata={}) | Q(query_metadata__properties__isnull=True)
    return (
        Insight.objects_including_soft_deleted.filter(needs_metadata, id=insight_id, query=query_at_read).update(
            query_metadata=query_metadata
        )
        > 0
    )


def record_insight_view(*, insight_id: int, team_id: int | None, user_id: int | None) -> None:
    InsightViewed.objects.update_or_create(  # type: ignore[misc]  # nullable FKs; django-stubs drops None from *_id lookups
        insight_id=insight_id, team_id=team_id, user_id=user_id, defaults={"last_viewed_at": now()}
    )


AGENT_READ_DAYS_KEPT = 35
AGENT_READ_DELETE_BATCH = 10_000
AGENT_READ_WRITE_TIMEOUT_MS = 500


def record_agent_insight_read(*, team: "Team", user_id: int, insight_id: int) -> None:
    team_id = team.parent_team_id or team.id
    day = now().astimezone(team.timezone_info).date()
    with bounded_statement_timeout(AGENT_READ_WRITE_TIMEOUT_MS, aliases=[router.db_for_write(InsightAgentRead)]):
        InsightAgentRead.objects.for_team(team_id, canonical=True).bulk_create(
            [InsightAgentRead(team_id=team_id, user_id=user_id, insight_id=insight_id, day=day)],
            ignore_conflicts=True,
        )


def insight_reads_by_agents(
    *, team_id: int, user_id: int, since: date, min_days: int, limit: int
) -> list[tuple[str, list[date]]]:
    return list(
        InsightAgentRead.objects.for_team(team_id)
        .filter(user_id=user_id, day__gte=since, insight__deleted=False, insight__saved=True)
        .values("insight__short_id")
        .annotate(read_days=ArrayAgg("day", order_by="day"), days=Count("day"), last_day=Max("day"))
        .filter(days__gte=min_days)
        .order_by("-last_day")
        .values_list("insight__short_id", "read_days")[:limit]
    )


def delete_agent_insight_reads_for_teams(team_ids: Collection[int]) -> None:
    _delete_in_batches(InsightAgentRead.objects.unscoped().filter(team_id__in=team_ids))


def expire_agent_insight_reads() -> None:
    oldest = now().date() - timedelta(days=AGENT_READ_DAYS_KEPT)
    _delete_in_batches(InsightAgentRead.objects.unscoped().filter(day__lt=oldest))


def _delete_in_batches(reads: QuerySet[InsightAgentRead]) -> None:
    writer = reads.using(router.db_for_write(InsightAgentRead))
    while batch := list(writer.values_list("id", flat=True)[:AGENT_READ_DELETE_BATCH]):
        writer.filter(id__in=batch).delete()


def record_insight_views(*, team_id: int, user_id: int, last_viewed_at_by_insight_id: Mapping[int, datetime]) -> None:
    InsightViewed.objects.bulk_create(
        [
            InsightViewed(team_id=team_id, user_id=user_id, insight_id=insight_id, last_viewed_at=last_viewed_at)
            for insight_id, last_viewed_at in last_viewed_at_by_insight_id.items()
        ],
        update_conflicts=True,
        unique_fields=["team", "user", "insight"],
        update_fields=["last_viewed_at"],
    )


def with_last_viewed_at(insights: QuerySet) -> QuerySet:
    last_viewed_at = (
        InsightViewed.objects.filter(insight=OuterRef("pk")).order_by("-last_viewed_at").values("last_viewed_at")[:1]
    )
    return insights.annotate(last_viewed_at=Subquery(last_viewed_at))


def recently_viewed_insights(*, team_id: int, user_id: int, limit: int) -> list[Insight]:
    views = (
        InsightViewed.objects.filter(team_id=team_id, user_id=user_id)
        .select_related("insight")
        .exclude(insight__deleted=True)
        .only("insight", "last_viewed_at")
        .order_by("-last_viewed_at")[:limit]
    )

    recently_viewed = []
    for view in views:
        insight = view.insight
        insight.last_viewed_at = view.last_viewed_at
        recently_viewed.append(insight)
    return recently_viewed


def insights_including_soft_deleted_for_team(*, team_id: int, insight_ids: Collection[int]) -> list[Insight]:
    return list(Insight.objects_including_soft_deleted.filter(team_id=team_id, id__in=insight_ids))


def saved_trends_insights(
    *,
    team_ids: Collection[int],
    insight_ids: Collection[int],
    intervals: Collection[str],
    excluded_displays: Collection[str],
) -> list[SavedTrendsInsight]:
    if not team_ids or not insight_ids:
        return []
    rows = (
        # Every row stays inside `team_ids`, which the caller resolved; the ids only narrow that set.
        # nosemgrep: idor-lookup-without-team
        Insight.objects.filter(team_id__in=team_ids, id__in=insight_ids, saved=True)
        .annotate(
            # A wrapper node holds the trends query in `source`.
            trends_kind=Coalesce(KT("query__source__kind"), KT("query__kind")),
            trends_interval=Coalesce(
                KT("query__source__interval"), KT("query__interval"), Value("day"), output_field=TextField()
            ),
            trends_display=Coalesce(
                KT("query__source__trendsFilter__display"),
                KT("query__trendsFilter__display"),
                Value(""),
                output_field=TextField(),
            ),
        )
        .filter(trends_kind="TrendsQuery", trends_interval__in=intervals)
        .exclude(trends_display__in=excluded_displays)
        .order_by("team_id", "id")
        .values_list("team_id", "id", "trends_interval")
    )
    return [
        SavedTrendsInsight(team_id=team_id, insight_id=insight_id, interval=interval)
        for team_id, insight_id, interval in rows
    ]


def insight_ids_viewed_since(*, team_ids: Collection[int], since: datetime) -> set[int]:
    if not team_ids:
        return set()
    return set(
        InsightViewed.objects.filter(team_id__in=team_ids, last_viewed_at__gte=since, user__isnull=False)
        .values_list("insight_id", flat=True)
        .distinct()
    )


def insight_ids_modified_since(*, team_ids: Collection[int], since: datetime) -> set[int]:
    if not team_ids:
        return set()
    return set(
        Insight.objects.filter(team_id__in=team_ids, saved=True, last_modified_at__gte=since).values_list(
            "id", flat=True
        )
    )


def insight_ids_by_short_ids(*, team_id: int, short_ids: Collection[str]) -> set[int]:
    if not short_ids:
        return set()
    return set(
        Insight.objects.filter(team_id=team_id, short_id__in=list(short_ids), deleted=False).values_list(
            "id", flat=True
        )
    )


def insight_ids_named_like(*, team_id: int, search: str) -> set[int]:
    unnamed = Q(name__isnull=True) | Q(name="")
    return set(
        Insight.objects.filter(team_id=team_id, deleted=False)
        .filter(Q(name__icontains=search) | (unnamed & Q(derived_name__icontains=search)))
        .values_list("id", flat=True)
    )


def recent_viewers_by_insight(
    *, team_id: int, insight_ids: Collection[int], since: datetime, max_per_insight: int
) -> dict[int, list["User"]]:
    views = (
        InsightViewed.objects.filter(
            team_id=team_id,
            insight_id__in=insight_ids,
            last_viewed_at__gte=since,
            user__isnull=False,
        )
        .select_related("user")
        .order_by("insight_id", "-last_viewed_at")
    )

    viewers_by_insight: dict[int, list[User]] = {}
    for view in views:
        if view.user is None:
            continue
        bucket = viewers_by_insight.setdefault(view.insight_id, [])
        if len(bucket) < max_per_insight:
            bucket.append(view.user)
    return viewers_by_insight


def viewer_counts_by_insight(*, team_id: int, insight_ids: Collection[int], since: datetime) -> dict[int, int]:
    # InsightViewed holds one row per team, user and insight, so counting rows counts viewers.
    rows = (
        InsightViewed.objects.filter(
            team_id=team_id,
            insight_id__in=insight_ids,
            last_viewed_at__gte=since,
            user__isnull=False,
        )
        .values("insight_id")
        .annotate(viewers=Count("id"))
        .values_list("insight_id", "viewers")
    )
    return dict(rows)


def map_stale_to_latest(stale_variables: dict, latest_variables: list[InsightVariableDefinition]) -> dict:
    # Keep the variables in an insight up to date based on variable code names that exist
    current_variables = stale_variables
    insight_variables = latest_variables
    final_variables = {}

    # Create a lookup for insight variables by code_name for quick access
    insight_variables_by_code_name = {var.code_name: var for var in insight_variables}

    # For each variable in current_variables, update with data from insight_variables if code_name matches
    for _, v in current_variables.items():
        code_name = v.get("code_name")
        if code_name in insight_variables_by_code_name:
            # Update the variable with corresponding data from insight_variables
            matched_var = insight_variables_by_code_name[code_name]
            # Add attributes from matched_var that can be serialized to JSON
            final_variables[str(matched_var.id)] = {
                **v,
                "code_name": matched_var.code_name,
                "variableId": str(matched_var.id),
            }

    return final_variables


def get_query_specific_instructions(kind: str) -> str:
    if kind == "TrendsQuery":
        return (
            "Focus on identifying significant changes in volume, growth trends, and seasonality. "
            "Compare the current period to the start. Identify which breakdown segment (if any) is driving the trend."
        )
    elif kind == "FunnelsQuery":
        return (
            "Focus on conversion rates between steps. When there are three or more steps, name the step-to-step "
            "transition with the largest loss. When there are only two steps (one transition), describe the single "
            "drop-off directly without superlatives like 'the biggest' or 'the main bottleneck' — there is nothing "
            "to compare it against. Compare conversion across breakdown segments if available."
        )
    elif kind == "RetentionQuery":
        return (
            "Focus on the retention curve shape. Identify when the drop-off stabilizes. "
            "Compare retention rates between different cohorts or breakdown segments."
        )
    elif kind == "StickinessQuery":
        return "Focus on how frequently users engage. Identify if there is a core group of power users."
    elif kind == "LifecycleQuery":
        return "Focus on the balance between new, returning, resurrecting, and dormant users. Identify which group is dominating the total count."

    return "Focus on the most significant patterns and anomalies in the data."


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
    insight, created = Insight.objects_including_soft_deleted.get_or_create(
        team_id=team_id,
        short_id=short_id,
        defaults={"created_by_id": user_id, "name": name, "description": description, "query": query, "saved": saved},
    )
    if insight.deleted and revive_deleted:
        insight.deleted = False
        insight.save(update_fields=["deleted"])
    return insight.id, created


def create_sample_insight(*, team_id: int, name: str, description: str, query: dict[str, Any]) -> int:
    return Insight.objects.create(team_id=team_id, name=name, description=description, is_sample=True, query=query).id


def create_saved_insight(
    *, team_id: int, user_id: int, name: str, description: str, query: dict[str, JsonValue]
) -> int:
    return Insight.objects.create(
        team_id=team_id, created_by_id=user_id, name=name, description=description, query=query, saved=True
    ).id


def update_insight_description_and_query(
    *, team_id: int, insight_id: int, description: str, query: dict[str, Any]
) -> None:
    insight = Insight.objects.filter(team_id=team_id, pk=insight_id).first()
    if insight is None:
        return
    insight.description = description
    insight.query = query
    insight.save()


def create_insight_explanation(
    *, team_id: int, insight_id: int, user_id: int, data: dict[str, Any]
) -> InsightExplanation:
    return InsightExplanation.objects.for_team(team_id).create(
        team_id=team_id, insight_id=insight_id, created_by_id=user_id, data=data
    )


def update_insight_explanation(
    *, team_id: int, insight_id: int, explanation_id: UUID, user_id: int, data: dict[str, Any]
) -> InsightExplanation | None:
    explanation = (
        InsightExplanation.objects.for_team(team_id)
        .select_related("created_by")
        .filter(insight_id=insight_id, id=explanation_id, created_by_id=user_id)
        .first()
    )
    if explanation is None:
        return None
    explanation.data = data
    explanation.save(update_fields=["data"])
    return explanation


def insights_referencing_action(*, team_id: int, action_id: int, limit: int) -> list[InsightActionReference]:
    vars_json = json.dumps({"id": action_id, "id_str": str(action_id)})
    rows = (
        # nosemgrep: python.django.security.audit.query-set-extra.avoid-query-set-extra (parameterized via params)
        Insight.objects.filter(team_id=team_id, deleted=False)
        .extra(
            where=[
                f"""
                jsonb_path_exists(query, '{ACTION_REFERENCE_JSONPATH}', %s::jsonb)
                OR jsonb_path_exists(filters, '{ACTION_REFERENCE_JSONPATH}', %s::jsonb)
                OR jsonb_path_exists(filters, '{ACTIONS_ARRAY_JSONPATH}', %s::jsonb)
                """
            ],
            params=[vars_json] * 3,
        )
        .values("id", "short_id", "name", "derived_name", "created_at", "created_by_id")
    )
    return [InsightActionReference(**row) for row in rows[:limit]]


def insights_referencing_event(*, project_id: int, event: str, limit: int) -> list[ReferencingResource]:
    # The dashboards facade imports posthog.hogql.query, which imports this module through the product facade.
    from products.dashboards.backend.facade.api import insight_has_listed_tile  # noqa: PLC0415

    # `query_metadata.events` holds the events of the insight's query, the events behind its actions included,
    # as of its last save. Containment on the whole column, so the GIN index on query_metadata applies.
    rows = (
        Insight.objects.filter(team__project_id=project_id, deleted=False)
        .filter(Q(saved=True) | insight_has_listed_tile())
        .filter(query_metadata__contains={"events": [event]})
        .order_by("-last_modified_at", "id")
        .values("id", "short_id", "team_id", "name", "derived_name", "created_at", "created_by_id")
    )
    return [
        ReferencingResource(
            id=str(row["id"]),
            url_id=row["short_id"],
            team_id=row["team_id"],
            name=row["name"] or row["derived_name"],
            created_at=row["created_at"],
            created_by_id=row["created_by_id"],
        )
        for row in rows[:limit]
    ]


def count_insights_referencing_actions(*, team_id: int, action_ids: Sequence[int]) -> dict[int, int]:
    if not action_ids:
        return {}
    insight_table = Insight._meta.db_table
    # nosemgrep: python.django.security.audit.raw-query.avoid-raw-sql (parameterized via %s)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT aid, count(*) FROM unnest(%s::int[]) AS aid
            CROSS JOIN LATERAL (
                SELECT 1 FROM {insight_table}
                WHERE team_id = %s AND NOT deleted
                AND (
                    jsonb_path_exists(query, '{ACTION_REFERENCE_JSONPATH}', jsonb_build_object('id', aid, 'id_str', aid::text))
                    OR jsonb_path_exists(filters, '{ACTION_REFERENCE_JSONPATH}', jsonb_build_object('id', aid, 'id_str', aid::text))
                    OR jsonb_path_exists(filters, '{ACTIONS_ARRAY_JSONPATH}', jsonb_build_object('id', aid, 'id_str', aid::text))
                )
            ) AS matched
            GROUP BY aid
            """,
            [list(action_ids), team_id],
        )
        return dict(cursor.fetchall())


def insight_explanation(*, team_id: int, insight_id: int, explanation_id: UUID) -> InsightExplanation | None:
    return (
        InsightExplanation.objects.for_team(team_id)
        .select_related("created_by")
        .filter(insight_id=insight_id, id=explanation_id)
        .first()
    )
