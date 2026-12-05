from datetime import UTC, datetime, timedelta

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from temporalio.exceptions import ApplicationError

from posthog.clickhouse.client.execute import KillSwitchLevel
from posthog.exceptions import ClickHouseAtCapacity
from posthog.models import OrganizationMembership, Team, User
from posthog.models.organization import Organization
from posthog.models.organization_notification_lock import OrganizationMemberNotificationLock
from posthog.redis import TEST_clear_clients, get_client
from posthog.test.project_access import enable_access_control
from posthog.token_bucket import BucketDecision, BucketUnavailable, TEST_reset_scripts

from products.access_control.backend.models.access_control import AccessControl
from products.web_analytics.backend.models import WebAnalyticsDigestSnapshot, WebAnalyticsVisit
from products.web_analytics.backend.temporal.weekly_digest.activities import (
    PACING_WAIT_SLICE_SECONDS,
    PARITY_MAX_TEAMS,
    ParityOutcome,
    SendPacer,
    _build_and_send_for_org,
    _check_parity,
    _get_org_batch_page,
    _parity_sample,
    _run_wa_digest_batch,
    _send_test_digest,
)
from products.web_analytics.backend.temporal.weekly_digest.types import (
    WA_DIGEST_EMAIL_UNAVAILABLE_TYPE,
    DigestBatchInput,
    DigestBatchResult,
    OrgBatchPageInput,
    OrgDigestCounts,
    WAWeeklyDigestInput,
)
from products.web_analytics.backend.weekly_digest import DIGEST_PROJECT_SETTING_KEY, CapacityRetryBudget
from products.web_analytics.backend.weekly_digest_batch import BatchDigestBuild, Ineligibility


def _make_team_digest(team, visitors=10):
    return {
        "team": team,
        "visitors": {"current": visitors, "previous": None, "change": None},
        "pageviews": {"current": 0, "previous": None, "change": None},
        "sessions": {"current": 0, "previous": None, "change": None},
        "bounce_rate": {"current": 0.0, "previous": None, "change": None},
        "avg_session_duration": {"current": "0s", "previous": "0s", "change": None},
        "top_pages": [],
        "top_sources": [],
        "goals": [],
        "dashboard_url": "https://example.com",
    }


class _DigestTestBase(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.is_email_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.is_email_available",
            return_value=True,
        )
        self.is_email_patcher.start()
        self.email_class_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.EmailMessage"
        )
        self.mock_email_class = self.email_class_patcher.start()
        self.mock_message = MagicMock()
        self.mock_email_class.return_value = self.mock_message
        # close_old_connections is needed when running in a thread pool, but it
        # tears down the test transaction's connection when called inline.
        self.close_conn_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.close_old_connections"
        )
        self.close_conn_patcher.start()

    def tearDown(self):
        self.close_conn_patcher.stop()
        self.is_email_patcher.stop()
        self.email_class_patcher.stop()
        super().tearDown()

    def _select_projects(self, *teams: Team, enabled: bool = True) -> None:
        self.user.partial_notification_settings = {DIGEST_PROJECT_SETTING_KEY: {str(t.id): enabled for t in teams}}
        self.user.save()

    def _visit(self, team: Team, user: User | None = None, days_ago: int = 0) -> None:
        WebAnalyticsVisit.objects.unscoped().create(
            team=team, user=user or self.user, visit_date=timezone.now().date() - timedelta(days=days_ago)
        )


class _OrgRunTestBase(_DigestTestBase):
    def setUp(self):
        super().setUp()
        self.visitors: dict[int, int] = {self.team.id: 10}
        self._visit(self.team)
        self.mock_build_digest = self._patch(
            "products.web_analytics.backend.weekly_digest.build_team_digest",
            side_effect=lambda team, **_kwargs: _make_team_digest(team, visitors=self.visitors.get(team.id, 0)),
        )
        self.mock_visitor_counts = self._patch(
            "products.web_analytics.backend.weekly_digest.get_visitor_counts",
            side_effect=lambda team_ids: {tid: v for tid, v in self.visitors.items() if tid in team_ids},
        )
        self._patch("products.web_analytics.backend.weekly_digest.get_goals_for_team", return_value=[])
        self._patch("products.web_analytics.backend.weekly_digest.time.sleep")

    def _patch(self, target: str, **kwargs) -> MagicMock:
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _sections(self) -> list[dict]:
        return self.mock_email_class.call_args.kwargs["template_context"]["project_sections"]

    def _built_team_ids(self) -> set[int]:
        return {call.args[0].id for call in self.mock_build_digest.call_args_list}


class TestBuildAndSendForOrg(_OrgRunTestBase):
    def _stored_selection(self) -> dict | None:
        self.user.refresh_from_db()
        return (self.user.partial_notification_settings or {}).get(DIGEST_PROJECT_SETTING_KEY)

    @parameterized.expand(
        [
            ("the_most_visited_project_beats_a_busier_one", 0, False, "visited"),
            ("equal_visits_fall_back_to_the_busiest_project", 1, False, "busiest"),
            ("a_project_the_org_locked_off_is_never_chosen", 1, True, "visited"),
        ]
    )
    def test_first_run_enrolls_one_project_and_sends(
        self, _name: str, busiest_visit_days: int, busiest_locked_off: bool, expected: str
    ):
        busiest = Team.objects.create(organization=self.organization, name="Busiest")
        self.visitors = {self.team.id: 10, busiest.id: 50}
        for days_ago in range(busiest_visit_days):
            self._visit(busiest, days_ago=days_ago)
        if busiest_locked_off:
            OrganizationMemberNotificationLock.objects.create(
                organization=self.organization,
                organization_membership=OrganizationMembership.objects.get(
                    user=self.user, organization=self.organization
                ),
                setting=DIGEST_PROJECT_SETTING_KEY,
                scope_id=str(busiest.id),
                locked_value=False,
            )
        selected, other = (self.team, busiest) if expected == "visited" else (busiest, self.team)

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.sent == 1
        kwargs = self.mock_email_class.call_args.kwargs
        assert kwargs["subject"] == f"Web analytics weekly digest for {self.organization.name}"
        assert "_test_" not in kwargs["campaign_key"]
        self.mock_message.add_user_recipient.assert_called_once_with(self.user)
        assert [s["team"].id for s in self._sections()] == [selected.id]
        assert kwargs["template_context"]["disabled_project_names"] == [other.name]
        assert self._stored_selection() == {str(selected.id): True}
        assert self._built_team_ids() == {selected.id}

    def test_ranking_leaves_out_test_accounts_the_project_filters(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        self.visitors = {self.team.id: 10, team_b.id: 50}
        team_b.test_account_filters = [
            {"key": "email", "type": "person", "value": "@example.com", "operator": "icontains"}
        ]
        team_b.test_account_filters_default_checked = True
        team_b.save()
        self._patch("products.web_analytics.backend.weekly_digest.get_filtered_visitor_count", return_value=3)

        _build_and_send_for_org(str(self.organization.id))

        assert self._stored_selection() == {str(self.team.id): True}
        assert self._built_team_ids() == {self.team.id}

    @parameterized.expand([("recap_on", True), ("recap_off", False)])
    def test_the_email_links_the_recap_only_for_recipients_who_can_open_it(self, _name: str, recap_on: bool):
        self._patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.posthoganalytics.feature_enabled",
            side_effect=lambda flag_key, **_kwargs: recap_on or flag_key != "web-analytics-recap",
        )

        _build_and_send_for_org(str(self.organization.id))

        assert self.mock_email_class.call_args.kwargs["template_context"]["recap_enabled"] is recap_on
        assert ("recap_url" in self._sections()[0]) is recap_on

    def test_org_level_opt_out_skips_without_querying(self):
        self.user.partial_notification_settings = {"web_analytics_weekly_digest": False}
        self.user.save()

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.skipped_optout == 1
        assert counts.skipped_reason is None
        self.mock_email_class.assert_not_called()
        self.mock_visitor_counts.assert_not_called()
        self.mock_build_digest.assert_not_called()

    def test_only_enabled_projects_are_built_and_sent(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        self._select_projects(self.team)

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.sent == 1
        assert [s["team"].id for s in self._sections()] == [self.team.id]
        assert self.mock_email_class.call_args.kwargs["template_context"]["disabled_project_names"] == [team_b.name]
        assert self._built_team_ids() == {self.team.id}

    def test_sections_sorted_by_visitors_descending(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        team_c = Team.objects.create(organization=self.organization, name="Team C")
        self.visitors = {self.team.id: 5, team_b.id: 100, team_c.id: 50}
        self._select_projects(self.team, team_b, team_c)

        _build_and_send_for_org(str(self.organization.id))

        assert [s["team"].id for s in self._sections()] == [team_b.id, team_c.id, self.team.id]

    def test_dry_run_counts_the_recipient_without_sending_or_enrolling(self):
        counts = _build_and_send_for_org(str(self.organization.id), dry_run=True)

        assert counts.sent == 1
        self.mock_email_class.assert_not_called()
        assert self._stored_selection() is None
        assert self._built_team_ids() == {self.team.id}

    def test_a_failed_send_is_counted(self):
        self.mock_message.send.side_effect = RuntimeError("smtp blew up")

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.failed == 1
        assert counts.sent == 0

    def test_a_user_in_two_orgs_gets_one_email_per_org(self):
        other_org = Organization.objects.create(name="Other org")
        other_team = Team.objects.create(organization=other_org, name="Other team")
        OrganizationMembership.objects.create(
            organization=other_org, user=self.user, level=OrganizationMembership.Level.MEMBER
        )
        self._visit(other_team)
        self.visitors = {self.team.id: 10, other_team.id: 20}

        _build_and_send_for_org(str(self.organization.id))
        _build_and_send_for_org(str(other_org.id))

        assert [
            call.kwargs["template_context"]["organization"].id for call in self.mock_email_class.call_args_list
        ] == [
            self.organization.id,
            other_org.id,
        ]
        assert self._stored_selection() == {str(self.team.id): True, str(other_team.id): True}

    def test_a_user_who_disabled_every_project_in_the_org_is_not_re_enrolled(self):
        self._select_projects(self.team, enabled=False)

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.skipped_no_data == 1
        self.mock_email_class.assert_not_called()
        self.mock_build_digest.assert_not_called()
        assert self._stored_selection() == {str(self.team.id): False}

    @parameterized.expand(
        [
            ("recent_visit", 90, False, False, True, 1),
            ("visit_past_the_lookback", 91, False, False, True, 0),
            ("visit_only_in_another_org", 0, True, False, True, 0),
            ("selected_project_without_a_visit", None, False, True, True, 1),
            ("no_visit_and_no_selection", None, False, False, True, 0),
            ("inactive_user_with_a_recent_visit", 0, False, False, False, 0),
        ]
    )
    def test_audience_is_selected_projects_or_recent_visitors(
        self, _name, visit_days_ago, visit_in_other_org, selected, is_active, expected_sent
    ):
        WebAnalyticsVisit.objects.unscoped().filter(user=self.user).delete()
        if visit_days_ago is not None:
            other_team = Team.objects.create(organization=Organization.objects.create(name="Other org"))
            self._visit(other_team if visit_in_other_org else self.team, days_ago=visit_days_ago)
        if selected:
            self._select_projects(self.team)
        self.user.is_active = is_active
        self.user.save()

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.sent == expected_sent
        assert counts.skipped_reason == (None if expected_sent else "no_targeted_memberships")

    def test_a_project_without_traffic_skips_the_runners(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        self.visitors = {self.team.id: 10}
        self._select_projects(self.team, team_b)

        _build_and_send_for_org(str(self.organization.id))

        assert self._built_team_ids() == {self.team.id}
        quiet_section = next(s for s in self._sections() if s["team"].id == team_b.id)
        assert quiet_section["visitors"] == {"current": 0, "previous": None, "change": None}
        assert quiet_section["top_pages"] == []

    @parameterized.expand(
        [
            ("capacity_within_budget", ClickHouseAtCapacity(), 600, False),
            ("capacity_past_budget", ClickHouseAtCapacity(), 0, True),
            ("other_error_is_not_retried", TimeoutError("Query timed out"), 600, True),
        ]
    )
    def test_a_failing_team_is_retried_within_the_budget_or_left_out_and_disclosed(
        self, _name: str, error: Exception, budget_seconds: float, expect_left_out: bool
    ):
        flaky_team = Team.objects.create(organization=self.organization, name="Flaky team")
        self.visitors = {self.team.id: 10, flaky_team.id: 5}
        self._select_projects(self.team, flaky_team)
        attempts: list[int] = []

        def build(team, **_kwargs):
            if team.id == flaky_team.id and not attempts:
                attempts.append(team.id)
                raise error
            return _make_team_digest(team, visitors=self.visitors[team.id])

        self.mock_build_digest.side_effect = build
        counts = _build_and_send_for_org(
            str(self.organization.id), retry_budget=CapacityRetryBudget(seconds_left=budget_seconds)
        )

        assert counts.sent == 1
        assert counts.teams_failed == int(expect_left_out)
        assert counts.team_count == 2 - int(expect_left_out)
        context = self.mock_email_class.call_args.kwargs["template_context"]
        expected_sections = [self.team.id] if expect_left_out else [self.team.id, flaky_team.id]
        assert [s["team"].id for s in context["project_sections"]] == expected_sections
        assert context["unavailable_project_names"] == (["Flaky team"] if expect_left_out else [])

    def test_a_failed_visitor_count_still_builds_and_sends_selected_projects(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        self._select_projects(self.team, team_b)
        self.mock_visitor_counts.side_effect = TimeoutError("Query timed out")

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.sent == 1
        assert self._built_team_ids() == {self.team.id, team_b.id}

    def test_a_failed_visitor_count_skips_members_who_have_no_project_yet(self):
        self.mock_visitor_counts.side_effect = TimeoutError("Query timed out")

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.skipped_no_data == 1
        self.mock_build_digest.assert_not_called()
        assert self._stored_selection() is None

    def test_a_project_whose_section_fails_is_not_enrolled(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        self.visitors = {self.team.id: 10, team_b.id: 50}
        for days_ago in range(2):
            self._visit(team_b, days_ago=days_ago)
        other = User.objects.create_and_join(self.organization, "other@example.com", "testtest")
        other.partial_notification_settings = {DIGEST_PROJECT_SETTING_KEY: {str(self.team.id): True}}
        other.save()

        def build(team, **_kwargs):
            if team.id == team_b.id:
                raise TimeoutError("Query timed out")
            return _make_team_digest(team, visitors=self.visitors[team.id])

        self.mock_build_digest.side_effect = build
        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.sent == 1
        self.mock_message.add_user_recipient.assert_called_once_with(other)
        assert self._stored_selection() is None

    @parameterized.expand(
        [
            ("opted_out_during_the_build", "build", lambda test: test._select_projects(test.team, enabled=False)),
            (
                "left_the_org_during_the_build",
                "build",
                lambda test: OrganizationMembership.objects.filter(user=test.user).delete(),
            ),
            (
                "left_the_org_while_waiting_for_the_pace",
                "pacing",
                lambda test: OrganizationMembership.objects.filter(user=test.user).delete(),
            ),
        ]
    )
    def test_a_change_made_before_sending_is_honored(self, _name: str, during: str, change) -> None:
        self._select_projects(self.team)

        def build(team, **_kwargs):
            if during == "build":
                change(self)
            return _make_team_digest(team)

        self.mock_build_digest.side_effect = build
        pacer = MagicMock(spec=SendPacer)
        pacer.wait.side_effect = lambda: change(self) if during == "pacing" else None
        counts = _build_and_send_for_org(str(self.organization.id), pacer=pacer)

        assert counts.sent == 0
        self.mock_email_class.assert_not_called()

    @pytest.mark.ee
    def test_a_member_denied_web_analytics_on_a_project_does_not_get_it(self):
        enable_access_control(self.organization)
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()
        AccessControl.objects.create(
            team=self.team, resource="web_analytics", access_level="none", organization_member=membership
        )
        self._select_projects(self.team)

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.sent == 0
        self.mock_build_digest.assert_not_called()
        self.mock_email_class.assert_not_called()

    def test_raises_when_no_team_section_can_be_built(self):
        self.mock_build_digest.side_effect = TimeoutError("Query timed out")

        with self.assertRaises(RuntimeError):
            _build_and_send_for_org(str(self.organization.id))

        self.mock_email_class.assert_not_called()


class TestSendTestDigestSingleTeamMode(_DigestTestBase):
    def setUp(self):
        super().setUp()
        self.build_digest_patcher = patch(
            "products.web_analytics.backend.weekly_digest.build_team_digest",
            side_effect=lambda team, **_kwargs: _make_team_digest(team),
        )
        self.build_digest_patcher.start()

    def tearDown(self):
        self.build_digest_patcher.stop()
        super().tearDown()

    def test_sends_to_user_with_team_access(self):
        _send_test_digest(email=self.user.email, team_id=self.team.id)
        self.mock_email_class.assert_called_once()
        self.mock_message.add_user_recipient.assert_called_once_with(self.user)

    def test_raises_when_team_not_found(self):
        with self.assertRaises(ValueError) as cm:
            _send_test_digest(email=self.user.email, team_id=999_999)
        assert "Team 999999 not found" in str(cm.exception)
        self.mock_email_class.assert_not_called()

    def test_raises_when_email_has_no_user(self):
        with self.assertRaises(ValueError) as cm:
            _send_test_digest(email="nobody@example.com", team_id=self.team.id)
        assert "No active user found with email nobody@example.com" in str(cm.exception)
        self.mock_email_class.assert_not_called()

    def test_raises_when_user_not_in_teams_org(self):
        other_org = Organization.objects.create(name="Other org")
        other_team = Team.objects.create(organization=other_org, name="Other team")
        with self.assertRaises(PermissionError) as cm:
            _send_test_digest(email=self.user.email, team_id=other_team.id)
        assert "is not a member of the organization that owns team" in str(cm.exception)
        self.mock_email_class.assert_not_called()

    def test_raises_when_user_inactive(self):
        self.user.is_active = False
        self.user.save()
        with self.assertRaises(ValueError):
            _send_test_digest(email=self.user.email, team_id=self.team.id)
        self.mock_email_class.assert_not_called()

    def test_email_lookup_is_case_insensitive(self):
        _send_test_digest(email=self.user.email.upper(), team_id=self.team.id)
        self.mock_email_class.assert_called_once()
        self.mock_message.add_user_recipient.assert_called_once_with(self.user)

    def test_sends_despite_an_org_level_opt_out(self):
        self.user.partial_notification_settings = {"web_analytics_weekly_digest": False}
        self.user.save()

        _send_test_digest(email=self.user.email, team_id=self.team.id)

        assert "_test_" in self.mock_email_class.call_args.kwargs["campaign_key"]

    def test_propagates_send_errors(self):
        self.mock_message.send.side_effect = RuntimeError("smtp blew up")

        with self.assertRaises(RuntimeError) as cm:
            _send_test_digest(email=self.user.email, team_id=self.team.id)

        assert "smtp blew up" in str(cm.exception)


class TestSendTestDigestFullUserMode(_DigestTestBase):
    def setUp(self):
        super().setUp()
        self.build_digest_patcher = patch(
            "products.web_analytics.backend.weekly_digest.build_team_digest",
            side_effect=lambda team, **_kwargs: _make_team_digest(team),
        )
        self.build_digest_patcher.start()

    def tearDown(self):
        self.build_digest_patcher.stop()
        super().tearDown()

    def test_sends_one_email_per_org(self):
        other_org = Organization.objects.create(name="Other org")
        Team.objects.create(organization=other_org, name="Other team")
        OrganizationMembership.objects.create(
            organization=other_org,
            user=self.user,
            level=OrganizationMembership.Level.MEMBER,
        )

        _send_test_digest(email=self.user.email)

        assert self.mock_email_class.call_count == 2
        org_names = {
            call.kwargs["template_context"]["organization"].name for call in self.mock_email_class.call_args_list
        }
        assert org_names == {self.organization.name, "Other org"}

    def test_includes_all_teams_in_an_org_despite_per_team_opt_outs(self):
        Team.objects.create(organization=self.organization, name="Team B")
        self._select_projects(self.team)
        _send_test_digest(email=self.user.email)
        self.mock_email_class.assert_called_once()
        sections = self.mock_email_class.call_args.kwargs["template_context"]["project_sections"]
        assert len(sections) == 2

    def test_raises_when_user_has_no_memberships(self):
        self.organization_membership.delete()
        with self.assertRaises(ValueError) as cm:
            _send_test_digest(email=self.user.email)
        assert "has no organization memberships" in str(cm.exception)
        self.mock_email_class.assert_not_called()

    def test_raises_when_email_has_no_user(self):
        with self.assertRaises(ValueError):
            _send_test_digest(email="nobody@example.com")
        self.mock_email_class.assert_not_called()


class TestGetOrgBatchPage(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.kill_switch_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.get_kill_switch_level",
        )
        self.mock_kill_switch = self.kill_switch_patcher.start()
        self.mock_kill_switch.return_value = KillSwitchLevel.OFF
        self.email_available_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.is_email_available",
            return_value=True,
        )
        self.mock_email_available = self.email_available_patcher.start()
        self.close_conn_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.close_old_connections"
        )
        self.close_conn_patcher.start()

    def tearDown(self):
        self.close_conn_patcher.stop()
        self.email_available_patcher.stop()
        self.kill_switch_patcher.stop()
        super().tearDown()

    def test_returns_empty_list_when_kill_switch_active(self):
        self.mock_kill_switch.return_value = KillSwitchLevel.LIGHT
        page = _get_org_batch_page(OrgBatchPageInput(workflow_input=WAWeeklyDigestInput()))
        assert page.batches == []
        assert page.cursor is None

    def test_raises_when_email_unavailable(self):
        self.mock_email_available.return_value = False
        with self.assertRaises(ApplicationError) as ctx:
            _get_org_batch_page(OrgBatchPageInput(workflow_input=WAWeeklyDigestInput()))
        assert ctx.exception.type == WA_DIGEST_EMAIL_UNAVAILABLE_TYPE
        assert ctx.exception.non_retryable is True

    @parameterized.expand([("real_run", False), ("dry_run", True)])
    def test_the_first_page_deletes_expired_snapshots_except_on_a_dry_run(self, _name: str, dry_run: bool):
        expired = datetime(2020, 1, 8, tzinfo=UTC)
        WebAnalyticsDigestSnapshot.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            period_start=expired - timedelta(days=7),
            period_end=expired,
            anchor=expired,
            overview={},
            top_pages={},
            top_sources={},
        )

        _get_org_batch_page(OrgBatchPageInput(workflow_input=WAWeeklyDigestInput(dry_run=dry_run)))

        assert WebAnalyticsDigestSnapshot.objects.for_team(self.team.pk).exists() is dry_run

    def test_kill_switch_short_circuits_before_email_check(self):
        self.mock_kill_switch.return_value = KillSwitchLevel.LIGHT
        self.mock_email_available.return_value = False
        page = _get_org_batch_page(OrgBatchPageInput(workflow_input=WAWeeklyDigestInput()))
        assert page.batches == []
        assert page.cursor is None

    def test_keyset_pagination_returns_first_middle_and_final_pages(self):
        for i in range(4):
            Organization.objects.create(name=f"Org {i}")
        # Expected ids come from the database rather than just the orgs created above:
        # committed strays from earlier suites can survive in CI's shared --reuse-db
        # database, and pagination pages over whatever exists.
        expected_ids = sorted(str(oid) for oid in Organization.objects.values_list("id", flat=True))

        first_page = _get_org_batch_page(
            OrgBatchPageInput(
                workflow_input=WAWeeklyDigestInput(active_since_days=None, batch_size=2),
                page_size=2,
            )
        )
        assert [oid for batch in first_page.batches for oid in batch] == expected_ids[:2]
        assert first_page.cursor == expected_ids[1]

        final_ids: list[str] = []
        cursor: str | None = first_page.cursor
        while cursor is not None:
            page = _get_org_batch_page(
                OrgBatchPageInput(
                    workflow_input=WAWeeklyDigestInput(active_since_days=None, batch_size=2),
                    cursor=cursor,
                    page_size=2,
                )
            )
            final_ids.extend(oid for batch in page.batches for oid in batch)
            cursor = page.cursor

        assert expected_ids[:2] + final_ids == expected_ids

    def test_active_since_filter_excludes_orgs_with_only_dormant_members(self):
        self.user.last_login = timezone.now()
        self.user.save()

        dormant_org = Organization.objects.create(name="Dormant org")
        dormant_user = User.objects.create_user(email="dormant@example.com", password="x", first_name="Dormant")
        dormant_user.last_login = timezone.now() - timedelta(days=200)
        dormant_user.save()
        OrganizationMembership.objects.create(
            organization=dormant_org,
            user=dormant_user,
            level=OrganizationMembership.Level.MEMBER,
        )

        page = _get_org_batch_page(OrgBatchPageInput(workflow_input=WAWeeklyDigestInput(active_since_days=30)))
        all_org_ids = {oid for batch in page.batches for oid in batch}
        assert str(self.organization.id) in all_org_ids
        assert str(dormant_org.id) not in all_org_ids

    def test_admin_org_ids_override_pages_by_index_and_bypasses_filters(self):
        override = ["1111", "2222", "3333"]
        first_page = _get_org_batch_page(
            OrgBatchPageInput(
                workflow_input=WAWeeklyDigestInput(org_ids=override, batch_size=2, active_since_days=1),
                page_size=2,
            )
        )
        assert [oid for batch in first_page.batches for oid in batch] == ["1111", "2222"]
        assert first_page.cursor == "2"

        second_page = _get_org_batch_page(
            OrgBatchPageInput(
                workflow_input=WAWeeklyDigestInput(org_ids=override, batch_size=2, active_since_days=1),
                cursor=first_page.cursor,
                page_size=2,
            )
        )
        assert [oid for batch in second_page.batches for oid in batch] == ["3333"]
        assert second_page.cursor is None

    @parameterized.expand([("runner_path", False, [2, 2, 1]), ("fast_path", True, [5])])
    def test_the_fast_path_uses_its_own_batch_size(self, _name: str, use_batch_path: bool, expected: list[int]):
        page = _get_org_batch_page(
            OrgBatchPageInput(
                workflow_input=WAWeeklyDigestInput(
                    org_ids=["1", "2", "3", "4", "5"],
                    batch_size=2,
                    fast_path_batch_size=200,
                    use_batch_path=use_batch_path,
                )
            )
        )
        assert [len(batch) for batch in page.batches] == expected


class TestRunWaDigestBatch(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.close_conn_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.close_old_connections"
        )
        self.close_conn_patcher.start()

    def tearDown(self):
        self.close_conn_patcher.stop()
        super().tearDown()

    def test_aggregates_per_org_results(self):
        results_by_org = {
            "1": OrgDigestCounts(
                sent=2,
                skipped_optout=1,
                team_count=3,
                build_duration=0.4,
                send_duration=0.2,
            ),
            "2": OrgDigestCounts(
                skipped_no_data=5,
                failed=1,
                team_count=1,
                build_duration=0.1,
                send_duration=0.05,
            ),
            "3": OrgDigestCounts(skipped_reason="no_teams"),
        }

        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities._build_and_send_for_org",
            side_effect=lambda org_id, **_kwargs: results_by_org[org_id],
        ):
            totals = _run_wa_digest_batch(DigestBatchInput(org_ids=["1", "2", "3"]))

        assert totals.batch_size == 3
        assert totals.orgs_processed == 2
        assert totals.orgs_skipped == 1
        assert totals.orgs_failed == 0
        assert totals.emails_sent == 2
        assert totals.emails_skipped_optout == 1
        assert totals.emails_skipped_no_data == 5
        assert totals.emails_failed == 1

    def test_isolates_per_org_failures(self):
        def fake_build_and_send(org_id, **_kwargs):
            if org_id == "2":
                raise RuntimeError("clickhouse exploded for org 2")
            return OrgDigestCounts(sent=1, team_count=1)

        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities._build_and_send_for_org",
            side_effect=fake_build_and_send,
        ):
            totals = _run_wa_digest_batch(DigestBatchInput(org_ids=["1", "2", "3"]))

        assert totals.orgs_processed == 2
        assert totals.orgs_failed == 1
        assert totals.emails_sent == 2

    def test_failure_rate_excludes_skipped_orgs(self):
        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities._build_and_send_for_org",
            side_effect=lambda org_id, **_kwargs: OrgDigestCounts(skipped_reason="no_teams"),
        ):
            totals = _run_wa_digest_batch(DigestBatchInput(org_ids=["1", "2", "3"]))

        assert totals.orgs_skipped == 3
        assert totals.orgs_failed == 0
        assert totals.failure_rate == 0.0

    @parameterized.expand(
        [
            ("all_skipped", {"batch_size": 100, "orgs_skipped": 100}, 0.0),
            ("all_failed", {"batch_size": 10, "orgs_failed": 10}, 1.0),
            ("mixed_skip_and_fail", {"batch_size": 100, "orgs_skipped": 90, "orgs_failed": 10}, 1.0),
            (
                "mixed_processed_and_failed",
                {"batch_size": 10, "orgs_processed": 8, "orgs_failed": 2},
                0.2,
            ),
            (
                "skipped_does_not_dilute",
                {"batch_size": 100, "orgs_processed": 1, "orgs_skipped": 98, "orgs_failed": 1},
                0.5,
            ),
            ("empty", {}, 0.0),
        ]
    )
    def test_failure_rate_denominator_excludes_skipped(self, _name, fields, expected):
        result = DigestBatchResult(**fields)
        assert result.failure_rate == expected

    def test_aggregates_email_attribution_via_real_build_and_send(self):
        opted_out = User.objects.create_user(email="opted-out@example.com", password="x", first_name="Out")
        opted_out.partial_notification_settings = {"web_analytics_weekly_digest": False}
        opted_out.save()
        OrganizationMembership.objects.create(
            organization=self.organization,
            user=opted_out,
            level=OrganizationMembership.Level.MEMBER,
        )

        for user in (self.user, opted_out):
            WebAnalyticsVisit.objects.unscoped().create(team=self.team, user=user, visit_date=timezone.now().date())

        with (
            patch(
                "products.web_analytics.backend.weekly_digest.build_team_digest",
                side_effect=lambda team, **_kwargs: _make_team_digest(team),
            ),
            patch(
                "products.web_analytics.backend.weekly_digest.get_visitor_counts",
                return_value={self.team.id: 10},
            ),
            patch("products.web_analytics.backend.temporal.weekly_digest.activities.EmailMessage") as mock_email_class,
        ):
            mock_email_class.return_value = MagicMock()
            totals = _run_wa_digest_batch(DigestBatchInput(org_ids=[str(self.organization.id)]))

        assert totals.orgs_processed == 1
        assert totals.emails_sent == 1
        assert totals.emails_skipped_optout == 1
        assert totals.teams_runner == 1


class TestRunWaDigestBatchFast(_OrgRunTestBase):
    def setUp(self):
        super().setUp()
        self.ineligible = Team.objects.create(organization=self.organization, name="Large project")
        self.quiet = Team.objects.create(organization=self.organization, name="Quiet project")
        self.visitors = {self.team.id: 10, self.ineligible.id: 50}
        self._select_projects(self.team, self.ineligible, self.quiet)
        self.batch_result = BatchDigestBuild(
            digests={self.team.id: _make_team_digest(self.team, visitors=10)}, fallback_teams=[], failed_teams=[]
        )
        self._patch(
            "products.web_analytics.backend.weekly_digest_batch.batch_eligibility",
            side_effect=lambda team: None if team.id == self.team.id else Ineligibility.ABOVE_VOLUME_FLOOR,
        )
        self.mock_batched = self._patch(
            "products.web_analytics.backend.weekly_digest_batch.build_team_digests_batched",
            side_effect=lambda teams, retry_budget: self.batch_result,
        )

    def _run(self, org_ids: list[str] | None = None, emails_per_hour: int | None = None) -> DigestBatchResult:
        return _run_wa_digest_batch(
            DigestBatchInput(
                org_ids=org_ids or [str(self.organization.id)],
                use_batch_path=True,
                parity_sample_rate=0,
                emails_per_hour=emails_per_hour,
            )
        )

    def test_each_project_takes_its_path_and_the_recipient_gets_every_section(self):
        totals = self._run()

        assert {t.id for t in self.mock_batched.call_args.args[0]} == {self.team.id}
        assert isinstance(self.mock_batched.call_args.kwargs["retry_budget"], CapacityRetryBudget)
        assert self._built_team_ids() == {self.ineligible.id}
        assert {s["team"].id for s in self._sections()} == {self.team.id, self.ineligible.id, self.quiet.id}
        assert (totals.teams_fast_path, totals.teams_runner, totals.teams_zero_traffic) == (1, 1, 1)
        assert (totals.orgs_processed, totals.emails_sent) == (1, 1)

    def test_a_project_the_batch_gives_back_is_built_by_the_runners(self):
        self.batch_result = BatchDigestBuild(digests={}, fallback_teams=[self.team], failed_teams=[])

        totals = self._run()

        assert self._built_team_ids() == {self.team.id, self.ineligible.id}
        assert self.team.id in {s["team"].id for s in self._sections()}
        assert (totals.teams_fallback, totals.teams_runner, totals.teams_failed) == (1, 2, 0)

    def test_a_project_whose_eligibility_check_fails_is_built_by_the_runners(self):
        def eligibility(team):
            if team.id == self.ineligible.id:
                raise ValueError("invalid stored modifier")
            return None

        self._patch("products.web_analytics.backend.weekly_digest_batch.batch_eligibility", side_effect=eligibility)

        totals = self._run()

        assert self._built_team_ids() == {self.ineligible.id}
        assert {s["team"].id for s in self._sections()} == {self.team.id, self.ineligible.id, self.quiet.id}
        assert (totals.orgs_failed, totals.emails_sent) == (0, 1)

    def test_a_failed_visitor_count_still_builds_and_sends_selected_projects(self):
        self.mock_visitor_counts.side_effect = TimeoutError("Query timed out")

        totals = self._run()

        assert self._built_team_ids() == {self.ineligible.id, self.quiet.id}
        assert {s["team"].id for s in self._sections()} == {self.team.id, self.ineligible.id, self.quiet.id}
        assert (totals.orgs_failed, totals.emails_sent, totals.teams_zero_traffic) == (0, 1, 0)

    def test_one_failing_org_does_not_stop_the_others(self):
        totals = self._run([str(self.organization.id), "not-a-uuid"])

        assert (totals.orgs_failed, totals.orgs_processed, totals.emails_sent) == (1, 1, 1)

    @parameterized.expand([("runner_build_fails", "ineligible"), ("batch_build_fails", "team")])
    def test_an_org_with_no_section_built_is_counted_failed(self, _name: str, only_team: str):
        self._select_projects(getattr(self, only_team))
        self.mock_build_digest.side_effect = TimeoutError("Query timed out")
        self.batch_result = BatchDigestBuild(digests={}, fallback_teams=[], failed_teams=[self.team])

        totals = self._run()

        assert (totals.orgs_failed, totals.emails_sent) == (1, 0)
        self.mock_email_class.assert_not_called()

    def test_a_failing_runner_build_still_sends_the_batched_sections(self):
        self._select_projects(self.team, self.ineligible)
        self.mock_build_digest.side_effect = TimeoutError("Query timed out")

        totals = self._run()

        assert {s["team"].id for s in self._sections()} == {self.team.id}
        assert (totals.orgs_failed, totals.emails_sent) == (0, 1)

    def test_sends_wait_for_the_pace_instead_of_going_out_unpaced(self):
        second = User.objects.create_and_join(self.organization, "second@example.com", "x")
        second.partial_notification_settings = self.user.partial_notification_settings
        second.save()
        get_client().flushall()
        self.enterContext(patch("products.web_analytics.backend.temporal.weekly_digest.activities.EMAIL_BURST", 1))

        with (
            time_machine.travel("2025-01-29T10:00:00Z", tick=False) as traveller,
            patch(
                "products.web_analytics.backend.temporal.weekly_digest.activities.time.sleep",
                side_effect=lambda seconds: traveller.shift(seconds),
            ) as sleep,
        ):
            totals = self._run(emails_per_hour=1)

        assert totals.emails_sent == 2
        assert sum(call.args[0] for call in sleep.call_args_list) == 3600

    def test_visitors_are_counted_once_for_the_whole_batch(self):
        other_org = Organization.objects.create(name="Other org")
        other_team = Team.objects.create(organization=other_org, name="Other team")
        OrganizationMembership.objects.create(
            organization=other_org, user=self.user, level=OrganizationMembership.Level.MEMBER
        )
        settings = self.user.partial_notification_settings
        assert settings is not None
        settings[DIGEST_PROJECT_SETTING_KEY][str(other_team.id)] = True
        self.user.save()

        totals = self._run([str(self.organization.id), str(other_org.id)])

        assert self.mock_visitor_counts.call_count == 1
        assert totals.emails_sent == 2


class TestParityCheck(APIBaseTest):
    def _fast_digest(self, **changes) -> dict:
        return {
            **_make_team_digest(self.team, visitors=10),
            "date_from": "2025-01-22",
            "date_to": "2025-01-28",
            "top_pages": [{"host": "", "path": "/", "visitors": 3, "change": None}],
            **changes,
        }

    def _check(self, runner_digest: dict) -> ParityOutcome:
        overview = {key: value for key, value in runner_digest.items() if key not in ("top_pages", "top_sources")}
        with (
            patch("products.web_analytics.backend.weekly_digest.get_overview_for_team", return_value=overview),
            patch(
                "products.web_analytics.backend.weekly_digest.get_top_pages", return_value=runner_digest["top_pages"]
            ),
            patch(
                "products.web_analytics.backend.weekly_digest.get_top_sources",
                return_value=runner_digest["top_sources"],
            ),
        ):
            return _check_parity(self.team, self._fast_digest())

    @parameterized.expand(
        [
            ("equal", {}, ParityOutcome.MATCHED),
            (
                "page_count_differs",
                {"top_pages": [{"host": "", "path": "/", "visitors": 4, "change": None}]},
                ParityOutcome.MISMATCHED,
            ),
            ("period_moved_between_builds", {"date_to": "2025-01-29"}, ParityOutcome.SKIPPED),
        ]
    )
    def test_compares_the_fast_path_with_the_runners(self, _name: str, runner_changes: dict, expected: str):
        assert self._check(self._fast_digest(**runner_changes)) == expected

    def test_a_mismatch_logs_field_names_and_no_values(self):
        with patch("products.web_analytics.backend.temporal.weekly_digest.activities.logger") as log:
            self._check(self._fast_digest(top_pages=[{"host": "", "path": "/secret-token", "visitors": 4}]))

        log.warning.assert_called_once_with(
            "wa digest parity mismatch", team_id=self.team.pk, mismatched_fields=["top_pages"]
        )

    def test_a_failing_runner_is_an_error_not_a_failure(self):
        with patch(
            "products.web_analytics.backend.weekly_digest.get_overview_for_team",
            side_effect=TimeoutError("Query timed out"),
        ):
            assert _check_parity(self.team, self._fast_digest()) == ParityOutcome.ERROR

    def test_the_sample_is_stable_within_a_week_and_capped(self):
        team_ids = range(1, 501)

        first = _parity_sample(team_ids, 0.5, "2025-04")

        assert first == _parity_sample(team_ids, 0.5, "2025-04")
        assert first != _parity_sample(team_ids, 0.5, "2025-05")
        assert len(first) == PARITY_MAX_TEAMS
        assert _parity_sample(team_ids, 0, "2025-04") == []


class TestSendPacer(SimpleTestCase):
    def setUp(self):
        super().setUp()
        TEST_clear_clients()
        TEST_reset_scripts()
        get_client().flushall()
        self.addCleanup(TEST_clear_clients)
        self.addCleanup(TEST_reset_scripts)
        self.enterContext(patch("products.web_analytics.backend.temporal.weekly_digest.activities.EMAIL_BURST", 1))

    @parameterized.expand([("short_wait", 3600, [1]), ("long_wait_in_slices", 1, [60] * 60)])
    def test_a_denied_send_waits_for_the_next_token(self, _name: str, per_hour: int, expected_sleeps: list[int]):
        with time_machine.travel("2025-01-29T10:00:00Z", tick=False) as traveller:
            pacer = SendPacer(per_hour=per_hour)
            with patch(
                "products.web_analytics.backend.temporal.weekly_digest.activities.time.sleep",
                side_effect=lambda seconds: traveller.shift(seconds),
            ) as sleep:
                pacer.wait()
                pacer.wait()

        assert [call.args[0] for call in sleep.call_args_list] == expected_sleeps

    def test_an_unavailable_bucket_waits_instead_of_sending_unpaced(self):
        granted = BucketDecision(allowed=True, remaining=10, limit=500, retry_after=0, reset=1)
        with (
            patch(
                "products.web_analytics.backend.temporal.weekly_digest.activities.consume",
                side_effect=[BucketUnavailable(error="connection refused"), granted],
            ) as consume,
            patch("products.web_analytics.backend.temporal.weekly_digest.activities.time.sleep") as sleep,
        ):
            SendPacer(per_hour=3600).wait()

        assert consume.call_count == 2
        sleep.assert_called_once_with(PACING_WAIT_SLICE_SECONDS)
