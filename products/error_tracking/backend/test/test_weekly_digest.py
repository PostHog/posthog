import time
from collections.abc import Callable
from datetime import timedelta
from uuid import uuid4

from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, _create_person, flush_persons_and_events
from unittest.mock import patch

from django.db import DEFAULT_DB_ALIAS, OperationalError
from django.utils import timezone

from parameterized import parameterized

from posthog.schema import HogQLQueryResponse

from posthog.clickhouse.client import sync_execute
from posthog.exceptions import ClickHouseAtCapacity, ClickHouseClusterMemoryLimitExceeded
from posthog.models import Team, User
from posthog.models.organization import Organization
from posthog.models.utils import uuid7
from posthog.tasks.email_utils import compute_week_over_week_change

from products.error_tracking.backend.facade.contracts import ExceptionSummary
from products.error_tracking.backend.models import (
    ErrorTrackingIssue,
    ErrorTrackingIssueFingerprintV2,
    ErrorTrackingRecommendation,
    sync_issues_to_clickhouse,
)
from products.error_tracking.backend.weekly_digest import (
    auto_select_project_for_user,
    build_team_digest_data,
    get_crash_free_sessions,
    get_daily_exception_counts,
    get_exception_counts,
    get_exception_summary_for_team,
    get_new_issues_for_team,
    get_org_ids_with_exceptions,
    get_source_maps_recommendation_for_team,
    get_top_issues_for_team,
)

from ee.clickhouse.materialized_columns.columns import materialize


def _days_ago(n: int) -> str:
    return (timezone.now() - timedelta(days=n)).isoformat()


class TestWeeklyDigest(ClickhouseTestMixin, APIBaseTest):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        materialize("events", "$exception_issue_id", is_nullable=True)

    def _create_issue(self, name: str = "TestError", description: str = "something broke") -> ErrorTrackingIssue:
        issue = ErrorTrackingIssue.objects.create(
            id=uuid7(),
            team=self.team,
            status=ErrorTrackingIssue.Status.ACTIVE,
            name=name,
            description=description,
        )
        ErrorTrackingIssueFingerprintV2.objects.create(
            team=self.team,
            issue=issue,
            fingerprint=str(uuid4()),
        )
        # issue_id resolves via the fingerprint issue state table in ClickHouse
        sync_issues_to_clickhouse(issue_ids=[issue.id], team_id=self.team.pk)
        return issue

    def _create_exception_event(
        self,
        issue_id: str | None = None,
        distinct_id: str = "user_1",
        timestamp: str | None = None,
        session_id: str | None = None,
    ) -> None:
        props: dict = {}
        if issue_id:
            props["$exception_issue_id"] = str(issue_id)
            fingerprint = (
                ErrorTrackingIssueFingerprintV2.objects.filter(issue_id=issue_id)
                .values_list("fingerprint", flat=True)
                .first()
            )
            if fingerprint:
                props["$exception_fingerprint"] = fingerprint
        if session_id:
            props["$session_id"] = session_id

        _create_event(
            distinct_id=distinct_id,
            event="$exception",
            team=self.team,
            properties=props,
            timestamp=timestamp or _days_ago(1),
        )

    def _create_pageview(
        self,
        distinct_id: str = "user_1",
        timestamp: str | None = None,
        session_id: str | None = None,
    ) -> None:
        props: dict = {}
        if session_id:
            props["$session_id"] = session_id

        _create_event(
            distinct_id=distinct_id,
            event="$pageview",
            team=self.team,
            properties=props,
            timestamp=timestamp or _days_ago(1),
        )

    def _create_person_with_email(self, distinct_id: str, email: str) -> None:
        _create_person(distinct_ids=[distinct_id], properties={"email": email}, team=self.team)

    def _set_internal_user_filter(self) -> None:
        self.team.test_account_filters = [
            {"key": "email", "type": "person", "operator": "not_icontains", "value": "@internal.com"}
        ]
        self.team.save()

    def test_get_exception_counts_returns_teams_with_exceptions(self):
        issue = self._create_issue()
        self._create_exception_event(issue_id=issue.id)
        flush_persons_and_events()

        results = get_exception_counts(team_ids=[self.team.pk])

        assert len(results) == 1
        assert results[0][0] == self.team.pk

    def test_get_exception_counts_excludes_old_events(self):
        issue = self._create_issue()
        self._create_exception_event(issue_id=issue.id, timestamp=_days_ago(10))
        flush_persons_and_events()

        results = get_exception_counts(team_ids=[self.team.pk])
        assert results == []

    def test_get_crash_free_sessions(self):
        s1, s2, s3 = str(uuid7()), str(uuid7()), str(uuid7())
        self._create_pageview(session_id=s1)
        self._create_pageview(session_id=s2)
        self._create_pageview(session_id=s3)
        self._create_exception_event(session_id=s3)
        flush_persons_and_events()

        result = get_crash_free_sessions(self.team)

        assert result is not None
        assert result.total_sessions == 3
        assert result.crash_free_rate == 66.67

    def test_get_crash_free_sessions_empty_when_no_sessions(self):
        result = get_crash_free_sessions(self.team)
        assert result is None

    def test_get_crash_free_sessions_includes_previous_week_comparison(self):
        s1, s2, s3 = str(uuid7()), str(uuid7()), str(uuid7())
        self._create_pageview(session_id=s1, timestamp=_days_ago(1))
        self._create_pageview(session_id=s2, timestamp=_days_ago(1))
        self._create_exception_event(session_id=s2, timestamp=_days_ago(1))

        self._create_pageview(session_id=s3, timestamp=_days_ago(10))
        self._create_exception_event(session_id=s3, timestamp=_days_ago(10))
        flush_persons_and_events()

        result = get_crash_free_sessions(self.team)

        assert result is not None
        assert result.total_sessions == 2
        assert result.crash_free_rate == 50.0
        assert result.total_sessions_change is not None

    def test_get_daily_exception_counts_returns_7_days(self):
        issue = self._create_issue()
        self._create_exception_event(issue_id=issue.id, timestamp=_days_ago(1))
        self._create_exception_event(issue_id=issue.id, timestamp=_days_ago(1))
        self._create_exception_event(issue_id=issue.id, timestamp=_days_ago(3))
        flush_persons_and_events()

        result = get_daily_exception_counts(self.team)

        assert len(result) == 7

        today = timezone.now().date()
        day_1_ago = (today - timedelta(days=1)).strftime("%a")
        day_3_ago = (today - timedelta(days=3)).strftime("%a")

        counts = {d["day"]: d["count"] for d in result}
        assert counts[day_1_ago] == 2
        assert counts[day_3_ago] == 1

        pcts = {d["day"]: d["height_percent"] for d in result}
        assert pcts[day_1_ago] == 100
        assert pcts[day_3_ago] == 50

    def test_get_daily_exception_counts_empty(self):
        result = get_daily_exception_counts(self.team)

        assert len(result) == 7
        assert all(d["count"] == 0 for d in result)

    def test_get_top_issues_for_team(self) -> None:
        issue_a = self._create_issue(name="FrequentError", description="happens a lot")
        issue_b = self._create_issue(name="RareError", description="happens rarely")

        for _ in range(5):
            self._create_exception_event(issue_id=issue_a.id)
        for _ in range(2):
            self._create_exception_event(issue_id=issue_b.id)
        flush_persons_and_events()

        def route_read(model: type, **hints: object) -> str:
            return "unavailable_replica" if model is ErrorTrackingIssueFingerprintV2 else DEFAULT_DB_ALIAS

        with (
            patch("posthog.hogql.query.sync_execute", wraps=sync_execute) as execute,
            patch("django.db.router.db_for_read", side_effect=route_read),
        ):
            result = get_top_issues_for_team(self.team)

        assert execute.call_count == 1
        assert 0 < execute.call_args.kwargs["send_receive_timeout"] <= 120

        assert len(result) == 2
        assert result[0]["name"] == "FrequentError"
        assert result[0]["occurrence_count"] == 5
        assert result[1]["name"] == "RareError"
        assert result[1]["occurrence_count"] == 2
        assert "/error-tracking/" in result[0]["url"]

    def test_get_top_issues_sparkline_is_chronological(self):
        issue = self._create_issue(name="SparklineTest")
        self._create_exception_event(issue_id=issue.id, timestamp=_days_ago(5))
        for _ in range(3):
            self._create_exception_event(issue_id=issue.id, timestamp=_days_ago(3))
        for _ in range(2):
            self._create_exception_event(issue_id=issue.id, timestamp=_days_ago(1))
        flush_persons_and_events()

        result = get_top_issues_for_team(self.team)

        assert len(result) == 1
        sparkline = result[0]["sparkline"]
        heights = [bar["height_percent"] for bar in sparkline]
        # day -5 had 1 event, day -3 had 3 (max), day -1 had 2; others had 0
        # chronological order means the peak (100) must come after the first nonzero value
        nonzero = [(i, h) for i, h in enumerate(heights) if h > 0]
        assert len(nonzero) == 3
        assert nonzero[0][0] < nonzero[1][0] < nonzero[2][0]
        assert nonzero[1][1] == 100  # day -3 is the max

    @parameterized.expand(
        [
            ("top", get_top_issues_for_team, 7, False),
            ("new", get_new_issues_for_team, 7, False),
            ("top_empty", get_top_issues_for_team, 0, False),
            ("new_empty", get_new_issues_for_team, 0, False),
            ("top_recent_changes", get_top_issues_for_team, 7, True),
            ("new_recent_changes", get_new_issues_for_team, 7, True),
        ]
    )
    def test_issue_lists_limit_to_5_active_issues(
        self, _name: str, get_issues: Callable[[Team], list[dict]], active_count: int, recent_changes: bool
    ) -> None:
        active_ids = set()
        for i in range(active_count):
            issue = self._create_issue(name=f"Error{i}")
            active_ids.add(str(issue.id))
            self._create_exception_event(issue_id=issue.id)
        if recent_changes:
            ErrorTrackingIssue.objects.filter(team=self.team, id__in=active_ids).update(
                status=ErrorTrackingIssue.Status.RESOLVED
            )
            with patch("products.error_tracking.backend.models.time") as mock_time:
                mock_time.time.return_value = time.time() + 10
                sync_issues_to_clickhouse(issue_ids=list(active_ids), team_id=self.team.pk)
            ErrorTrackingIssue.objects.filter(team=self.team, id__in=active_ids).update(
                status=ErrorTrackingIssue.Status.ACTIVE, state_updated_at=timezone.now() - timedelta(minutes=2)
            )
        inactive_ids = []
        inactive_statuses = [
            status for status in ErrorTrackingIssue.Status if status != ErrorTrackingIssue.Status.ACTIVE
        ]
        for i in range(6):
            issue = self._create_issue(name=f"InactiveError{i}")
            for _ in range(2):
                self._create_exception_event(issue_id=issue.id)
            ErrorTrackingIssue.objects.filter(id=issue.id).update(
                status=inactive_statuses[i % len(inactive_statuses)],
                state_updated_at=timezone.now() - timedelta(minutes=2) if recent_changes else None,
            )
            inactive_ids.append(issue.id)
        if not recent_changes:
            with patch("products.error_tracking.backend.models.time") as mock_time:
                mock_time.time.return_value = time.time() + 10
                sync_issues_to_clickhouse(issue_ids=inactive_ids, team_id=self.team.pk)
        flush_persons_and_events()

        result = get_issues(self.team)
        assert len(result) == min(5, active_count)
        assert all(str(issue["id"]) in active_ids for issue in result)

    def test_get_new_issues_for_team(self):
        new_issue = self._create_issue(name="NewBug")
        for _ in range(3):
            self._create_exception_event(issue_id=new_issue.id)

        old_issue = ErrorTrackingIssue.objects.create(
            id=uuid7(),
            team=self.team,
            status=ErrorTrackingIssue.Status.ACTIVE,
            name="OldBug",
        )
        ErrorTrackingIssue.objects.filter(id=old_issue.id).update(created_at=timezone.now() - timedelta(days=14))
        ErrorTrackingIssueFingerprintV2.objects.create(team=self.team, issue=old_issue, fingerprint=str(uuid4()))
        # first_seen is auto_now_add; backdate it so the issue counts as old (newness comes from state-table first_seen)
        ErrorTrackingIssueFingerprintV2.objects.filter(issue=old_issue).update(
            first_seen=timezone.now() - timedelta(days=14)
        )
        sync_issues_to_clickhouse(issue_ids=[old_issue.id], team_id=self.team.pk)
        for _ in range(10):
            self._create_exception_event(issue_id=old_issue.id)
        flush_persons_and_events()

        result = get_new_issues_for_team(self.team)

        names = [r["name"] for r in result]
        assert "NewBug" in names
        assert "OldBug" not in names

    def test_get_new_issues_empty_when_none(self):
        result = get_new_issues_for_team(self.team)
        assert result == []

    @parameterized.expand(["new_only", "digest"])
    def test_completed_new_issues_survive_incomplete_older_ranking(self, caller: str) -> None:
        new_issue = self._create_issue(name="NewError")
        self._create_exception_event(issue_id=new_issue.id)
        for _ in range(3):
            old_issue = self._create_issue(name="OldError")
            ErrorTrackingIssueFingerprintV2.objects.filter(issue=old_issue).update(
                first_seen=timezone.now() - timedelta(days=14)
            )
            ErrorTrackingIssue.objects.filter(id=old_issue.id).update(
                status=ErrorTrackingIssue.Status.RESOLVED, created_at=timezone.now() - timedelta(days=14)
            )
            with patch("products.error_tracking.backend.models.time") as mock_time:
                mock_time.time.return_value = time.time() + 10
                sync_issues_to_clickhouse(issue_ids=[old_issue.id], team_id=self.team.pk)
            for _ in range(2):
                self._create_exception_event(issue_id=old_issue.id)
        flush_persons_and_events()

        with patch("products.error_tracking.backend.weekly_digest.DIGEST_ISSUE_CANDIDATE_LIMIT", 2):
            if caller == "new_only":
                issues = get_new_issues_for_team(self.team)
            else:
                section = build_team_digest_data(self.team)
                assert section is not None
                assert section["top_issues"] == []
                assert section["issue_lists_unavailable"] is True
                issues = section["new_issues"]
        assert [str(issue["id"]) for issue in issues] == [str(new_issue.id)]

    @parameterized.expand(
        [
            ("new_only_capacity", "new_only", ClickHouseAtCapacity),
            ("digest_capacity", "digest", ClickHouseAtCapacity),
            ("new_only_memory", "new_only", ClickHouseClusterMemoryLimitExceeded),
            ("digest_memory", "digest", ClickHouseClusterMemoryLimitExceeded),
        ]
    )
    def test_capacity_errors_reach_digest_retry(self, _name: str, caller: str, error: type[Exception]) -> None:
        with patch(
            "posthog.hogql.query.execute_hogql_query",
            side_effect=[error(), HogQLQueryResponse(results=[[0, 0, 0, 0]])],
        ):
            with self.assertRaises(error):
                if caller == "new_only":
                    get_new_issues_for_team(self.team)
                else:
                    build_team_digest_data(self.team, daily_rows=[(timezone.now().date() - timedelta(days=1), 1, 0)])

    @parameterized.expand(["clickhouse", "postgres", "details"])
    def test_expired_issue_query_keeps_only_summary(self, boundary: str) -> None:
        issue = self._create_issue()
        self._create_exception_event(issue_id=issue.id)
        flush_persons_and_events()
        clocks = {
            "clickhouse": [0, 0, 121],
            "postgres": [0, 0, 1, 121],
            "details": [0, 0, 1, 2, 3, 121],
        }
        with (
            patch("products.error_tracking.backend.weekly_digest.time") as clock,
            patch("posthog.hogql.query.monotonic", return_value=0),
        ):
            clock.monotonic.side_effect = clocks[boundary] + [121] * 5
            section = build_team_digest_data(self.team, daily_rows=[(timezone.now().date() - timedelta(days=1), 1, 0)])
        assert section is not None
        assert section["exception_count"] == 1
        assert section["top_issues"] == []
        assert section["new_issues"] == []
        assert section["issue_lists_unavailable"] is True

    @parameterized.expand([5, 6])
    def test_top_issues_survive_low_ranked_inactive_candidates(self, inactive_count: int) -> None:
        active_ids = set()
        for _ in range(5):
            issue = self._create_issue()
            active_ids.add(str(issue.id))
            for _ in range(2):
                self._create_exception_event(issue_id=issue.id)
        for _ in range(inactive_count):
            issue = self._create_issue()
            ErrorTrackingIssueFingerprintV2.objects.filter(issue=issue).update(
                first_seen=timezone.now() - timedelta(days=14)
            )
            ErrorTrackingIssue.objects.filter(id=issue.id).update(
                status=ErrorTrackingIssue.Status.RESOLVED, created_at=timezone.now() - timedelta(days=14)
            )
            with patch("products.error_tracking.backend.models.time") as mock_time:
                mock_time.time.return_value = time.time() + 10
                sync_issues_to_clickhouse(issue_ids=[issue.id], team_id=self.team.pk)
            self._create_exception_event(issue_id=issue.id)
        flush_persons_and_events()

        with patch("products.error_tracking.backend.weekly_digest.DIGEST_ISSUE_CANDIDATE_LIMIT", 5):
            section = build_team_digest_data(self.team)
        assert section is not None
        assert {str(issue["id"]) for issue in section["top_issues"]} == active_ids
        assert section["issue_lists_unavailable"] is False

    def test_second_detail_failure_keeps_completed_top_issues(self) -> None:
        issue = self._create_issue()
        self._create_exception_event(issue_id=issue.id)
        flush_persons_and_events()
        primary = ErrorTrackingIssue.objects.using(DEFAULT_DB_ALIAS)
        with patch.object(
            ErrorTrackingIssue.objects, "using", side_effect=[primary, primary, OperationalError("read failed")]
        ):
            section = build_team_digest_data(self.team)
        assert section is not None
        assert [str(row["id"]) for row in section["top_issues"]] == [str(issue.id)]
        assert section["new_issues"] == []
        assert section["issue_lists_unavailable"] is True

    def test_summary_not_suppressed_by_high_issue_cardinality(self):
        # 101+ prior-week issues used to fill HogQL's injected LIMIT 100 and truncate away the current week
        for _ in range(101):
            self._create_exception_event(issue_id=str(uuid7()), timestamp=_days_ago(10))
        issue = self._create_issue()
        self._create_exception_event(issue_id=issue.id)
        flush_persons_and_events()

        result = get_exception_summary_for_team(self.team)

        assert result is not None
        assert result.exception_count == 1
        assert result.prev_exception_count == 101

    def test_top_issues_follow_issue_merges(self):
        issue_a = self._create_issue(name="OriginalIssue")
        self._create_exception_event(issue_id=issue_a.id)  # ingested while the fingerprint pointed at A
        issue_b = ErrorTrackingIssue.objects.create(
            id=uuid7(), team=self.team, status=ErrorTrackingIssue.Status.ACTIVE, name="MergedIntoIssue"
        )
        ErrorTrackingIssueFingerprintV2.objects.filter(issue=issue_a).update(issue=issue_b)
        # force a later state version so the merge wins argMax
        with patch("products.error_tracking.backend.models.time") as mock_time:
            mock_time.time.return_value = time.time() + 10
            sync_issues_to_clickhouse(issue_ids=[issue_b.id], team_id=self.team.pk)
        flush_persons_and_events()

        result = get_top_issues_for_team(self.team)

        assert len(result) == 1
        assert str(result[0]["id"]) == str(issue_b.id)
        assert result[0]["name"] == "MergedIntoIssue"

    def test_get_org_ids_with_exceptions(self):
        issue = self._create_issue()
        self._create_exception_event(issue_id=issue.id)
        flush_persons_and_events()

        org_ids = get_org_ids_with_exceptions()

        assert self.team.organization_id in org_ids

    def test_get_org_ids_with_exceptions_empty(self):
        org_ids = get_org_ids_with_exceptions()
        assert org_ids == []

    def test_get_exception_summary_for_team(self):
        issue = self._create_issue()
        for _ in range(3):
            self._create_exception_event(issue_id=issue.id)
        self._create_exception_event(issue_id=None)  # ingestion failure
        flush_persons_and_events()

        result = get_exception_summary_for_team(self.team)

        assert result == ExceptionSummary(exception_count=4, ingestion_failure_count=1, prev_exception_count=0)

    def test_get_exception_summary_for_team_includes_previous_week(self):
        issue = self._create_issue()
        for _ in range(3):
            self._create_exception_event(issue_id=issue.id, timestamp=_days_ago(1))
        for _ in range(5):
            self._create_exception_event(issue_id=issue.id, timestamp=_days_ago(10))
        flush_persons_and_events()

        result = get_exception_summary_for_team(self.team)

        assert result is not None
        assert result.exception_count == 3
        assert result.prev_exception_count == 5

    def test_get_exception_summary_for_team_excludes_other_teams(self):
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")

        issue = self._create_issue()
        self._create_exception_event(issue_id=issue.id)
        flush_persons_and_events()

        result = get_exception_summary_for_team(other_team)

        assert result is None or result.exception_count == 0

    @parameterized.expand(["engineering", "data", "founder", "Engineering", "DATA", "Founder"])
    def test_auto_select_project_enrolls_eligible_roles(self, role):
        self.user.role_at_organization = role
        self.user.save()

        team_exception_counts = {
            self.team.pk: ExceptionSummary(exception_count=10, ingestion_failure_count=0, prev_exception_count=0),
        }

        auto_select_project_for_user(self.user, self.organization.id, team_exception_counts)
        self.user.refresh_from_db()

        settings = self.user.notification_settings or {}
        project_enabled = settings.get("error_tracking_weekly_digest_project_enabled", {})
        assert project_enabled[str(self.team.pk)] is True

    @parameterized.expand(["marketing", "sales", "leadership", "product", "other", None])
    def test_auto_select_project_sets_empty_for_ineligible_roles(self, role):
        self.user.role_at_organization = role
        self.user.save()

        team_exception_counts = {
            self.team.pk: ExceptionSummary(exception_count=10, ingestion_failure_count=0, prev_exception_count=0),
        }

        auto_select_project_for_user(self.user, self.organization.id, team_exception_counts)
        self.user.refresh_from_db()

        settings = self.user.notification_settings or {}
        project_enabled = settings.get("error_tracking_weekly_digest_project_enabled", {})
        assert project_enabled == {}

    def test_auto_select_project_skips_if_already_configured(self):
        self.user.role_at_organization = "engineering"
        self.user.partial_notification_settings = {
            "error_tracking_weekly_digest_project_enabled": {str(self.team.pk): True},
        }
        self.user.save()

        team_exception_counts = {
            self.team.pk: ExceptionSummary(exception_count=5, ingestion_failure_count=0, prev_exception_count=0),
        }

        auto_select_project_for_user(self.user, self.organization.id, team_exception_counts)
        self.user.refresh_from_db()

        settings = self.user.notification_settings or {}
        assert settings["error_tracking_weekly_digest_project_enabled"] == {str(self.team.pk): True}

    def test_auto_select_project_keeps_an_opt_out_saved_since_the_user_was_loaded(self):
        self.user.role_at_organization = "engineering"
        self.user.save()
        User.objects.filter(pk=self.user.pk).update(
            partial_notification_settings={"error_tracking_weekly_digest_project_enabled": {str(self.team.pk): False}}
        )
        team_exception_counts = {
            self.team.pk: ExceptionSummary(exception_count=5, ingestion_failure_count=0, prev_exception_count=0),
        }

        auto_select_project_for_user(self.user, self.organization.id, team_exception_counts)
        self.user.refresh_from_db()

        assert self.user.partial_notification_settings == {
            "error_tracking_weekly_digest_project_enabled": {str(self.team.pk): False}
        }

    def test_auto_select_project_noop_when_no_exceptions(self):
        auto_select_project_for_user(self.user, self.organization.id, {})
        self.user.refresh_from_db()

        assert "error_tracking_weekly_digest_project_enabled" not in (self.user.partial_notification_settings or {})

    def test_get_exception_summary_filters_internal_users(self):
        self._set_internal_user_filter()
        issue = self._create_issue()
        self._create_person_with_email("regular_user", "user@external.com")
        self._create_person_with_email("internal_user", "bot@internal.com")
        self._create_exception_event(issue_id=issue.id, distinct_id="regular_user")
        self._create_exception_event(issue_id=issue.id, distinct_id="regular_user")
        self._create_exception_event(issue_id=issue.id, distinct_id="internal_user")
        flush_persons_and_events()

        result = get_exception_summary_for_team(self.team)

        assert result is not None
        assert result.exception_count == 2

    def test_get_daily_exception_counts_filters_internal_users(self):
        self._set_internal_user_filter()
        issue = self._create_issue()
        self._create_person_with_email("regular_user", "user@external.com")
        self._create_person_with_email("internal_user", "bot@internal.com")
        self._create_exception_event(issue_id=issue.id, distinct_id="regular_user")
        self._create_exception_event(issue_id=issue.id, distinct_id="internal_user")
        flush_persons_and_events()

        result = get_daily_exception_counts(self.team)

        assert sum(d["count"] for d in result) == 1

    @parameterized.expand([("person", False), ("qualified_hogql", True)])
    def test_get_top_issues_filters_internal_users(self, _name: str, qualified_hogql: bool) -> None:
        if qualified_hogql:
            self.team.test_account_filters = [{"type": "hogql", "key": "events.distinct_id != 'internal_user'"}]
            self.team.save()
        else:
            self._set_internal_user_filter()
        issue = self._create_issue()
        self._create_person_with_email("regular_user", "user@external.com")
        self._create_person_with_email("internal_user", "bot@internal.com")
        self._create_exception_event(issue_id=issue.id, distinct_id="regular_user")
        self._create_exception_event(issue_id=issue.id, distinct_id="internal_user")
        self._create_exception_event(issue_id=issue.id, distinct_id="internal_user")
        flush_persons_and_events()

        result = get_top_issues_for_team(self.team)

        assert len(result) == 1
        assert result[0]["occurrence_count"] == 1

    @parameterized.expand([("person", False), ("qualified_hogql", True)])
    def test_get_new_issues_filters_internal_users(self, _name: str, qualified_hogql: bool) -> None:
        if qualified_hogql:
            self.team.test_account_filters = [{"type": "hogql", "key": "events.distinct_id != 'internal_user'"}]
            self.team.save()
        else:
            self._set_internal_user_filter()
        issue = self._create_issue()
        self._create_person_with_email("regular_user", "user@external.com")
        self._create_person_with_email("internal_user", "bot@internal.com")
        self._create_exception_event(issue_id=issue.id, distinct_id="regular_user")
        self._create_exception_event(issue_id=issue.id, distinct_id="internal_user")
        self._create_exception_event(issue_id=issue.id, distinct_id="internal_user")
        flush_persons_and_events()

        result = get_new_issues_for_team(self.team)

        assert len(result) == 1
        assert result[0]["occurrence_count"] == 1

    def test_get_crash_free_sessions_filters_internal_users(self):
        self._set_internal_user_filter()
        s1, s2 = str(uuid7()), str(uuid7())
        self._create_person_with_email("regular_user", "user@external.com")
        self._create_person_with_email("internal_user", "bot@internal.com")
        self._create_pageview(distinct_id="regular_user", session_id=s1)
        self._create_pageview(distinct_id="internal_user", session_id=s2)
        self._create_exception_event(distinct_id="internal_user", session_id=s2)
        flush_persons_and_events()

        result = get_crash_free_sessions(self.team)

        assert result is not None
        assert result.total_sessions == 1
        assert result.crash_free_rate == 100.0


class TestComputeWeekOverWeekChange:
    def test_increase_when_higher_is_better(self):
        result = compute_week_over_week_change(150, 100, higher_is_better=True)
        assert result is not None
        assert result["percent"] == 50
        assert result["direction"] == "Up"
        assert result["color"] == "#2f7d4f"
        assert result["text"] == "Up 50%"
        assert result["long_text"] == "Up 50% from previous week"

    def test_decrease_when_higher_is_better(self):
        result = compute_week_over_week_change(50, 100, higher_is_better=True)
        assert result is not None
        assert result["percent"] == 50
        assert result["direction"] == "Down"
        assert result["color"] == "#a13232"

    def test_increase_when_lower_is_better(self):
        result = compute_week_over_week_change(150, 100, higher_is_better=False)
        assert result is not None
        assert result["color"] == "#a13232"
        assert result["direction"] == "Up"

    def test_decrease_when_lower_is_better(self):
        result = compute_week_over_week_change(50, 100, higher_is_better=False)
        assert result is not None
        assert result["color"] == "#2f7d4f"
        assert result["direction"] == "Down"

    def test_rounds_to_whole_number(self):
        result = compute_week_over_week_change(113, 100, higher_is_better=True)
        assert result is not None
        assert result["percent"] == 13

    def test_returns_none_when_previous_is_zero(self):
        assert compute_week_over_week_change(100, 0, higher_is_better=True) is None

    def test_returns_none_when_previous_is_none(self):
        assert compute_week_over_week_change(100, None, higher_is_better=True) is None

    def test_returns_none_when_no_change(self):
        assert compute_week_over_week_change(100, 100, higher_is_better=True) is None


# total_frames >= 20 and unresolved_pct > 0.30 => an active (not completed) recommendation
_ACTIVE_META = {
    "total_frames": 100,
    "unresolved_frames": 72,
    "unresolved_pct": 0.72,
    "threshold_pct": 0.30,
    "min_sample_frames": 20,
    "lookback_hours": 24,
}


class TestSourceMapsRecommendationForDigest(APIBaseTest):
    def _create_recommendation(
        self, *, meta: dict, computed: bool = True, dismissed: bool = False
    ) -> ErrorTrackingRecommendation:
        now = timezone.now()
        return ErrorTrackingRecommendation.objects.create(
            team=self.team,
            type="source_maps",
            meta=meta,
            computed_at=now if computed else None,
            dismissed_at=now if dismissed else None,
        )

    def test_returns_none_when_no_recommendation(self):
        assert get_source_maps_recommendation_for_team(self.team) is None

    def test_returns_none_when_not_yet_computed(self):
        self._create_recommendation(meta=_ACTIVE_META, computed=False)
        assert get_source_maps_recommendation_for_team(self.team) is None

    def test_returns_none_when_dismissed(self):
        self._create_recommendation(meta=_ACTIVE_META, dismissed=True)
        assert get_source_maps_recommendation_for_team(self.team) is None

    def test_returns_none_when_completed_below_threshold(self):
        self._create_recommendation(meta={**_ACTIVE_META, "unresolved_frames": 5, "unresolved_pct": 0.05})
        assert get_source_maps_recommendation_for_team(self.team) is None

    def test_returns_none_when_completed_too_few_frames(self):
        self._create_recommendation(meta={**_ACTIVE_META, "total_frames": 5})
        assert get_source_maps_recommendation_for_team(self.team) is None

    def test_returns_data_when_active(self):
        self._create_recommendation(meta=_ACTIVE_META)
        result = get_source_maps_recommendation_for_team(self.team)
        assert result is not None
        assert result["unresolved_percent"] == 72
        assert result["lookback_hours"] == 24
        assert result["wizard_command"] == "npx -y @posthog/wizard@latest upload-source-maps"
        assert result["docs_url"].startswith("https://posthog.com/docs/error-tracking/upload-source-maps")

    def test_only_returns_recommendation_for_the_given_team(self):
        other_team = Team.objects.create(organization=self.organization, name="Other")
        self._create_recommendation(meta=_ACTIVE_META)
        assert get_source_maps_recommendation_for_team(other_team) is None
