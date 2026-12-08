import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from posthog.schema import ChartDisplayType, EventsNode, TrendsFilter, TrendsQuery

from posthog.api.test.dashboards import DashboardAPI
from posthog.models import User
from posthog.models.instance_setting import set_instance_setting
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team import Team
from posthog.tasks.alerts.utils import send_notifications_for_breaches, send_notifications_for_disabled

from products.alerts.backend.models import AlertConfiguration, AlertSubscription


def _insight_stack_alert(
    *, team: Team, insight_id: int, created_by: User, subscribers: list[User]
) -> AlertConfiguration:
    # The insight API hands a new alert to the platform, which keeps its subscribers as destinations.
    # These tests cover the insight stack's own subscriptions, so the alert stays the insight stack's.
    alert = AlertConfiguration.objects.create(
        team=team,
        insight_id=insight_id,
        name="alert name",
        created_by=created_by,
        calculation_interval="daily",
        config={"type": "TrendsAlertConfig", "series_index": 0},
        condition={"type": "absolute_value"},
    )
    for user in subscribers:
        AlertSubscription.objects.create(alert_configuration=alert, user=user, created_by=created_by)
    return alert


@time_machine.travel("2024-06-02T08:55:00.000Z", tick=False)
class TestAlertSubscriptionOrgMembership(APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self) -> None:
        super().setUp()
        set_instance_setting("EMAIL_HOST", "fake_host")
        set_instance_setting("EMAIL_ENABLED", True)
        self.dashboard_api = DashboardAPI(self.client, self.team, self.assertEqual)

        query_dict = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            trendsFilter=TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
        ).model_dump()

        self.insight = self.dashboard_api.create_insight(data={"name": "insight", "query": query_dict})[1]
        self.other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")

        self.alert = {
            "id": str(
                _insight_stack_alert(
                    team=self.team,
                    insight_id=self.insight["id"],
                    created_by=self.user,
                    subscribers=[self.user, self.other_user],
                ).id
            )
        }

    def test_get_subscribed_users_emails_excludes_removed_members(self) -> None:
        alert = AlertConfiguration.objects.get(pk=self.alert["id"])

        emails = alert.get_subscribed_users_emails()
        assert sorted(emails) == sorted(["user1@posthog.com", "other@posthog.com"])

        OrganizationMembership.objects.filter(user=self.other_user, organization=self.organization).delete()

        emails = alert.get_subscribed_users_emails()
        assert sorted(emails) == ["user1@posthog.com"]

    def test_membership_deletion_removes_alert_subscriptions(self) -> None:
        alert = AlertConfiguration.objects.get(pk=self.alert["id"])
        assert AlertSubscription.objects.filter(alert_configuration=alert, user=self.other_user).exists()

        OrganizationMembership.objects.filter(user=self.other_user, organization=self.organization).delete()

        assert not AlertSubscription.objects.filter(alert_configuration=alert, user=self.other_user).exists()
        assert AlertSubscription.objects.filter(alert_configuration=alert, user=self.user).exists()

    @patch("posthog.tasks.alerts.utils.send_alert_email")
    def test_send_notifications_excludes_removed_members(self, mock_send_alert_email: MagicMock) -> None:
        alert = AlertConfiguration.objects.get(pk=self.alert["id"])

        OrganizationMembership.objects.filter(user=self.other_user, organization=self.organization).delete()

        send_notifications_for_breaches(alert, ["test breach"], idempotency_key="test-excludes-removed-members")

        mock_send_alert_email.assert_called_once()
        assert list(mock_send_alert_email.call_args.kwargs["recipients"]) == ["user1@posthog.com"]


@time_machine.travel("2024-06-02T08:55:00.000Z", tick=False)
class TestGetSubscribedUsersEmails(APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self) -> None:
        super().setUp()
        set_instance_setting("EMAIL_HOST", "fake_host")
        set_instance_setting("EMAIL_ENABLED", True)
        self.dashboard_api = DashboardAPI(self.client, self.team, self.assertEqual)

        query_dict = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            trendsFilter=TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
        ).model_dump()

        self.insight = self.dashboard_api.create_insight(data={"name": "insight", "query": query_dict})[1]

        self.alert = _insight_stack_alert(
            team=self.team, insight_id=self.insight["id"], created_by=self.user, subscribers=[self.user]
        )

    def test_filters_out_user_from_different_org_with_stale_subscription(self) -> None:
        other_org = Organization.objects.create(name="Other Org")
        outsider = User.objects.create_and_join(other_org, "outsider@other.com", "password")

        AlertSubscription.objects.create(alert_configuration=self.alert, user=outsider)

        emails = self.alert.get_subscribed_users_emails()
        assert sorted(emails) == ["user1@posthog.com"]

    def test_includes_user_who_is_in_multiple_orgs_including_alerts_org(self) -> None:
        other_org = Organization.objects.create(name="Other Org")
        multi_org_user = User.objects.create_and_join(self.organization, "multi@posthog.com", "password")
        OrganizationMembership.objects.create(user=multi_org_user, organization=other_org)

        AlertSubscription.objects.create(alert_configuration=self.alert, user=multi_org_user)

        emails = self.alert.get_subscribed_users_emails()
        assert sorted(emails) == ["multi@posthog.com", "user1@posthog.com"]

    def test_excludes_multi_org_user_removed_from_alerts_org(self) -> None:
        other_org = Organization.objects.create(name="Other Org")
        multi_org_user = User.objects.create_and_join(self.organization, "multi@posthog.com", "password")
        OrganizationMembership.objects.create(user=multi_org_user, organization=other_org)

        AlertSubscription.objects.create(alert_configuration=self.alert, user=multi_org_user)

        OrganizationMembership.objects.filter(user=multi_org_user, organization=self.organization).delete()

        emails = self.alert.get_subscribed_users_emails()
        assert sorted(emails) == ["user1@posthog.com"]

    def test_returns_empty_list_when_no_subscribers_are_org_members(self) -> None:
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).delete()

        emails = self.alert.get_subscribed_users_emails()
        assert emails == []


@time_machine.travel("2024-06-02T08:55:00.000Z", tick=False)
class TestAlertEmailNotifications(APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self) -> None:
        super().setUp()
        set_instance_setting("EMAIL_HOST", "fake_host")
        set_instance_setting("EMAIL_ENABLED", True)
        self.dashboard_api = DashboardAPI(self.client, self.team, self.assertEqual)

        query_dict = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            trendsFilter=TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
        ).model_dump()

        self.insight = self.dashboard_api.create_insight(data={"name": "insight", "query": query_dict})[1]

        self.alert = {
            "id": str(
                _insight_stack_alert(
                    team=self.team, insight_id=self.insight["id"], created_by=self.user, subscribers=[self.user]
                ).id
            )
        }

    @patch("posthog.tasks.alerts.utils.send_alert_email")
    def test_send_emails(self, mock_send_alert_email: MagicMock) -> None:
        alert = AlertConfiguration.objects.get(pk=self.alert["id"])
        send_notifications_for_breaches(
            alert, ["first anomaly description", "second anomaly description"], idempotency_key="test-send-emails"
        )

        mock_send_alert_email.assert_called_once()
        kwargs = mock_send_alert_email.call_args.kwargs
        assert list(kwargs["recipients"]) == ["user1@posthog.com"]
        assert kwargs["template_name"] == "alert_check_firing"
        assert kwargs["template_context"]["match_descriptions"] == [
            "first anomaly description",
            "second anomaly description",
        ]

    @patch("posthog.tasks.alerts.utils.send_alert_email")
    def test_send_disabled_email(self, mock_send_alert_email: MagicMock) -> None:
        alert = AlertConfiguration.objects.get(pk=self.alert["id"])

        send_notifications_for_disabled(alert, "Insight query is invalid", [self.user.email])

        mock_send_alert_email.assert_called_once()
        kwargs = mock_send_alert_email.call_args.kwargs
        assert kwargs["template_name"] == "alert_disabled"
        assert list(kwargs["recipients"]) == ["user1@posthog.com"]
        assert kwargs["template_context"]["alert_error"] == "Insight query is invalid"
