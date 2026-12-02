from typing import Any

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.models import Team, User

from products.product_analytics.backend.presentation.insight_write_validation import (
    InsightWriteRejection,
    find_insight_write_rejection,
)

PAGEVIEW_SERIES = [{"kind": "EventsNode", "event": "$pageview"}]


@override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=True, CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
class TestInsightWriteValidation(SimpleTestCase):
    def setUp(self) -> None:
        self.team = Team(id=1)
        self.user = User(id=1)

    def _find(self, *, query: dict[str, Any] | None = None) -> InsightWriteRejection | None:
        return find_insight_write_rejection(query=query, team=self.team, user=self.user)

    @parameterized.expand(
        [
            (
                "empty trends series",
                {"kind": "InsightVizNode", "source": {"kind": "TrendsQuery", "series": []}},
                "insight_requires_at_least_one_series",
            ),
            (
                "empty trends series, unwrapped",
                {"kind": "TrendsQuery", "series": []},
                "insight_requires_at_least_one_series",
            ),
            (
                "empty lifecycle series",
                {"kind": "InsightVizNode", "source": {"kind": "LifecycleQuery", "series": []}},
                "insight_requires_at_least_one_series",
            ),
            (
                "funnel with a single step",
                {"kind": "InsightVizNode", "source": {"kind": "FunnelsQuery", "series": PAGEVIEW_SERIES}},
                "funnels_require_at_least_two_steps",
            ),
        ]
    )
    def test_rejects_a_query_no_runner_can_execute(self, _name: str, query: dict, expected_code: str) -> None:
        rejection = self._find(query=query)

        assert rejection is not None
        assert rejection.rule_code == expected_code

    @parameterized.expand(
        [
            (
                "trends with a series",
                {"kind": "InsightVizNode", "source": {"kind": "TrendsQuery", "series": PAGEVIEW_SERIES}},
            ),
            ("hogql", {"kind": "DataVisualizationNode", "source": {"kind": "HogQLQuery", "query": "select 1"}}),
            ("a kind no runner owns", {"kind": "SomeQueryWeDoNotHave", "series": []}),
            ("a payload no runner can parse", {"kind": "TrendsQuery", "series": [{"nope": True}]}),
            ("nothing written", None),
        ]
    )
    def test_accepts_everything_the_rules_do_not_refuse(self, _name: str, query: dict | None) -> None:
        assert self._find(query=query) is None
