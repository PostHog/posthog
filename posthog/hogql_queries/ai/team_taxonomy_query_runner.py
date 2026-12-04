from datetime import timedelta

from django.db.models import F, Q
from django.utils import timezone

from posthog.schema import (
    CachedTeamTaxonomyQueryResponse,
    TeamTaxonomyItem,
    TeamTaxonomyQuery,
    TeamTaxonomyQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.parser import parse_select

from posthog.clickhouse.query_tagging import Product, tags_context
from posthog.hogql_queries.ai.utils import TaxonomyCacheMixin
from posthog.hogql_queries.paginators import HogQLHasMorePaginator
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner

from products.event_definitions.backend.models.event_definition import EventDefinition

try:
    from posthog.taxonomy.taxonomy import (
        IGNORED_EVENT_NAMES as IGNORED_EVENT_NAMES,
        WELL_KNOWN_EVENT_NAMES as WELL_KNOWN_EVENT_NAMES,
    )
except ImportError:
    IGNORED_EVENT_NAMES = []
    WELL_KNOWN_EVENT_NAMES = []

DEFAULT_LIMIT = 500

# How far back the event counts reach. Every surface that reports taxonomy freshness reads this,
# so the window the query measures and the window the caller is told about cannot drift apart.
LOOKBACK_DAYS = 30


class TeamTaxonomyQueryRunner(TaxonomyCacheMixin, AnalyticsQueryRunner[TeamTaxonomyQueryResponse]):
    """
    Calculates the top events for a team sorted by count. The EventDefinition model doesn't store the count of events,
    so this query mitigates that.
    """

    query: TeamTaxonomyQuery
    cached_response: CachedTeamTaxonomyQueryResponse
    settings: HogQLGlobalSettings | None

    def __init__(self, *args, settings: HogQLGlobalSettings | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.settings = settings
        self.paginator = HogQLHasMorePaginator(
            limit=self.query.limit or DEFAULT_LIMIT,
            offset=self.query.offset or 0,
        )

    def _calculate(self):
        query = self.to_query()
        hogql = self.response_hogql(query)

        with tags_context(product=Product.MAX_AI):
            self.paginator.execute_hogql_query(
                query_type="TeamTaxonomyQuery",
                query=query,
                team=self.team,
                user=self.user,
                context=self.build_hogql_context(),
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
            )

        results: list[TeamTaxonomyItem] = [
            TeamTaxonomyItem(event=event, count=count) for event, count in self.paginator.results
        ]

        # The counts only see the lookback window, so an event the project defined but did not send in
        # that window has no row at all, and a caller reads it as an event that does not exist. Append
        # those definitions to the last page at count 0, so the caller can tell "not sent recently"
        # apart from "never defined".
        if not self.paginator.has_more():
            listed_events = {item.event for item in results}
            results.extend(
                TeamTaxonomyItem(event=name, count=0) for name in self._event_names_not_seen_recently(listed_events)
            )

        # Pad with the well-known events the project never sent, so a caller can tell "this project
        # does not use it" apart from "the tool did not list it". Only a response that covers the
        # whole taxonomy can make that claim: on a later page `found_events` holds that page alone,
        # so padding there re-emits a high-volume event from an earlier page at count 0, and the
        # caller reads a live event as stale.
        if not self.paginator.has_more() and not self.paginator.offset:
            found_events = {item.event for item in results}
            results.extend(
                TeamTaxonomyItem(event=name, count=0) for name in WELL_KNOWN_EVENT_NAMES if name not in found_events
            )

        return TeamTaxonomyQueryResponse(
            results=results,
            timings=self.paginator.response.timings if self.paginator.response else None,
            hogql=hogql,
            modifiers=self.modifiers,
            **self.paginator.response_params(),
        )

    def get_cache_payload(self) -> dict:
        return {
            **super().get_cache_payload(),
            # When the shape of the results changes, increment this version to invalidate the cache.
            # A cached response outlives the deploy that changed how it is built, so without this a
            # caller keeps reading the old shape until the entry goes stale.
            "schema_version": 3,
        }

    def _event_names_not_seen_recently(self, listed_events: set[str]) -> list[str]:
        # Filter on `last_seen_at` instead of on the counted names: on a later page, `listed_events`
        # holds that page alone, so an event that an earlier page counted is not in it. Ingestion sets
        # `last_seen_at` when it receives an event, so a definition seen before the cutoff has no event
        # in the window. The cap keeps a project with many dormant definitions from turning the last
        # page into an unbounded one, and the order keeps the most recently seen definitions.
        cutoff = timezone.now() - timedelta(days=LOOKBACK_DAYS)
        names = (
            EventDefinition.objects.filter(team_id=self.team.pk)
            .filter(Q(last_seen_at__isnull=True) | Q(last_seen_at__lt=cutoff))
            .exclude(name__in=IGNORED_EVENT_NAMES)
            .order_by(F("last_seen_at").desc(nulls_last=True), "name")
            .values_list("name", flat=True)[: self.paginator.limit + len(listed_events)]
        )
        return [name for name in names if name not in listed_events][: self.paginator.limit]

    def to_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        query = parse_select(
            """
                SELECT
                    event,
                    count() as count
                FROM events
                WHERE
                    timestamp >= now () - INTERVAL {lookback_days} DAY
                GROUP BY
                    event
                ORDER BY
                    count DESC,
                    event ASC
            """,
            placeholders={"lookback_days": ast.Constant(value=LOOKBACK_DAYS)},
        )

        if IGNORED_EVENT_NAMES:
            assert isinstance(query, ast.SelectQuery)
            ignored_constants: list[ast.Expr] = [ast.Constant(value=name) for name in IGNORED_EVENT_NAMES]
            filter_expr = ast.CompareOperation(
                left=ast.Field(chain=["event"]),
                op=ast.CompareOperationOp.NotIn,
                right=ast.Array(exprs=ignored_constants),
            )
            if query.where:
                query.where = ast.And(exprs=[query.where, filter_expr])
            else:
                query.where = filter_expr

        return query
