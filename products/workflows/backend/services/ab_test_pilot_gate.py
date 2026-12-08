"""Whether a broadcast A/B pilot can expect enough outcomes per arm to be judged by its deadline."""

from datetime import timedelta
from typing import Any, Final

from django.utils import timezone

from posthog.schema import ProductKey

from posthog.hogql import ast
from posthog.hogql.parser import parse_select
from posthog.hogql.property import property_to_expr
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, tags_context
from posthog.clickhouse.workload import Workload
from posthog.models.team.team import Team
from posthog.models.user import User

from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.services.audience_v2 import get_person_audience_count_v2

PILOT_MIN_OUTCOMES_PER_ARM: Final = 100
_RECENT_DAYS: Final = 30


def pilot_expected_outcomes(
    team: Team, *, audience_filters: dict, series: dict[str, Any], per_send: bool, deadline_hours: int, user: User
) -> int:
    """One 10% arm's size times the share of recent broadcast recipients who reached the outcome within the deadline.
    `per_send` counts only outcomes of the same broadcast, as a link click is."""
    arm_size = get_person_audience_count_v2(team, audience_filters, user=user).affected // 10
    return int(arm_size * _recent_broadcast_rate(team, series, per_send, deadline_hours))


def _recent_broadcast_rate(team: Team, series: dict[str, Any], per_send: bool, deadline_hours: int) -> float:
    since = timezone.now() - timedelta(days=_RECENT_DAYS)
    broadcast_ids = [
        str(hog_flow_id)
        for hog_flow_id in HogFlowBatchJob.objects.filter(
            team_id=team.id, created_at__gte=since, hog_flow__origin_product=HogFlow.OriginProduct.BROADCASTS
        )
        .values_list("hog_flow_id", flat=True)
        .distinct()
    ]
    if not broadcast_ids:
        return 0.0
    query = parse_select(
        """
        SELECT count(), countIf(hit) FROM (
            SELECT s.person_id, s.workflow_id,
                max(o.timestamp >= s.sent_at AND o.timestamp <= s.sent_at + toIntervalHour({hours})
                    AND ({any_send} OR o.workflow_id = s.workflow_id)) AS hit
            FROM (
                SELECT person_id, properties.$workflow_id AS workflow_id, min(timestamp) AS sent_at
                FROM events
                WHERE event = '$workflows_email_sent' AND timestamp >= {since} AND properties.$workflow_id IN {ids}
                GROUP BY person_id, workflow_id
            ) AS s
            LEFT JOIN (
                SELECT person_id, properties.$workflow_id AS workflow_id, timestamp
                FROM events
                WHERE {outcome} AND timestamp >= {since}
            ) AS o ON s.person_id = o.person_id
            GROUP BY s.person_id, s.workflow_id
        )
        """,
        placeholders={
            "hours": ast.Constant(value=deadline_hours),
            "any_send": ast.Constant(value=not per_send),
            "since": ast.Constant(value=since),
            "ids": ast.Tuple(exprs=[ast.Constant(value=hog_flow_id) for hog_flow_id in broadcast_ids]),
            "outcome": _outcome_expr(team, series),
        },
    )
    with tags_context(product=ProductKey.WORKFLOWS, feature=Feature.QUERY):
        # The sender waits on this estimate before the send starts.
        rows = execute_hogql_query(query=query, team=team, workload=Workload.ONLINE).results or []
    sent, hits = (int(rows[0][0]), int(rows[0][1])) if rows else (0, 0)
    return hits / sent if sent else 0.0


def _outcome_expr(team: Team, series: dict[str, Any]) -> ast.Expr:
    matches: list[ast.Expr] = [property_to_expr(series.get("properties") or [], team)]
    if series.get("kind") == "ActionsNode":
        matches.append(ast.Call(name="matchesAction", args=[ast.Constant(value=series.get("id"))]))
    elif series.get("event"):
        matches.append(
            ast.CompareOperation(
                op=ast.CompareOperationOp.Eq, left=ast.Field(chain=["event"]), right=ast.Constant(value=series["event"])
            )
        )
    return ast.And(exprs=matches)
