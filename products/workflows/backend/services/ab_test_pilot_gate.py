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
from products.workflows.backend.services.batch_audience import EMAIL_DEDUPE_KEY
from products.workflows.backend.services.blast_radius import get_audience_size

PILOT_MIN_OUTCOMES_PER_ARM: Final = 100
_RECENT_DAYS: Final = 30


def pilot_expected_outcomes(
    team: Team, *, audience_filters: dict, series: dict[str, Any], per_send: bool, deadline_hours: int, user: User
) -> int:
    """One 10% arm of the send's audience, after its email dedupe and cap, times the share of recent broadcast sends
    whose recipient reached the outcome within the deadline. `per_send` counts only outcomes of the same broadcast,
    as a link click is."""
    size = get_audience_size(
        team_id=team.id,
        filters=audience_filters,
        group_type_index=None,
        dedupe_key=EMAIL_DEDUPE_KEY,
        sends_email=True,
        user=user,
    )
    arm_size = min(size.affected, size.limit) // 10
    return _expected_outcomes(team, series, per_send, deadline_hours, arm_size)


def _expected_outcomes(team: Team, series: dict[str, Any], per_send: bool, deadline_hours: int, arm_size: int) -> int:
    """`arm_size` times the share of recent broadcast sends, with a closed window, that reached the outcome in it."""
    now = timezone.now()
    since = now - timedelta(days=_RECENT_DAYS)
    broadcast_ids = [
        str(hog_flow_id)
        for hog_flow_id in HogFlow.objects.filter(
            team_id=team.id, origin_product=HogFlow.OriginProduct.BROADCASTS
        ).values_list("id", flat=True)
    ]
    if not broadcast_ids:
        return 0
    query = parse_select(
        """
        SELECT count(), countIf(hit) FROM (
            SELECT s.uuid AS send,
                max(o.timestamp >= s.sent_at AND o.timestamp <= s.sent_at + toIntervalHour({hours})
                    AND ({any_send} OR o.invocation_id = s.invocation_id)) AS hit
            FROM (
                SELECT uuid, person_id, properties.$workflow_invocation_id AS invocation_id, timestamp AS sent_at
                FROM events
                WHERE event = '$workflows_email_sent' AND timestamp >= {since} AND timestamp <= {closed}
                    AND properties.$workflow_id IN {ids}
            ) AS s
            LEFT JOIN (
                SELECT person_id, properties.$workflow_invocation_id AS invocation_id, timestamp
                FROM events
                WHERE {outcome} AND timestamp >= {since} AND person_id IN (
                    SELECT person_id FROM events
                    WHERE event = '$workflows_email_sent' AND timestamp >= {since} AND properties.$workflow_id IN {ids}
                )
            ) AS o ON s.person_id = o.person_id
            GROUP BY send
        )
        """,
        placeholders={
            "hours": ast.Constant(value=deadline_hours),
            "any_send": ast.Constant(value=not per_send),
            "since": ast.Constant(value=since),
            "closed": ast.Constant(value=now - timedelta(hours=deadline_hours)),
            "ids": ast.Tuple(exprs=[ast.Constant(value=hog_flow_id) for hog_flow_id in broadcast_ids]),
            "outcome": _outcome_expr(team, series),
        },
    )
    with tags_context(product=ProductKey.WORKFLOWS, feature=Feature.QUERY):
        # The sender waits on this estimate before the send starts.
        rows = execute_hogql_query(query=query, team=team, workload=Workload.ONLINE).results or []
    sent, hits = (int(rows[0][0]), int(rows[0][1])) if rows else (0, 0)
    return arm_size * hits // sent if sent else 0


def _outcome_expr(team: Team, series: dict[str, Any]) -> ast.Expr:
    matches: list[ast.Expr] = [property_to_expr(series.get("properties") or [], team)]
    if series.get("kind") == "ActionsNode":
        # matchesAction reads a string as an action's name, and a goal stores its action's id.
        matches.append(ast.Call(name="matchesAction", args=[ast.Constant(value=int(series["id"]))]))
    elif series.get("event"):
        matches.append(
            ast.CompareOperation(
                op=ast.CompareOperationOp.Eq, left=ast.Field(chain=["event"]), right=ast.Constant(value=series["event"])
            )
        )
    return ast.And(exprs=matches)
