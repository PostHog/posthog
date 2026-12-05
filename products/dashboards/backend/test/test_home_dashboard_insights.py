from typing import Any

from posthog.test.base import APIBaseTest

from django.db import connection
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.models.user_home_settings import UserHomeSettings

from products.dashboards.backend.facade.api import home_dashboard_insights
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.product_analytics.backend.facade.models import Insight

FILTERS = {"properties": [{"key": "plan"}]}
VARIABLES = {"v1": {"value": "pro"}}
OVERRIDE = {"date_from": "-7d"}


class TestHomeDashboardInsights(APIBaseTest):
    def _dashboard(self, name: str, short_ids: list[str]) -> Dashboard:
        dashboard = Dashboard.objects.create(team=self.team, name=name, filters=FILTERS, variables=VARIABLES)
        for row, short_id in reversed(list(enumerate(short_ids))):
            insight = Insight.objects.create(team=self.team, short_id=short_id, deleted=short_id.startswith("gone"))
            DashboardTile.objects.create(
                dashboard=dashboard,
                insight=insight,
                layouts={"sm": {"x": 0, "y": row * 5, "w": 6, "h": 5}},
                filters_overrides=OVERRIDE if short_id.endswith("2") else None,
            )
        return dashboard

    @parameterized.expand(
        [
            ("the homepage dashboard", True, None, True, [("h1", None), ("h2", OVERRIDE)]),
            ("the project dashboard without a homepage", False, None, True, [("p1", None), ("p2", OVERRIDE)]),
            ("the user's own dashboard over the project's", False, "live", True, [("m1", None), ("m2", OVERRIDE)]),
            (
                "the project dashboard once the user's own is deleted",
                False,
                "deleted",
                True,
                [("p1", None), ("p2", OVERRIDE)],
            ),
            ("nothing without either", False, None, False, None),
        ]
    )
    def test_the_home_dashboard_lists_its_live_insights_in_layout_order(
        self,
        _name: str,
        homepage: bool,
        personal: str | None,
        primary: bool,
        expected: list[tuple[str, dict[str, Any] | None]] | None,
    ) -> None:
        home = self._dashboard("Home", ["h1", "gone-h", "h2", "h3"])
        main = self._dashboard("Main", ["p1", "p2"])
        mine = self._dashboard("Mine", ["m1", "m2"])
        if personal == "deleted":
            mine.deleted = True
            mine.save()
        UserHomeSettings.objects.create(
            team=self.team,
            user=self.user,
            homepage={"pathname": f"/project/{self.team.id}/dashboard/{home.id}"} if homepage else {},
            primary_dashboard=mine if personal else None,
            primary_dashboard_is_personal=personal is not None,
        )
        self.team.primary_dashboard = main if primary else None
        self.team.save()

        found = home_dashboard_insights(team=self.team, user=self.user, limit=2)

        self.assertEqual(
            ([(t.insight_short_id, t.filters_overrides) for t in found.tiles], found.filters, found.variables)
            if found
            else None,
            (expected, FILTERS, VARIABLES) if expected else None,
        )

    def test_reading_the_home_dashboard_costs_the_same_queries_for_any_number_of_tiles(self) -> None:
        def queries_for(short_ids: list[str]) -> int:
            self.team.primary_dashboard = self._dashboard(f"Main {len(short_ids)}", short_ids)
            self.team.save()
            with CaptureQueriesContext(connection) as captured:
                home_dashboard_insights(team=self.team, user=self.user, limit=len(short_ids))
            return len(captured.captured_queries)

        assert queries_for(["s1", "s2"]) == queries_for([f"m{index}" for index in range(8)])
