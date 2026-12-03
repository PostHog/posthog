from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.multi_query import MultiQueryPlanner, SharingQuery
from posthog.hogql.parser import parse_select
from posthog.hogql.shared_subquery import SharedSubqueryRule

WINDOW = "timestamp >= '2026-01-01 00:00:00' AND timestamp < '2026-01-08 00:00:00'"
SUMMARY = (
    "SELECT toDate(timestamp) AS day, count() AS events, uniq(distinct_id) AS people FROM events "
    f"WHERE {WINDOW} GROUP BY day"
)
RECENT = "WHERE day >= '2026-01-03'"
EVENTS = f"SELECT day, events FROM ({SUMMARY}) {RECENT} ORDER BY day LIMIT 100"
PEOPLE = f"SELECT day, people FROM ({SUMMARY}) {RECENT} ORDER BY day LIMIT 100"
RAW_ROWS = f"SELECT timestamp, distinct_id FROM events WHERE {WINDOW}"
JOINED = f"SELECT day, events FROM ({SUMMARY}) AS summary JOIN persons ON 1 = 1 LIMIT 100"
RENAMED = f"SELECT d, e FROM (SELECT day AS d, events AS e FROM ({SUMMARY})) WHERE d >= '2026-01-03' LIMIT 100"


def _output_columns(sql: str) -> tuple[str, ...]:
    query = parse_select(sql)
    assert isinstance(query, ast.SelectQuery)
    return tuple(
        expr.alias if isinstance(expr, ast.Alias) else str(expr.chain[-1])
        for expr in query.select
        if isinstance(expr, ast.Alias | ast.Field)
    )


class TestSharedSubqueryRule(SimpleTestCase):
    @parameterized.expand(
        [
            ("other_columns", EVENTS, PEOPLE, True),
            ("no_filter", EVENTS.replace(RECENT, ""), PEOPLE.replace(RECENT, ""), True),
            ("totals_over_the_same_filter", EVENTS, f"SELECT sum(events) AS total FROM ({SUMMARY}) {RECENT}", True),
            ("other_filter", EVENTS, PEOPLE.replace("2026-01-03", "2026-01-04"), False),
            ("other_subquery", EVENTS, PEOPLE.replace("uniq(distinct_id)", "uniqExact(distinct_id)"), False),
            ("filter_on_an_outer_alias", EVENTS.replace("SELECT day, events", "SELECT events AS day"), EVENTS, False),
            (
                "outer_having",
                EVENTS.replace("ORDER BY", "GROUP BY day, events HAVING events > 1 ORDER BY"),
                EVENTS,
                False,
            ),
            ("filter_two_levels_out", RENAMED, RENAMED, False),
            (
                "raw_rows",
                f"SELECT timestamp FROM ({RAW_ROWS}) LIMIT 100",
                f"SELECT distinct_id FROM ({RAW_ROWS}) LIMIT 100",
                False,
            ),
            (
                "scalar_aggregate_over_raw_rows",
                "SELECT event FROM (SELECT event, (SELECT count() FROM events) AS n FROM events) LIMIT 100",
                "SELECT event FROM (SELECT event, (SELECT count() FROM events) AS n FROM events) LIMIT 100",
                False,
            ),
            (
                "array_join_alias_filter",
                f"SELECT day FROM ({SUMMARY}) ARRAY JOIN ['aa', 'b'] AS day WHERE length(day) > 1 LIMIT 100",
                f"SELECT day FROM ({SUMMARY}) ARRAY JOIN ['aa', 'b'] AS day WHERE length(day) > 1 LIMIT 100",
                False,
            ),
            ("joined_subquery", JOINED, JOINED, False),
            (
                "random_subquery",
                EVENTS.replace("count()", "sum(rand())"),
                PEOPLE.replace("count()", "sum(rand())"),
                False,
            ),
            (
                "unnamed_column",
                EVENTS.replace("count() AS events", "count()"),
                EVENTS.replace("count() AS events", "count()"),
                False,
            ),
            ("no_limit", EVENTS.removesuffix(" LIMIT 100"), PEOPLE.removesuffix(" LIMIT 100"), False),
        ]
    )
    def test_only_queries_over_the_same_filtered_subquery_share(
        self, _name: str, first: str, second: str, shares: bool
    ) -> None:
        queries = [
            SharingQuery(
                query_id=query_id,
                query=parse_select(sql),
                context_key="request",
                output_columns=_output_columns(sql),
                sharing_enabled=True,
            )
            for query_id, sql in (("first", first), ("second", second))
        ]

        plan = MultiQueryPlanner([SharedSubqueryRule()]).plan(queries)

        self.assertEqual(
            [group.query_ids for group in plan.groups], [("first", "second")] if shares else [("first",), ("second",)]
        )
