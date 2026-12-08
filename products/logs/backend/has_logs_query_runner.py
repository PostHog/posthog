import datetime as dt

from django.core.cache import cache

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.parser import parse_select
from posthog.hogql.property_access_types import RestrictedProperty
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
from posthog.models import Team

HAS_LOGS_CACHE_TTL = int(dt.timedelta(days=7).total_seconds())
# Short, so a team that starts sending logs sees them in replay within minutes.
HAS_NO_LOGS_CACHE_TTL = int(dt.timedelta(minutes=5).total_seconds())


class HasLogsQueryRunner:
    def __init__(self, team: Team, restricted_properties: set[RestrictedProperty] | None = None):
        self.team = team
        self.restricted_properties = restricted_properties or set()

    def run(self) -> bool:
        query = parse_select("SELECT 1 FROM logs LIMIT 1")
        assert isinstance(query, ast.SelectQuery)

        response = execute_hogql_query(
            query_type="HasLogsQuery",
            query=query,
            team=self.team,
            context=HogQLContext(team_id=self.team.pk, restricted_properties=self.restricted_properties),
            workload=Workload.LOGS,
        )

        return len(response.results) > 0


def team_has_logs(
    team: Team, cache_negative: bool = False, *, restricted_properties: set[RestrictedProperty] | None = None
) -> bool:
    """Whether the team has logs that a reader with `restricted_properties` may see. Any property rule hides
    PostHog's own pipeline logs, so every restricted reader shares one answer."""
    restricted = restricted_properties or set()
    cache_key = f"team:{team.id}:has_logs" + (":restricted" if restricted else "")
    cached = cache.get(cache_key)
    if cached is True or (cache_negative and cached is False):
        return cached

    has_logs = HasLogsQueryRunner(team, restricted).run()
    if has_logs:
        cache.set(cache_key, True, HAS_LOGS_CACHE_TTL)
    elif cache_negative:
        cache.set(cache_key, False, HAS_NO_LOGS_CACHE_TTL)
    return has_logs
