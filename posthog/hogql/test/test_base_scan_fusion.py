from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.base_scan_fusion import BaseScanFusionRule, FusedScanRouter
from posthog.hogql.batch import BatchQueryResult
from posthog.hogql.multi_query import MultiQueryPlanner, SharingQuery
from posthog.hogql.parser import parse_select

WINDOW = "timestamp >= '2026-01-01 00:00:00' AND timestamp < '2026-01-08 00:00:00'"
INNER = (
    "SELECT count() AS total, toStartOfDay(timestamp) AS day FROM events "
    f"WHERE event = '$pageview' AND {WINDOW} GROUP BY day"
)
DAILY = f"SELECT groupArray(day) AS days, groupArray(total) AS totals FROM ({INNER})"
SAMPLED = DAILY.replace("FROM events", "FROM events SAMPLE 0.1")
JOINED = DAILY.replace("FROM events", "FROM events JOIN persons ON persons.id = person_id")
ROWS = f"SELECT day AS days, total AS totals FROM ({INNER}) ORDER BY days LIMIT 100"
BY_BROWSER = (
    "SELECT groupArray(browser) AS browsers, groupArray(total) AS totals FROM (SELECT count() AS total, "
    f"ifNull(properties.$browser, 'none') AS browser FROM events WHERE event = '$pageview' AND {WINDOW} "
    "GROUP BY browser) WHERE browser IS NOT NULL"
)
# Each wrapper names the column twice. Tracing it without a cache doubles the work per wrapper and never returns.
_WRAPPERS = 60
WRAPPED = (
    "SELECT groupArray(browser) AS browsers, groupArray(total) AS totals FROM "
    + "(SELECT total, if(browser = '', browser, browser) AS browser FROM " * _WRAPPERS
    + "(SELECT count() AS total, ifNull(properties.$browser, 'none') AS browser FROM events "
    + f"WHERE event = '$pageview' AND {WINDOW} GROUP BY browser)"
    + ")" * _WRAPPERS
    + " WHERE browser IS NOT NULL"
)
BY_RAW_BROWSER = BY_BROWSER.replace("ifNull(properties.$browser, 'none')", "properties.$browser")
TOTAL = f"SELECT count() AS total FROM events WHERE event = '$pageview' AND {WINDOW}"
SIGNED_UP = f"(SELECT distinct_id FROM events WHERE event = 'signup' AND {WINDOW})"
IN_SUBQUERY = f" AND distinct_id IN {SIGNED_UP} GROUP BY"
NOT_IN_SUBQUERY = f" AND distinct_id NOT IN {SIGNED_UP} GROUP BY"
SCALAR_SUBQUERY = " AND toHour(timestamp) > (SELECT 3) GROUP BY"


def _output_columns(sql: str) -> tuple[str, ...]:
    query = parse_select(sql)
    assert isinstance(query, ast.SelectQuery)
    return tuple(expr.alias for expr in query.select if isinstance(expr, ast.Alias))


class TestBaseScanFusionRule(SimpleTestCase):
    @parameterized.expand(
        [
            ("another_filter", DAILY, DAILY.replace(" GROUP BY", " AND properties.$browser = 'Chrome' GROUP BY"), True),
            ("another_aggregate", DAILY, DAILY.replace("count()", "ifNull(avg(toFloat(properties.price)), 0)"), True),
            ("another_event", DAILY, DAILY.replace("$pageview", "signup"), False),
            ("another_window", DAILY, DAILY.replace("2026-01-08", "2026-01-09"), False),
            ("another_grouping", DAILY, DAILY.replace("toStartOfDay", "toStartOfWeek"), False),
            ("sampled_events", SAMPLED, SAMPLED, False),
            ("joined_events", JOINED, JOINED, False),
            ("many_rows_with_a_limit", ROWS, ROWS.replace("count()", "uniq(distinct_id)"), True),
            ("many_rows_without_a_limit", ROWS.removesuffix(" LIMIT 100"), ROWS.removesuffix(" LIMIT 100"), False),
            ("flat_totals", TOTAL, TOTAL.replace("count()", "uniq(distinct_id)"), True),
            ("flat_grouped_rows", INNER + " LIMIT 100", INNER + " LIMIT 100", False),
            ("inner_limit", DAILY, DAILY.replace("GROUP BY day", "GROUP BY day LIMIT 3"), False),
            ("inner_having", DAILY, DAILY.replace("GROUP BY day", "GROUP BY day HAVING total > 1"), False),
            ("parametric_aggregate", DAILY, DAILY.replace("count()", "quantile(0.5)(toHour(timestamp))"), False),
            ("random_filter", DAILY, DAILY.replace(" GROUP BY", " AND rand() % 2 = 0 GROUP BY"), False),
            ("array_join", DAILY, DAILY.replace("count()", "sum(arrayJoin([1, 2]))"), False),
            ("outer_where", DAILY, DAILY + " WHERE day >= '2026-01-02'", False),
            (
                "outer_null_check_on_a_never_null_column",
                BY_BROWSER,
                BY_BROWSER.replace("count()", "uniq(distinct_id)"),
                True,
            ),
            ("outer_null_check_on_a_nullable_column", BY_RAW_BROWSER, BY_RAW_BROWSER, False),
            ("null_check_through_many_wrappers", WRAPPED, WRAPPED, False),
            ("window_over_the_groups", DAILY, DAILY.replace("count()", "min(count()) OVER ()"), False),
            ("nested_aggregate", DAILY, DAILY.replace("count()", "sum(count())"), False),
            ("set_filter", DAILY.replace(" GROUP BY", IN_SUBQUERY), DAILY.replace(" GROUP BY", NOT_IN_SUBQUERY), True),
            ("scalar_subquery_filter", DAILY, DAILY.replace(" GROUP BY", SCALAR_SUBQUERY), False),
            ("outer_subquery", DAILY, DAILY.replace("groupArray(total)", "(SELECT count() FROM events)"), False),
        ]
    )
    def test_only_queries_over_the_same_rows_and_grouping_share(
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

        plan = MultiQueryPlanner([BaseScanFusionRule()]).plan(queries)

        self.assertEqual(
            [group.query_ids for group in plan.groups], [("first", "second")] if shares else [("first",), ("second",)]
        )

    def test_aggregate_filter_runs_separately(self) -> None:
        query = parse_select(DAILY)
        assert isinstance(query, ast.SelectQuery)
        assert query.select_from is not None
        base = query.select_from.table
        assert isinstance(base, ast.SelectQuery)
        assert isinstance(base.select[0], ast.Alias)
        aggregate = base.select[0].expr
        assert isinstance(aggregate, ast.Call)
        aggregate.filter_expr = ast.Constant(value=True)
        queries = [
            SharingQuery(
                query_id=str(i),
                query=query,
                context_key="request",
                output_columns=("days", "totals"),
                sharing_enabled=True,
            )
            for i in range(2)
        ]
        plan = MultiQueryPlanner([BaseScanFusionRule()]).plan(queries)
        self.assertEqual([group.query_ids for group in plan.groups], [("0",), ("1",)])

    def test_router_unpacks_each_query_rows_with_their_types(self) -> None:
        router = FusedScanRouter(query_ids=("first", "second"), columns=(("day", "tags"), ("kind",)))

        split = router.split(
            BatchQueryResult(
                columns=("__sharing_rows_0", "__sharing_rows_1"),
                types=(
                    "Array(Tuple(DateTime64(6, 'UTC'), Array(Tuple(String, UInt8))))",
                    "Array(Tuple(Enum8('a, b' = 1)))",
                ),
                rows=(([("2026-01-01", [("x", 1)]), ("2026-01-02", [])], []),),
            )
        )

        self.assertEqual(
            split,
            {
                "first": BatchQueryResult(
                    columns=("day", "tags"),
                    types=("DateTime64(6, 'UTC')", "Array(Tuple(String, UInt8))"),
                    rows=(("2026-01-01", [("x", 1)]), ("2026-01-02", [])),
                ),
                "second": BatchQueryResult(columns=("kind",), types=("Enum8('a, b' = 1)",), rows=()),
            },
        )

    @parameterized.expand(
        [
            ("no_rows", ("Array(Tuple(UInt64))", "Array(Tuple(UInt64))"), ()),
            ("two_rows", ("Array(Tuple(UInt64))", "Array(Tuple(UInt64))"), (([(1,)], [(2,)]), ([(1,)], [(2,)]))),
            ("missing_query", ("Array(Tuple(UInt64))",), (([(1,)],),)),
            ("unpacked_type", ("UInt64", "Array(Tuple(UInt64))"), ((1, [(2,)]),)),
            ("wrong_tuple_width", ("Array(Tuple(UInt64, String))", "Array(Tuple(UInt64))"), (([(1, "a")], [(2,)]),)),
        ]
    )
    def test_router_refuses_an_unexpected_result(
        self, _name: str, types: tuple[str, ...], rows: tuple[tuple[object, ...], ...]
    ) -> None:
        router = FusedScanRouter(query_ids=("first", "second"), columns=(("a",), ("c",)))

        with self.assertRaises(ValueError):
            router.split(BatchQueryResult(columns=tuple("x" * len(types)), types=types, rows=rows))
