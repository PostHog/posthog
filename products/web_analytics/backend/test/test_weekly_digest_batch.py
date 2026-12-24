import os
from collections.abc import Callable

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    create_person_id_override_by_distinct_id,
    flush_persons_and_events,
    materialized,
)
from unittest.mock import MagicMock, patch

from django.test import override_settings

from clickhouse_driver.errors import NetworkError
from parameterized import parameterized

from posthog.schema import PersonsOnEventsMode

from posthog.clickhouse.client.execute import KillSwitchLevel
from posthog.errors import ClickHouseAtCapacity, ClickHouseQueryMemoryLimitExceeded
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models import Team
from posthog.models.utils import uuid7

from products.web_analytics.backend.hogql_queries.web_dimensional_precompute import SELECTED_TEAM_IDS_ENV_VAR
from products.web_analytics.backend.weekly_digest import CapacityRetryBudget, build_team_digest
from products.web_analytics.backend.weekly_digest_batch import (
    Ineligibility,
    batch_eligibility,
    build_team_digests_batched,
)

NOW = "2025-01-29T10:00:00Z"
_BATCH = "products.web_analytics.backend.weekly_digest_batch"


def _pageview(
    team: Team,
    distinct_id: str,
    timestamp: str,
    *,
    path: str | None = "/",
    session_id: str | None = None,
    referring_domain: str | None = None,
    event: str = "$pageview",
) -> None:
    properties: dict = {} if path is None else {"$pathname": path}
    if session_id != "":
        properties["$session_id"] = session_id or str(uuid7(timestamp))
    if referring_domain is not None:
        properties["$referring_domain"] = referring_domain
    _create_event(team=team, event=event, distinct_id=distinct_id, timestamp=timestamp, properties=properties)


class TestWeeklyDigestBatchParity(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.other_team = Team.objects.create(organization=self.organization, name="Second project")
        self.enterContext(patch(f"{_BATCH}.is_team_above_volume_floor", return_value=False))

    def _people(self, team: Team, *distinct_ids: str) -> None:
        for distinct_id in distinct_ids:
            _create_person(team_id=team.pk, distinct_ids=[distinct_id])

    def _plain_traffic(self) -> list[Team]:
        for team in (self.team, self.other_team):
            self._people(team, *[f"user-{i}" for i in range(8)])
            for i in range(8):
                day = 23 + i % 6
                session = f"2025-01-{day}T1{i}:00:00Z"
                for path in [f"/page-{i % 7}", "/", f"/docs/{i % 3}"]:
                    _pageview(team, f"user-{i}", session, path=path, referring_domain=f"site-{i % 6}.example.com")
                _pageview(team, f"user-{i}", f"2025-01-{16 + i % 5}T09:00:00Z", path=f"/page-{i % 4}")
        return [self.team, self.other_team]

    def _ties_broken_by_views(self) -> list[Team]:
        self._people(self.team, "a", "b")
        _pageview(self.team, "a", "2025-01-24T10:00:00Z", path="/a")
        session = str(uuid7("2025-01-24T11:00:00Z"))
        for minute in range(3):
            _pageview(self.team, "b", f"2025-01-24T11:0{minute}:00Z", path="/b", session_id=session)
        return [self.team]

    def _bounce_rules(self) -> list[Team]:
        self._people(self.team, "bouncer", "reader")
        _pageview(self.team, "bouncer", "2025-01-24T10:00:00Z", path="/landing")
        session = str(uuid7("2025-01-24T11:00:00Z"))
        _pageview(self.team, "reader", "2025-01-24T11:00:00Z", path="/landing", session_id=session)
        _pageview(self.team, "reader", "2025-01-24T11:00:20Z", session_id=session, event="signed_in")
        return [self.team]

    def _sessionless_and_non_v7(self) -> list[Team]:
        self._people(self.team, "a", "b")
        _pageview(self.team, "a", "2025-01-24T10:00:00Z", path="/no-session", session_id="")
        _pageview(self.team, "b", "2025-01-24T11:00:00Z", path="/custom-session", session_id="custom-session-1")
        _pageview(self.team, "b", "2025-01-24T12:00:00Z", path="/")
        _pageview(self.team, "b", "2025-01-24T12:05:00Z", path=None, event="$screen")
        return [self.team]

    def _session_crossing_the_boundary(self) -> list[Team]:
        self._people(self.team, "a")
        session = str(uuid7("2025-01-21T23:50:00Z"))
        _pageview(
            self.team,
            "a",
            "2025-01-21T23:50:00Z",
            path="/start",
            session_id=session,
            referring_domain="early.example.com",
        )
        _pageview(self.team, "a", "2025-01-22T00:20:00Z", path="/after-midnight", session_id=session)
        return [self.team]

    def _session_started_before_the_buffer(self) -> list[Team]:
        self._people(self.team, "a")
        session = str(uuid7("2025-01-12T23:00:00Z"))
        _pageview(
            self.team, "a", "2025-01-12T23:00:00Z", path="/old", session_id=session, referring_domain="old.example.com"
        )
        _pageview(self.team, "a", "2025-01-15T08:00:00Z", path="/old-session-page", session_id=session)
        _pageview(self.team, "a", "2025-01-23T08:00:00Z", path="/fresh")
        return [self.team]

    def _last_second_of_the_window(self) -> list[Team]:
        self._people(self.team, "a")
        _pageview(self.team, "a", "2025-01-28T23:59:59.500000Z", path="/edge")
        _pageview(self.team, "a", "2025-01-28T23:59:58Z", path="/inside")
        return [self.team]

    def _person_overrides(self) -> list[Team]:
        self._people(self.team, "anon", "known")
        for distinct_id in ("anon", "known"):
            _pageview(self.team, distinct_id, "2025-01-24T10:00:00Z", path="/merged")
        flush_persons_and_events()
        create_person_id_override_by_distinct_id("anon", "known", self.team.pk)
        return [self.team]

    def _shared_distinct_id(self) -> list[Team]:
        for team in (self.team, self.other_team):
            self._people(team, "shared", "shared-2", "anchor")
            for distinct_id in ("shared", "shared-2", "anchor"):
                _pageview(team, distinct_id, "2025-01-24T10:00:00Z", path="/shared")
        flush_persons_and_events()
        for distinct_id in ("shared", "shared-2"):
            create_person_id_override_by_distinct_id(distinct_id, "anchor", self.team.pk)
        return [self.team, self.other_team]

    def _empty_referrer_in_the_top_five(self) -> list[Team]:
        self._people(self.team, *[f"u{i}" for i in range(6)])
        for i, domain in enumerate(["", "", "", "a.example.com", "b.example.com", "c.example.com"]):
            _pageview(self.team, f"u{i}", f"2025-01-2{3 + i % 5}T10:00:00Z", referring_domain=domain)
        return [self.team]

    def _mixed_timezones(self) -> list[Team]:
        self.other_team.timezone = "Asia/Kolkata"
        self.other_team.save()
        for team in (self.team, self.other_team):
            self._people(team, "a", "b")
            _pageview(team, "a", "2025-01-21T20:00:00Z", path="/late-utc-early-india")
            _pageview(team, "b", "2025-01-28T20:00:00Z", path="/next-day-in-india")
            _pageview(team, "b", "2025-01-25T10:00:00Z", path="/mid-week")
        return [self.team, self.other_team]

    def _quiet_projects(self) -> list[Team]:
        self._people(self.other_team, "a")
        _pageview(self.other_team, "a", "2025-01-24T10:00:00Z", event="signed_in")
        return [self.team, self.other_team]

    def _persons_joined_mode(self) -> list[Team]:
        self.team.modifiers = {"personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED}
        self.team.save()
        return self._person_overrides()

    def _assert_parity(self, seed: Callable[[], list[Team]]) -> None:
        with time_machine.travel(NOW, tick=False):
            teams = seed()
            flush_persons_and_events()
            assert all(batch_eligibility(team) is None for team in teams)
            batch = build_team_digests_batched(teams)
            expected = {
                team.pk: build_team_digest(
                    team,
                    execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
                    bypass_warehouse_access_control=True,
                    probe_sessions=False,
                )
                for team in teams
            }
        assert batch.fallback_teams == []
        assert batch.failed_teams == []
        assert batch.digests == expected

    @parameterized.expand(
        [
            "plain_traffic",
            "sessionless_and_non_v7",
            "session_crossing_the_boundary",
            "session_started_before_the_buffer",
            "last_second_of_the_window",
            "ties_broken_by_views",
            "bounce_rules",
            "person_overrides",
            "shared_distinct_id",
            "empty_referrer_in_the_top_five",
            "mixed_timezones",
            "quiet_projects",
            "persons_joined_mode",
        ]
    )
    @override_settings(WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=100)
    def test_batched_digest_matches_the_runners(self, seed: str) -> None:
        self._assert_parity(getattr(self, f"_{seed}"))

    @parameterized.expand(
        [
            (f"{column}_{seed}", nullable, seed)
            for column, nullable in (("non_nullable", False), ("nullable", True))
            for seed in ("plain_traffic", "sessionless_and_non_v7")
        ]
    )
    @override_settings(WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=100)
    def test_batched_digest_matches_the_runners_with_a_materialized_pathname(
        self, _name: str, nullable: bool, seed: str
    ):
        with materialized("events", "$pathname", is_nullable=nullable):
            self._assert_parity(getattr(self, f"_{seed}"))


class TestBatchEligibility(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.above_floor = self.enterContext(patch(f"{_BATCH}.is_team_above_volume_floor", return_value=False))

    @override_settings(WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=100)
    def test_a_default_small_project_is_eligible(self):
        assert batch_eligibility(self.team) is None

    @parameterized.expand([(reason.value, reason) for reason in Ineligibility])
    @override_settings(WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=100)
    def test_each_ineligibility_reason(self, _name: str, reason: Ineligibility):
        if reason == Ineligibility.ABOVE_VOLUME_FLOOR:
            self.above_floor.return_value = True
        elif reason == Ineligibility.DIMENSIONAL_READS:
            self.enterContext(patch.dict(os.environ, {SELECTED_TEAM_IDS_ENV_VAR: str(self.team.pk)}))
        elif reason == Ineligibility.TEST_ACCOUNT_FILTERS:
            self.team.test_account_filters = [
                {"key": "email", "value": "@posthog.com", "operator": "not_icontains", "type": "person"}
            ]
            self.team.test_account_filters_default_checked = True
            self.team.save()
        elif reason == Ineligibility.HOGQL_MODIFIERS:
            self.team.modifiers = {"bounceRatePageViewMode": "uniq_page_screen_autocaptures"}
            self.team.save()
        elif reason == Ineligibility.NO_JOIN_ROLLOUT_OFF:
            self.enterContext(
                override_settings(WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=0, WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[])
            )
        elif reason == Ineligibility.FIRST_PAGEVIEW_ATTRIBUTION:
            self.enterContext(
                patch(
                    "products.web_analytics.backend.hogql_queries.first_pageview_flag.posthoganalytics.feature_enabled",
                    return_value=True,
                )
            )
        elif reason == Ineligibility.PROPERTY_ACCESS_RULES:
            self.enterContext(patch(f"{_BATCH}.team_has_property_access_rules", return_value=True))
        elif reason == Ineligibility.TEAM_KILL_SWITCH:
            self.enterContext(patch(f"{_BATCH}.get_team_kill_switch_level", return_value=KillSwitchLevel.FULL))

        assert batch_eligibility(self.team) == reason

    @parameterized.expand(
        [
            ("cloud_defaults_with_a_materialized_pathname", {}, True, None),
            ("cloud_property_groups_without_a_materialized_pathname", {}, False, Ineligibility.HOGQL_MODIFIERS),
            (
                "stored_override_the_batch_does_not_model",
                {"optimizeJoinedFilters": True},
                True,
                Ineligibility.HOGQL_MODIFIERS,
            ),
            ("stored_override_without_effect", {"customChannelTypeRules": []}, True, None),
        ]
    )
    @override_settings(WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=100)
    def test_modifier_rules(
        self,
        _name: str,
        stored: dict,
        pathname_materialized: bool,
        expected: Ineligibility | None,
    ):
        self.team.modifiers = stored
        self.team.save()
        self.enterContext(patch("posthog.hogql.modifiers.is_cloud", return_value=True))
        self.enterContext(
            patch(
                f"{_BATCH}.get_materialized_column_for_property",
                return_value=MagicMock() if pathname_materialized else None,
            )
        )

        assert batch_eligibility(self.team) == expected

    @override_settings(WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=100)
    def test_a_project_on_the_new_events_table_is_ineligible(self):
        with patch("posthog.hogql_queries.query_runner.use_new_events_schema", return_value=True):
            assert batch_eligibility(self.team) == Ineligibility.HOGQL_MODIFIERS


class TestBatchFailureHandling(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.teams = [self.team, *[Team.objects.create(organization=self.organization, name=f"P{i}") for i in range(3)]]
        self.enterContext(patch(f"{_BATCH}.time.sleep"))

    def _build(self, side_effect, retry_budget: CapacityRetryBudget | None = None) -> tuple:
        calls: list[list[int]] = []

        def execute(sql, params, **_kwargs):
            calls.append(list(params["team_ids"]))
            return side_effect(params["team_ids"], len(calls))

        with time_machine.travel(NOW, tick=False), patch(f"{_BATCH}.sync_execute", side_effect=execute):
            return build_team_digests_batched(self.teams, retry_budget=retry_budget), calls

    @parameterized.expand(
        [
            ("network_error_is_retried", lambda: NetworkError("connection reset"), 600, 5, 0, False),
            ("capacity_is_retried_from_the_budget", ClickHouseAtCapacity, 600, 5, 0, True),
            ("capacity_past_the_budget_falls_back", ClickHouseAtCapacity, 0, 1, 4, False),
        ]
    )
    def test_a_transient_error_on_the_first_query(
        self,
        _name: str,
        error: Callable[[], Exception],
        budget_seconds: int,
        expected_calls: int,
        expected_fallback: int,
        spends_budget: bool,
    ):
        def flaky(team_ids, call_number):
            if call_number == 1:
                raise error()
            return []

        budget = CapacityRetryBudget(seconds_left=budget_seconds)
        batch, calls = self._build(flaky, budget)

        assert (len(calls), len(batch.fallback_teams)) == (expected_calls, expected_fallback)
        assert (budget.seconds_left < budget_seconds) is spends_budget

    @parameterized.expand(["property_access_rules", "test_account_filters", "recheck_error"])
    def test_a_project_that_fails_the_protection_recheck_is_never_batched(self, protection: str):
        guarded = self.teams[1]
        if protection == "test_account_filters":
            guarded.test_account_filters = [
                {"key": "email", "value": "@posthog.com", "operator": "not_icontains", "type": "person"}
            ]
            guarded.test_account_filters_default_checked = True
            guarded.save()
        else:

            def has_rules(team_id: int) -> bool:
                if team_id == guarded.pk and protection == "recheck_error":
                    raise ValueError("rules unavailable")
                return team_id == guarded.pk

            self.enterContext(patch(f"{_BATCH}.team_has_property_access_rules", side_effect=has_rules))

        batch, calls = self._build(lambda _ids, _n: [])

        assert [team.pk for team in batch.fallback_teams] == [guarded.pk]
        assert all(guarded.pk not in ids for ids in calls)
        assert set(batch.digests) == {team.pk for team in self.teams if team.pk != guarded.pk}

    def test_a_memory_error_splits_the_chunk_and_isolates_the_failing_project(self):
        failing = self.teams[0].pk

        def memory_bound(team_ids, _call_number):
            if failing in team_ids:
                raise ClickHouseQueryMemoryLimitExceeded()
            return []

        batch, calls = self._build(memory_bound)

        assert [team.pk for team in batch.fallback_teams] == [failing]
        assert set(batch.digests) == {team.pk for team in self.teams[1:]}
        assert [len(ids) for ids in calls if failing in ids] == [4, 2, 1]

    @parameterized.expand(
        [
            ("query_count", 3, 0),
            ("query_time", 15, 400),
        ]
    )
    def test_a_persistent_memory_error_stops_at_the_query_budget(
        self, _name: str, max_queries: int, seconds_per_query: int
    ) -> None:
        clock = [0.0]

        def always_too_big(_team_ids, _call_number):
            clock[0] += seconds_per_query
            raise ClickHouseQueryMemoryLimitExceeded()

        with (
            patch(f"{_BATCH}.MAX_QUERIES_PER_CHUNK", max_queries),
            patch(f"{_BATCH}.MAX_QUERY_SECONDS_PER_BUILD", 1200),
            patch(f"{_BATCH}.time.monotonic", side_effect=lambda: clock[0]),
        ):
            batch, calls = self._build(always_too_big)

        assert [len(ids) for ids in calls] == [4, 2, 1]
        assert {team.pk for team in batch.fallback_teams} == {team.pk for team in self.teams}

    @parameterized.expand(
        [
            ("timeout_fails_the_section", TimeoutError, False),
            ("capacity_is_retried_from_the_budget", ClickHouseAtCapacity, True),
        ]
    )
    def test_a_goals_failure_on_one_section(self, _name: str, error: type[Exception], recovers: bool):
        attempts: list[int] = []

        def goals(team, **_kwargs):
            if team.pk == self.team.pk and not attempts:
                attempts.append(team.pk)
                raise error()
            return []

        with patch("products.web_analytics.backend.weekly_digest.get_goals_for_team", side_effect=goals):
            batch, _ = self._build(lambda _ids, _n: [], CapacityRetryBudget(seconds_left=600))

        assert [team.pk for team in batch.failed_teams] == ([] if recovers else [self.team.pk])
        assert (self.team.pk in batch.digests) is recovers
