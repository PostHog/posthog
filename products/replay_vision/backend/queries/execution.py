"""How Replay Vision runs a HogQL query: tags scoped to the call, an explicit workload, and a chosen ClickHouse user."""

from typing import Any

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.clickhouse.workload import Workload
from posthog.models import Team, User

# Briefing reads measure pages, actions and events over one window, so a briefing can compare their counts.
BRIEFING_WINDOW_DAYS = 7


def run_query(
    query: ast.SelectQuery | ast.SelectSetQuery,
    *,
    team: Team,
    query_type: str,
    workload: Workload,
    ch_user: ClickHouseUser,
    feature: Feature = Feature.QUERY,
    settings: HogQLGlobalSettings | None = None,
    scanner_id: str | None = None,
    user: User | None = None,
) -> list[Any]:
    """Run `query` and return its rows. Tags go in a context, because a bare tag on a worker thread stays on every later
    query that thread runs and charges those reads to the wrong scanner."""
    tags: dict[str, Any] = {"product": Product.REPLAY_VISION, "feature": feature}
    # An absent scanner keeps the caller's scanner tag, which the estimate refresh sets around the whole estimate.
    if scanner_id is not None:
        tags["scanner_id"] = scanner_id
    with tags_context(**tags):
        response = execute_hogql_query(
            query=query,
            team=team,
            user=user,
            query_type=query_type,
            workload=workload,
            settings=settings,
            ch_user=ch_user,
        )
    return response.results or []
