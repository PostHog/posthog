from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from unittest.mock import patch

from posthog.models import Team

from products.today.backend.logic.wrapped import stats
from products.today.backend.logic.wrapped.products import WRAPPED_PRODUCTS
from products.today.backend.logic.wrapped.script import build_script

PERIOD = stats.WrappedPeriod.for_year(2026, datetime(2026, 3, 10, tzinfo=UTC))
TEAM = cast(Team, SimpleNamespace(id=1))
RESULTS: dict[str, list[Any]] = {
    stats._EVENTS_SQL: [(1, 40, 7, 2, 0), (3, 55, 3, 0, 9)],
    stats._PAGEVIEWS_WEEKLY_SQL: [(0, 100), (9, 300)],
    stats._VISITORS_SQL: [(80,)],
    stats._CHANNELS_SQL: [("Direct", 6), (None, 4)],
    stats._NEW_PEOPLE_SQL: [(2, 12)],
    stats._RECORDINGS_SQL: [(3, 5)],
}


def _collect(broken: str | None = None, products: tuple[str, ...] = WRAPPED_PRODUCTS) -> stats.WrappedStats:
    def execute(query: str, **kwargs: Any) -> SimpleNamespace:
        if query == broken:
            raise RuntimeError("The query timed out.")
        return SimpleNamespace(results=RESULTS[query])

    with patch.object(stats, "execute_hogql_query", side_effect=execute), patch.object(stats, "capture_exception"):
        return stats.collect_stats(TEAM, products, PERIOD)


def test_counts_fill_every_month_and_week_of_the_period() -> None:
    found = _collect()

    assert [(point.label, point.value) for point in found.active_people_monthly] == [
        ("Jan", 40),
        ("Feb", 0),
        ("Mar", 55),
    ]
    assert [point.value for point in found.ai_generations_monthly] == [0, 0, 9]
    assert (found.flag_evaluations, found.exceptions, found.visitors, found.last_month) == (10, 2, 80, 3)
    assert [(point.label, point.value) for point in found.pageviews_weekly][::9] == [("Jan 1", 100), ("Mar 5", 300)]
    assert [(channel.channel, channel.sessions) for channel in found.channels] == [("Direct", 6), ("", 4)]
    assert [point.value for point in found.new_people_monthly] == [0, 12, 0]
    assert [point.value for point in found.recordings_monthly] == [0, 0, 5]


@pytest.mark.parametrize(
    "broken,missing",
    [
        (stats._PAGEVIEWS_WEEKLY_SQL, "ridge"),
        (stats._CHANNELS_SQL, "dunes"),
        (stats._NEW_PEOPLE_SQL, "tide"),
        (stats._RECORDINGS_SQL, "fireflies"),
    ],
)
def test_a_failed_side_query_costs_only_its_scene(broken: str, missing: str) -> None:
    every = [scene["type"] for scene in build_script(_collect())["scenes"]]

    assert [scene["type"] for scene in build_script(_collect(broken))["scenes"]] == [s for s in every if s != missing]


def test_failed_event_counts_fail_the_run() -> None:
    with pytest.raises(RuntimeError):
        _collect(stats._EVENTS_SQL)


def test_a_project_without_event_products_runs_no_event_scan() -> None:
    with patch.object(stats, "execute_hogql_query") as execute:
        stats.collect_stats(TEAM, [], PERIOD)

    execute.assert_not_called()
