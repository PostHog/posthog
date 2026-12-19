from datetime import UTC, datetime
from typing import Optional

import time_machine

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import (
    BaseMathType,
    ChartDisplayType,
    DateRange,
    EventsNode,
    GroupMathType,
    HogQLQueryModifiers,
    MathGroupTypeIndex,
    TrendsFilter,
    TrendsQuery,
)

from posthog.hogql import ast
from posthog.hogql.errors import QueryError
from posthog.hogql.timings import HogQLTimings

from posthog.constants import UNIQUE_GROUPS
from posthog.models.team import Team

from products.product_analytics.backend.hogql_queries.trends.trends_actors_query_builder import TrendsActorsQueryBuilder

default_query = TrendsQuery(series=[EventsNode(event="$pageview")], dateRange=DateRange(date_from="-7d"))


class TestTrendsActorsQueryBuilderUnit(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.team = Team(id=1, timezone="UTC", test_account_filters=[])

    def _get_builder(
        self,
        time_frame: Optional[str] = None,
        trends_query: TrendsQuery = default_query,
    ) -> TrendsActorsQueryBuilder:
        return TrendsActorsQueryBuilder(
            trends_query=trends_query,
            team=self.team,
            timings=HogQLTimings(),
            modifiers=HogQLQueryModifiers(),
            series_index=0,
            time_frame=time_frame,
        )

    def _get_utc_string(self, dt: datetime | None) -> str | None:
        if dt is None:
            return None
        return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")

    def test_time_frame(self) -> None:
        self.team.timezone = "Europe/Berlin"

        builder = self._get_builder(time_frame="2023-05-08")
        self.assertEqual(self._get_utc_string(builder.time_frame), "2023-05-07 22:00:00Z")

        builder = self._get_builder(time_frame="2023-05-08 15:00:00")
        self.assertEqual(self._get_utc_string(builder.time_frame), "2023-05-08 13:00:00Z")

        builder = self._get_builder(time_frame="2023-05-08T15:00:00Z")
        self.assertEqual(self._get_utc_string(builder.time_frame), "2023-05-08 15:00:00Z")

        builder = self._get_builder(time_frame="2023-05-08T15:00:00-07:00")
        self.assertEqual(self._get_utc_string(builder.time_frame), "2023-05-08 22:00:00Z")

    @parameterized.expand(
        [
            ("time_series_without_day", None, None, "A `day` is required"),
            ("total_value_with_day", ChartDisplayType.BOLD_NUMBER, "2023-05-08", "A `day` is forbidden"),
        ]
    )
    def test_invalid_time_frame_raises_query_error(
        self,
        _name: str,
        display: ChartDisplayType | None,
        time_frame: str | None,
        expected_error: str,
    ) -> None:
        trends_query = default_query.model_copy(
            update={"trendsFilter": TrendsFilter(display=display)} if display else {},
            deep=True,
        )

        with self.assertRaisesRegex(QueryError, expected_error):
            self._get_builder(trends_query=trends_query, time_frame=time_frame)._date_where_expr()

    @parameterized.expand(
        [
            (
                "weekly_active_across_dst_change",
                {"series": [EventsNode(event="$pageview", math=BaseMathType.WEEKLY_ACTIVE)]},
                "2024-03-31",
                "2024-04-02T12:00:00Z",
                ("2024-03-24 23:00:00Z", "2024-03-31 22:00:00Z", ast.CompareOperationOp.Lt),
            ),
            (
                "weekly_active_total_value",
                {
                    "series": [EventsNode(event="$pageview", math=BaseMathType.WEEKLY_ACTIVE)],
                    "trendsFilter": TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
                },
                None,
                "2024-05-30T12:00:00Z",
                ("2024-05-24 21:59:59Z", "2024-05-30 21:59:59Z", ast.CompareOperationOp.LtEq),
            ),
            (
                "explicit_monthly_active",
                {
                    "series": [EventsNode(event="$pageview", math=BaseMathType.MONTHLY_ACTIVE)],
                    "dateRange": DateRange(
                        date_from="2024-05-08T14:29:13.634000Z",
                        date_to="2024-05-08T14:32:57.692000Z",
                        explicitDate=True,
                    ),
                },
                "2024-05-08",
                "2024-05-08T15:32:00Z",
                ("2024-05-08 14:29:13Z", "2024-05-08 14:32:57Z", ast.CompareOperationOp.Lt),
            ),
        ]
    )
    def test_actors_date_window_widens_for_active_users_math(
        self,
        _name: str,
        query_update: dict[str, object],
        time_frame: Optional[str],
        now: str,
        expected: tuple[str, str, ast.CompareOperationOp],
    ) -> None:
        self.team.timezone = "Europe/Berlin"
        trends_query = default_query.model_copy(update=query_update, deep=True)

        with time_machine.travel(now, tick=False):
            window = self._get_builder(trends_query=trends_query, time_frame=time_frame).actors_date_window()

        self.assertEqual(
            (self._get_utc_string(window.from_datetime), self._get_utc_string(window.to_datetime), window.to_op),
            expected,
        )

    def test_actor_id_expr_for_groups_math(self) -> None:
        maths = [
            BaseMathType.DAU,
            UNIQUE_GROUPS,
            BaseMathType.WEEKLY_ACTIVE,
            BaseMathType.MONTHLY_ACTIVE,
            GroupMathType.FIRST_TIME_FOR_GROUP,
            GroupMathType.FIRST_MATCHING_EVENT_FOR_GROUP,
        ]
        for math in maths:
            with self.subTest(math=math):
                trends_query = default_query.model_copy(
                    update={
                        "series": [
                            EventsNode(event="$pageview", math=math, math_group_type_index=MathGroupTypeIndex.NUMBER_0)
                        ]
                    }
                )

                builder = self._get_builder(trends_query=trends_query)

                self.assertEqual(builder._actor_id_expr(), ast.Field(chain=["e", "$group_0"]))
                self.assertIsNone(builder._actor_distinct_id_expr())
                self.assertEqual(
                    builder._filter_empty_actors_expr(),
                    [
                        ast.CompareOperation(
                            op=ast.CompareOperationOp.NotEq,
                            left=ast.Field(chain=["e", "$group_0"]),
                            right=ast.Constant(value=""),
                        )
                    ],
                )
