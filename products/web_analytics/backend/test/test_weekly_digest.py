from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, _create_person, flush_persons_and_events
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.schema import (
    CacheMissResponse,
    QueryStatus,
    QueryStatusResponse,
    WebGoalsQueryResponse,
    WebOverviewQueryResponse,
    WebStatsTableQueryResponse,
)

from posthog.hogql.errors import TableAccessDeniedError

from posthog.models import Organization, Team, User
from posthog.models.utils import uuid7
from posthog.test.warehouse_access import WAREHOUSE_ACCESS_CONTROL_FLAG, filter_through_warehouse_join

from products.actions.backend.facade.testing import create_action
from products.web_analytics.backend.hogql_queries.web_goals import NoActionsError
from products.web_analytics.backend.weekly_digest import (
    DIGEST_PROJECT_SETTING_KEY,
    _default_overview,
    _format_duration,
    build_team_digest,
    build_team_digests,
    build_zero_traffic_digest,
    choose_project_for_user,
    get_goals_for_team,
    get_overview_for_team,
    get_top_pages,
    get_top_sources,
    get_visitor_counts,
    ranking_visitor_counts,
    save_project_selection,
)

QUERY_TIMESTAMP = "2025-01-29"

DIGEST_QUERY_CASES = [
    (get_overview_for_team, "WebOverviewQueryRunner", WebOverviewQueryResponse, _default_overview()),
    (get_top_pages, "WebStatsTableQueryRunner", WebStatsTableQueryResponse, []),
    (get_top_sources, "WebStatsTableQueryRunner", WebStatsTableQueryResponse, []),
    (get_goals_for_team, "WebGoalsQueryRunner", WebGoalsQueryResponse, []),
]


class TestDigestQueryFailures(SimpleTestCase):
    @parameterized.expand(DIGEST_QUERY_CASES)
    def test_query_exceptions_are_not_zero_traffic(
        self, query: Callable[..., object], runner_name: str, *_: object
    ) -> None:
        with patch(f"products.web_analytics.backend.weekly_digest.{runner_name}") as runner:
            runner.return_value.run.side_effect = TimeoutError("Query timed out")
            with self.assertRaises(TimeoutError):
                query(Team(pk=1))

    @parameterized.expand(DIGEST_QUERY_CASES)
    def test_empty_results_are_distinct_from_failed_or_missing_results(
        self, query: Callable[..., object], runner_name: str, response_type: type, expected_empty: object
    ) -> None:
        with patch(f"products.web_analytics.backend.weekly_digest.{runner_name}") as runner:
            for response in [
                CacheMissResponse(),
                QueryStatusResponse(query_status=QueryStatus(id="pending-query", team_id=1, complete=False)),
                response_type(results=[], error="Query failed"),
            ]:
                with self.subTest(response=type(response).__name__):
                    runner.return_value.run.return_value = response
                    with self.assertRaises(ValueError):
                        query(Team(pk=1))

            runner.return_value.run.return_value = response_type(results=[])
            assert query(Team(pk=1)) == expected_empty

    def test_no_configured_actions_is_a_valid_empty_goals_section(self) -> None:
        with patch("products.web_analytics.backend.weekly_digest.WebGoalsQueryRunner") as runner:
            runner.return_value.run.side_effect = NoActionsError()
            assert get_goals_for_team(Team(pk=1)) == []

    def test_an_incomplete_section_stops_digest_construction(self) -> None:
        with (
            patch("products.web_analytics.backend.weekly_digest.get_overview_for_team", return_value={}),
            patch("products.web_analytics.backend.weekly_digest.get_top_pages", side_effect=TimeoutError),
        ):
            with self.assertRaises(TimeoutError):
                build_team_digest(Team(pk=1))

    def test_a_failed_session_check_keeps_the_digest(self) -> None:
        with (
            patch(
                "products.web_analytics.backend.weekly_digest.get_overview_for_team", return_value=_default_overview()
            ),
            patch("products.web_analytics.backend.weekly_digest.get_top_pages", return_value=[]),
            patch("products.web_analytics.backend.weekly_digest.get_top_sources", return_value=[]),
            patch("products.web_analytics.backend.weekly_digest.get_goals_for_team", return_value=[]),
            patch("products.web_analytics.backend.weekly_digest.execute_hogql_query", side_effect=TimeoutError),
            patch("products.web_analytics.backend.weekly_digest.capture_exception") as capture,
        ):
            digest = build_team_digest(Team(pk=1))

        assert digest["sessions"] == {"current": 0, "previous": None, "change": None}
        assert digest["metadata"]["data_status"] == "unknown"
        capture.assert_called_once()


def _create_pageview(
    team,
    distinct_id="user_1",
    session_id=None,
    url=None,
    referring_domain=None,
    timestamp=None,
):
    props: dict = {"$session_id": session_id or str(uuid7(timestamp or "2025-01-25"))}
    if url:
        props["$current_url"] = url
        props["$pathname"] = url.split("//")[-1].split("/", 1)[-1] if "//" in url else url
    if referring_domain:
        props["$referring_domain"] = referring_domain
    _create_event(
        team=team,
        event="$pageview",
        distinct_id=distinct_id,
        timestamp=timestamp or (timezone.now() - timedelta(days=1)).isoformat(),
        properties=props,
    )


class TestFormatDuration:
    @parameterized.expand(
        [
            (None, "0s"),
            (0, "0s"),
            (-5, "0s"),
            (45, "45s"),
            (60, "1m"),
            (120, "2m"),
            (154, "2m 34s"),
        ]
    )
    def test_format_duration(self, seconds, expected):
        assert _format_duration(seconds) == expected


class TestAutoSelectProjectForUser(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team_b = Team.objects.create(organization=self.organization, name="Team B")
        other_org = Organization.objects.create(name="Other org")
        self.other_org_team = Team.objects.create(organization=other_org, name="Other org team")

    def _select(self, *, persist: bool = True) -> bool:
        org_team_ids = [self.team.pk, self.team_b.pk]
        team_id = choose_project_for_user(
            self.user, {self.team.pk: 10, self.team_b.pk: 50}, visit_days={}, org_team_ids=org_team_ids
        )
        if team_id is None or not persist:
            return False
        return save_project_selection(self.user, team_id, org_team_ids=org_team_ids)

    @parameterized.expand(
        [
            ("first_run", None, True, {"b": True}),
            ("selection_in_another_org_is_kept", {"other": True}, True, {"other": True, "b": True}),
            ("deleted_projects_only", {"999999": True}, True, {"999999": True, "b": True}),
            ("already_enabled_here", {"a": True}, False, {"a": True}),
            ("opted_out_here", {"a": False}, False, {"a": False}),
            ("empty_map_is_left_alone", {}, False, {}),
        ]
    )
    def test_enrolls_only_when_no_project_of_this_org_is_in_the_map(
        self, _name: str, stored: dict | None, expected_written: bool, expected_map: dict
    ):
        ids = {"a": str(self.team.pk), "b": str(self.team_b.pk), "other": str(self.other_org_team.pk)}
        if stored is not None:
            self.user.partial_notification_settings = {
                DIGEST_PROJECT_SETTING_KEY: {ids.get(k, k): v for k, v in stored.items()}
            }
            self.user.save()

        assert self._select() is expected_written

        self.user.refresh_from_db()
        assert (self.user.partial_notification_settings or {})[DIGEST_PROJECT_SETTING_KEY] == {
            ids.get(k, k): v for k, v in expected_map.items()
        }

    def test_a_stale_user_does_not_overwrite_an_opt_out_saved_since_it_was_loaded(self):
        User.objects.filter(pk=self.user.pk).update(
            partial_notification_settings={DIGEST_PROJECT_SETTING_KEY: {str(self.team.pk): False}}
        )

        assert self._select() is False

        self.user.refresh_from_db()
        assert self.user.partial_notification_settings == {DIGEST_PROJECT_SETTING_KEY: {str(self.team.pk): False}}

    def test_without_persist_only_the_loaded_user_is_enrolled(self):
        assert self._select(persist=False) is False

        assert self.user.partial_notification_settings == {DIGEST_PROJECT_SETTING_KEY: {str(self.team_b.pk): True}}
        self.user.refresh_from_db()
        assert DIGEST_PROJECT_SETTING_KEY not in (self.user.partial_notification_settings or {})


class TestGetVisitorCounts(ClickhouseTestMixin, APIBaseTest):
    def test_counts_web_visitors_per_project_over_the_last_week(self):
        recent_only_team = Team.objects.create(organization=self.organization, name="Older traffic")
        silent_team = Team.objects.create(organization=self.organization, name="Silent")
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            for distinct_id, event in [("web", "$pageview"), ("mobile", "$screen"), ("custom", "signed_in")]:
                _create_event(team=self.team, event=event, distinct_id=distinct_id, timestamp="2025-01-27")
            _create_event(team=recent_only_team, event="$pageview", distinct_id="old", timestamp="2025-01-19")
            _create_event(team=silent_team, event="signed_in", distinct_id="custom", timestamp="2025-01-27")
            flush_persons_and_events()

            counts = get_visitor_counts([self.team.pk, recent_only_team.pk, silent_team.pk])

        assert counts == {self.team.pk: 2, recent_only_team.pk: 0}

    @parameterized.expand([("project_default_off", False, 2), ("project_default_on", True, 1)])
    def test_ranking_leaves_out_test_accounts_when_the_project_does(
        self, _name: str, default_checked: bool, expected: int
    ):
        self.team.test_account_filters = [
            {"key": "email", "type": "person", "value": "@example.com", "operator": "icontains"}
        ]
        self.team.test_account_filters_default_checked = default_checked
        self.team.save()
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["visitor"])
            _create_person(team_id=self.team.pk, distinct_ids=["tester"], properties={"email": "qa@example.com"})
            _create_pageview(self.team, distinct_id="visitor", timestamp="2025-01-27")
            _create_pageview(self.team, distinct_id="tester", timestamp="2025-01-27")
            flush_persons_and_events()

            counts = get_visitor_counts([self.team.pk])
            ranked = ranking_visitor_counts([self.team], counts, None)

        assert counts == {self.team.pk: 2}
        assert ranked == {self.team.pk: expected}


class TestGetOverviewForTeam(ClickhouseTestMixin, APIBaseTest):
    def test_returns_overview_with_events(self):
        session_id = str(uuid7("2025-01-25"))
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["user_1"])
            for _ in range(3):
                _create_pageview(self.team, distinct_id="user_1", session_id=session_id, timestamp="2025-01-25")
            flush_persons_and_events()

            result = get_overview_for_team(self.team)

        assert "visitors" in result
        assert result["visitors"]["current"] > 0
        assert "pageviews" in result
        assert result["pageviews"]["current"] >= 3
        assert "sessions" in result
        assert "bounce_rate" in result
        assert "avg_session_duration" in result

    def test_returns_zero_values_for_team_with_no_events(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            result = get_overview_for_team(self.team)

        assert result == {
            "visitors": {"current": 0, "previous": None, "change": None},
            "pageviews": {"current": 0, "previous": None, "change": None},
            "sessions": {"current": 0, "previous": None, "change": None},
            "bounce_rate": {"current": 0.0, "previous": None, "change": None},
            "avg_session_duration": {"current": "0s", "previous": "0s", "change": None},
            "date_from": datetime(2025, 1, 22, tzinfo=UTC),
            "date_to": datetime(2025, 1, 28, 23, 59, 59, tzinfo=UTC),
        }

    def test_compares_complete_days_only(self):
        with time_machine.travel("2025-01-29T12:00:00Z", tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["user_1"])
            for day in ["2025-01-14", "2025-01-21", "2025-01-25", "2025-01-29"]:
                _create_pageview(
                    self.team, distinct_id="user_1", session_id=str(uuid7(day)), timestamp=f"{day}T10:00:00Z"
                )
            flush_persons_and_events()

            result = get_overview_for_team(self.team)

        assert result["date_from"] == datetime(2025, 1, 22, tzinfo=UTC)
        assert result["date_to"] == datetime(2025, 1, 28, 23, 59, 59, tzinfo=UTC)
        assert result["pageviews"] == {"current": 1, "previous": 1, "change": None}

    @parameterized.expand([("project_default_off", False, 2), ("project_default_on", True, 1)])
    def test_follows_the_project_test_account_default(self, _name: str, default_checked: bool, expected: int):
        self.team.test_account_filters = [
            {"key": "email", "type": "person", "value": "@example.com", "operator": "icontains"}
        ]
        self.team.test_account_filters_default_checked = default_checked
        self.team.save()
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["visitor"])
            _create_person(team_id=self.team.pk, distinct_ids=["tester"], properties={"email": "qa@example.com"})
            _create_pageview(self.team, distinct_id="visitor", timestamp="2025-01-25")
            _create_pageview(self.team, distinct_id="tester", timestamp="2025-01-25")
            flush_persons_and_events()

            result = get_overview_for_team(self.team)
            metadata = build_team_digest(self.team)["metadata"]

        assert result["pageviews"]["current"] == expected
        assert metadata["filter_test_accounts"] is default_checked


class TestGetTopPages(ClickhouseTestMixin, APIBaseTest):
    def test_returns_pages_ordered_by_visitors(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["user_1"])
            _create_person(team_id=self.team.pk, distinct_ids=["user_2"])
            _create_person(team_id=self.team.pk, distinct_ids=["user_3"])
            session1, session2, session3 = str(uuid7("2025-01-25")), str(uuid7("2025-01-25")), str(uuid7("2025-01-25"))
            _create_pageview(
                self.team,
                distinct_id="user_1",
                session_id=session1,
                url="https://example.com/popular",
                timestamp="2025-01-25",
            )
            _create_pageview(
                self.team,
                distinct_id="user_2",
                session_id=session2,
                url="https://example.com/popular",
                timestamp="2025-01-25",
            )
            _create_pageview(
                self.team,
                distinct_id="user_3",
                session_id=session3,
                url="https://example.com/popular",
                timestamp="2025-01-25",
            )
            _create_pageview(
                self.team,
                distinct_id="user_1",
                session_id=session1,
                url="https://example.com/less-popular",
                timestamp="2025-01-25",
            )
            flush_persons_and_events()

            result = get_top_pages(self.team)

        assert len(result) >= 2
        assert result[0]["visitors"] >= result[-1]["visitors"]
        assert "path" in result[0]
        assert "change" in result[0]
        assert result[0]["change"] is None

    def test_includes_week_over_week_change(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["prev_user"])
            _create_pageview(
                self.team,
                distinct_id="prev_user",
                session_id=str(uuid7("2025-01-18")),
                url="https://example.com/pricing",
                timestamp="2025-01-18",
            )
            for i in range(3):
                distinct_id = f"curr_user_{i}"
                _create_person(team_id=self.team.pk, distinct_ids=[distinct_id])
                _create_pageview(
                    self.team,
                    distinct_id=distinct_id,
                    session_id=str(uuid7("2025-01-25")),
                    url="https://example.com/pricing",
                    timestamp="2025-01-25",
                )
            flush_persons_and_events()

            result = get_top_pages(self.team)

        assert len(result) == 1
        assert result[0]["visitors"] == 3
        change = result[0]["change"]
        assert change is not None
        assert change["direction"] == "Up"
        assert change["text"].startswith("Up")

    def test_respects_limit(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["user_1"])
            session = str(uuid7("2025-01-25"))
            for i in range(5):
                _create_pageview(
                    self.team,
                    distinct_id="user_1",
                    session_id=session,
                    url=f"https://example.com/page-{i}",
                    timestamp="2025-01-25",
                )
            flush_persons_and_events()

            result = get_top_pages(self.team, limit=2)

        assert len(result) <= 2

    def test_returns_empty_for_no_events(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            result = get_top_pages(self.team)
        assert result == []


class TestGetTopSources(ClickhouseTestMixin, APIBaseTest):
    def test_returns_sources_with_visitors(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["user_1"])
            session = str(uuid7("2025-01-25"))
            _create_pageview(
                self.team,
                distinct_id="user_1",
                session_id=session,
                referring_domain="google.com",
                url="https://example.com/",
                timestamp="2025-01-25",
            )
            flush_persons_and_events()

            result = get_top_sources(self.team)

        sources = [r["name"] for r in result]
        assert sources == ["google.com"]
        assert all(r["visitors"] > 0 for r in result)
        assert "change" in result[0]
        assert result[0]["change"] is None

    def test_includes_week_over_week_change(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["prev_user"])
            _create_pageview(
                self.team,
                distinct_id="prev_user",
                session_id=str(uuid7("2025-01-18")),
                referring_domain="google.com",
                url="https://example.com/",
                timestamp="2025-01-18",
            )
            for i in range(3):
                distinct_id = f"curr_user_{i}"
                _create_person(team_id=self.team.pk, distinct_ids=[distinct_id])
                _create_pageview(
                    self.team,
                    distinct_id=distinct_id,
                    session_id=str(uuid7("2025-01-25")),
                    referring_domain="google.com",
                    url="https://example.com/",
                    timestamp="2025-01-25",
                )
            flush_persons_and_events()

            result = get_top_sources(self.team)

        google = next(r for r in result if r["name"] == "google.com")
        assert google["visitors"] == 3
        change = google["change"]
        assert change is not None
        assert change["direction"] == "Up"
        assert change["text"].startswith("Up")

    def test_filters_out_empty_sources(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["user_1"])
            session = str(uuid7("2025-01-25"))
            _create_pageview(
                self.team,
                distinct_id="user_1",
                session_id=session,
                url="https://example.com/",
                timestamp="2025-01-25",
            )
            flush_persons_and_events()

            result = get_top_sources(self.team)

        assert all(r["name"] != "" for r in result)

    def test_returns_empty_for_no_events(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            result = get_top_sources(self.team)
        assert result == []


class TestGetGoalsForTeam(ClickhouseTestMixin, APIBaseTest):
    def test_returns_empty_when_no_actions(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            result = get_goals_for_team(self.team)
        assert result == []

    def test_returns_goals_with_conversions(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            create_action(
                team=self.team,
                name="Signed Up",
                steps_json=[{"event": "signed_up"}],
                last_calculated_at=timezone.now(),
            )
            _create_person(team_id=self.team.pk, distinct_ids=["user_1"])
            session = str(uuid7("2025-01-25"))
            _create_pageview(self.team, distinct_id="user_1", session_id=session, timestamp="2025-01-25")
            _create_event(
                team=self.team,
                event="signed_up",
                distinct_id="user_1",
                timestamp="2025-01-25",
                properties={"$session_id": session},
            )
            flush_persons_and_events()

            result = get_goals_for_team(self.team)

        assert len(result) >= 1
        goal = next(g for g in result if g["name"] == "Signed Up")
        assert goal["conversions"] >= 1

    @patch(WAREHOUSE_ACCESS_CONTROL_FLAG, new=Mock(return_value=True))
    def test_userless_job_reads_an_action_filter_through_a_warehouse_join(self):
        create_action(
            team=self.team,
            name="Signed Up",
            steps_json=[{"event": "signed_up", "properties": [filter_through_warehouse_join(self.team)]}],
            last_calculated_at=timezone.now(),
        )
        goal_row = (5, 0, "Signed Up", (3, 0), (2, 0))

        with patch("posthog.hogql.query.sync_execute", return_value=([goal_row], [])):
            with self.assertRaises(TableAccessDeniedError):
                get_goals_for_team(self.team)
            result = get_goals_for_team(self.team, bypass_warehouse_access_control=True)

        assert [(goal["name"], goal["conversions"]) for goal in result] == [("Signed Up", 3)]


class TestBuildTeamDigest(ClickhouseTestMixin, APIBaseTest):
    def test_returns_all_expected_keys(self):
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["user_1"])
            session = str(uuid7("2025-01-25"))
            _create_pageview(
                self.team, distinct_id="user_1", session_id=session, url="https://example.com/", timestamp="2025-01-25"
            )
            flush_persons_and_events()

            result = build_team_digest(self.team)

        assert result["team"] == self.team
        assert "top_pages" in result
        assert "top_sources" in result
        assert "goals" in result
        assert "dashboard_url" in result
        assert "utm_source=web_analytics_weekly_digest" in result["dashboard_url"]
        assert f"/project/{self.team.pk}/web" in result["dashboard_url"]
        assert result["metadata"]["data_status"] == "ok"

    @parameterized.expand(
        [
            ("no_events", None, "no_sessions"),
            ("custom_events_only", "signed_in", "no_web_sessions"),
            ("pageviews_outside_period", "$pageview", "no_sessions"),
            ("custom_events_with_non_uuidv7_session_id", "signed_in", "no_sessions", "custom-session-1"),
        ]
    )
    def test_works_with_no_web_traffic(
        self, _name: str, event: str | None, expected_status: str, session_id: str | None = None
    ) -> None:
        with time_machine.travel(QUERY_TIMESTAMP, tick=False):
            if event:
                _create_person(team_id=self.team.pk, distinct_ids=["user_1"])
                timestamp = "2025-01-10" if event == "$pageview" else "2025-01-25"
                _create_event(
                    team=self.team,
                    event=event,
                    distinct_id="user_1",
                    timestamp=timestamp,
                    properties={"$session_id": session_id or str(uuid7(timestamp))},
                )
                flush_persons_and_events()

            result = build_team_digest(self.team)
            visitor_counts = get_visitor_counts([self.team.pk])
            zero_traffic = build_zero_traffic_digest(self.team)

        assert visitor_counts == {}
        assert {**zero_traffic, "metadata": None} == {**result, "metadata": None}
        assert zero_traffic["metadata"] == {**result["metadata"], "data_status": "unknown"}
        assert result["team"] == self.team
        assert result["visitors"] == {"current": 0, "previous": None, "change": None}
        assert result["pageviews"] == {"current": 0, "previous": None, "change": None}
        assert result["sessions"] == {"current": 0, "previous": None, "change": None}
        assert result["bounce_rate"] == {"current": 0.0, "previous": None, "change": None}
        assert result["avg_session_duration"] == {"current": "0s", "previous": "0s", "change": None}
        assert result["top_pages"] == []
        assert result["top_sources"] == []
        assert result["goals"] == []
        assert result["metadata"]["data_status"] == expected_status
        assert result["metadata"]["date_from"].date().isoformat() == "2025-01-22"
        assert result["metadata"]["date_to"].date().isoformat() == "2025-01-28"

    def test_metadata_period_matches_a_cached_overview(self) -> None:
        with time_machine.travel("2025-01-28T23:00:00Z", tick=False):
            build_team_digest(self.team)
        with time_machine.travel("2025-01-29T01:00:00Z", tick=False):
            result = build_team_digest(self.team)

        assert result["metadata"]["date_from"].date().isoformat() == "2025-01-21"
        assert result["metadata"]["date_to"].date().isoformat() == "2025-01-27"

    @patch(WAREHOUSE_ACCESS_CONTROL_FLAG, new=Mock(return_value=True))
    def test_scheduled_digest_reads_a_test_account_filter_through_a_warehouse_join(self):
        self.team.test_account_filters = [filter_through_warehouse_join(self.team)]
        self.team.test_account_filters_default_checked = True
        self.team.save()

        with patch("posthog.hogql.query.sync_execute", return_value=([], [])):
            with self.assertRaises(TableAccessDeniedError):
                build_team_digest(self.team)
            build = build_team_digests([self.team])

        assert list(build.digests) == [self.team.id]
        assert build.failed_teams == []
