from datetime import date, timedelta
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized
from pydantic import TypeAdapter

from posthog.constants import AvailableFeature
from posthog.models import Team, User

from products.access_control.backend.facade.testing import create_access_control
from products.customer_analytics.backend.facade.contracts import KeyMetric
from products.dashboards.backend.facade.api import DashboardInsights, DashboardInsightTile
from products.highlights.backend.facade import contracts as highlight_contracts
from products.highlights.backend.facade.contracts import HighlightFindings, HighlightSource
from products.product_analytics.backend.facade.contracts import InsightSeries, SavedInsightDefinition
from products.today.backend.facade.contracts import PulsePin
from products.today.backend.logic import pinned, pulse_pins
from products.today.backend.logic.today_highlights import routine
from products.today.backend.temporal.inputs import PinnedNumber, ResolvePinsInputs

TODAY = date(2026, 10, 13)
METRICS = TypeAdapter(list[highlight_contracts.HighlightMetric])
POINTS = [(TODAY - timedelta(days=d), 2.0 if d <= 7 else 1.0) for d in range(14, 0, -1)]


def key_metric(key: str, this_week: float, last_week: float) -> KeyMetric:
    return KeyMetric(
        key=key,
        name=key,
        people=False,
        daily=[(day, 0.0) for day, _ in POINTS],
        this_week=this_week,
        last_week=last_week,
        node={"kind": "EventsNode", "event": key},
    )


def failing_names(_team: Team, _user: User, _keys: list[str]) -> dict[str, str]:
    raise TimeoutError("slow")


class TestPinnedNumbers(BaseTest):
    def test_saving_pins_twice_in_a_child_environment_updates_the_one_row(self) -> None:
        child = Team.objects.create(
            organization=self.organization, project=self.team.project, parent_team=self.team, name="Child"
        )

        for key in ("insight:first", "insight:second"):
            pulse_pins.set_pins(team=child, user_id=self.user.id, pins=[PulsePin(key=key, name=key)])

        self.assertEqual(
            [pin.key for pin in pulse_pins.get_choices(team=child, user_id=self.user.id, scopes=None).pins],
            ["insight:second"],
        )

    @parameterized.expand(
        [
            ("a session", None, ["insight:a", "insight:b", "revenue"]),
            ("a key with only today", ["today:read"], []),
            ("a key with insights", ["today:read", "insight:read"], ["insight:a"]),
            (
                "a key with insights and dashboards",
                ["today:read", "insight:read", "dashboard:read"],
                ["insight:a", "insight:b"],
            ),
            ("a key with key metrics", ["today:read", "customer_analytics:read"], ["revenue"]),
        ]
    )
    def test_reading_pins_and_hidden_numbers_returns_only_the_ones_the_scopes_cover(
        self, _name: str, scopes: list[str] | None, expected: list[str]
    ) -> None:
        pulse_pins.set_pins(
            team=self.team,
            user_id=self.user.id,
            pins=[
                PulsePin("insight:a", "A"),
                PulsePin("insight:b", "B", dashboard_id=7),
                PulsePin("revenue", "Revenue"),
            ],
        )

        pulse_pins.set_hidden(team=self.team, user_id=self.user.id, keys=["insight:a", "revenue"])
        granted = None if scopes is None else frozenset(scopes)

        choices = pulse_pins.get_choices(team=self.team, user_id=self.user.id, scopes=granted)
        with (
            patch.object(
                pulse_pins,
                "viewable_insight_definitions",
                return_value={"a": SavedInsightDefinition(id=1, short_id="a", name="A", query={})},
            ),
            patch.object(pulse_pins, "get_key_metric_names", return_value={"revenue": "Revenue"}),
        ):
            hidden = pulse_pins.named_hidden(
                team=self.team,
                user=self.user,
                keys=choices.hidden,
                scopes=granted,
            )

        self.assertEqual(
            ([pin.key for pin in choices.pins], [number.key for number in hidden]),
            (expected, [key for key in expected if key != "insight:b"]),
        )

    @parameterized.expand(
        [
            ("a key metric", "customer_analytics", None, ["signup_event", "experiment:7"]),
            ("a key metric without access", "customer_analytics", "none", ["experiment:7"]),
            ("a product number without access", "experiment", "none", ["signup_event"]),
        ]
    )
    def test_a_hidden_number_is_named_only_for_a_person_who_can_view_its_resource(
        self, _name: str, resource: str, access_level: str | None, expected: list[str]
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        if access_level:
            create_access_control(team_id=self.team.id, resource=resource, access_level=access_level)
        names = {"experiment:7": "Checkout redesign", "insight:other": "Not this source's"}
        sources = (
            HighlightSource(
                name="experiments",
                find=lambda _c: HighlightFindings(),
                scopes=("experiment:read",),
                number_names=lambda _team, _user, keys: names,
            ),
            HighlightSource(
                name="broken",
                find=lambda _c: HighlightFindings(),
                number_names=failing_names,
            ),
        )

        with (
            patch.object(pulse_pins, "get_key_metric_names", return_value={"signup_event": "Signups"}),
            patch.object(pulse_pins, "load_sources", return_value=sources),
        ):
            hidden = pulse_pins.named_hidden(
                team=self.team,
                user=self._create_user("reader@example.com"),
                keys=["signup_event", "experiment:7"],
                scopes=None,
            )

        self.assertEqual([number.key for number in hidden], expected)

    @parameterized.expand(
        [
            ("a cached insight", [PinnedNumber("insight:ready")], None, [], [("insight:ready", None)], False),
            (
                "an insight with no cached result",
                [PinnedNumber("insight:cold")],
                None,
                [],
                [("insight:cold", None)],
                False,
            ),
            ("an insight whose query fails", [PinnedNumber("insight:broken")], None, [], [], True),
            (
                "a tile pinned from a dashboard",
                [PinnedNumber("insight:ready", dashboard_id=7)],
                None,
                [],
                [("insight:ready", "/dashboard/7")],
                False,
            ),
            ("a tile removed from its dashboard", [PinnedNumber("insight:ready", dashboard_id=8)], None, [], [], False),
            (
                "a key metric with no events in either week",
                [PinnedNumber("quiet")],
                None,
                [key_metric("quiet", 0, 0)],
                [("quiet", None)],
                False,
            ),
            ("key metrics still being calculated", [PinnedNumber("quiet")], None, None, [], True),
            ("key metrics that fail to load", [PinnedNumber("quiet")], None, ValueError("down"), [], True),
            (
                "a key without insight access",
                [PinnedNumber("insight:ready")],
                ["customer_analytics:read"],
                [],
                [],
                False,
            ),
            (
                "a dashboard tile without dashboard access",
                [PinnedNumber("insight:ready", dashboard_id=7)],
                ["insight:read"],
                [],
                [],
                False,
            ),
        ]
    )
    def test_each_pin_is_resolved_on_its_own(
        self,
        _name: str,
        pins: list[PinnedNumber],
        scopes: list[str] | None,
        key_metrics: list[KeyMetric] | Exception | None,
        resolved: list[tuple[str, str | None]],
        failed: bool,
    ) -> None:
        def series(**kwargs: Any) -> InsightSeries | None:
            if kwargs["short_id"] == "cold" and not kwargs.get("blocking"):
                return None
            if kwargs["short_id"] == "broken":
                raise ValueError("query failed")
            return InsightSeries(
                short_id=kwargs["short_id"],
                name=kwargs["short_id"],
                series={"opened": POINTS},
                period="day",
                averaged_series=[],
                event_name="",
            )

        growth = DashboardInsights(
            dashboard_id=7,
            name="Growth",
            filters={},
            variables=None,
            tiles=(DashboardInsightTile(insight_short_id="ready", filters_overrides=None),),
        )

        def tile(**kwargs: Any) -> DashboardInsights | None:
            return growth if kwargs["dashboard_id"] == 7 else None

        with (
            patch.object(routine, "get_insight_series", side_effect=series),
            patch.object(routine, "dashboard_insight_tile", side_effect=tile),
            patch.object(
                pinned,
                "get_key_metrics",
                side_effect=key_metrics if isinstance(key_metrics, Exception) else None,
                return_value=None if isinstance(key_metrics, Exception) else key_metrics,
            ),
        ):
            result = pinned.resolve_pins(
                ResolvePinsInputs(
                    team_id=self.team.id,
                    user_id=self.user.id,
                    local_day=TODAY.isoformat(),
                    scopes=scopes,
                    pins=pins,
                )
            )

        self.assertEqual(
            (
                [
                    (metric.key, metric.url if metric.dashboard_id else None)
                    for metric in METRICS.validate_json(result.found)
                ],
                result.failed,
            ),
            (resolved, failed),
        )

    def test_a_pin_after_the_deadline_is_skipped_and_marks_the_result_failed(self) -> None:
        with (
            patch.object(pinned, "PIN_SECONDS", 0),
            patch.object(routine, "get_insight_series") as series,
        ):
            result = pinned.resolve_pins(
                ResolvePinsInputs(
                    team_id=self.team.id,
                    user_id=self.user.id,
                    local_day=TODAY.isoformat(),
                    scopes=None,
                    pins=[PinnedNumber("insight:ready")],
                )
            )

        self.assertEqual((METRICS.validate_json(result.found), result.failed, series.called), ([], True, False))
