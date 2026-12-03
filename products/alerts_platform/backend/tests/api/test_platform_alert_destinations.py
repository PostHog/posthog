from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import Integration
from posthog.models.integration.auth_types import ANY
from posthog.models.scoping import team_scope

from products.access_control.backend.facade.testing import (
    add_role_member,
    create_access_control,
    create_role,
    remove_role_member,
)
from products.alerts_platform.backend.delivery import subscribers
from products.alerts_platform.backend.facade import testing as platform_testing
from products.alerts_platform.backend.facade.api import (
    create_alert_destinations,
    create_configuration,
    list_alert_destinations,
)
from products.alerts_platform.backend.facade.contracts import (
    AlertDestinationData,
    AlertEventKind,
    DestinationType,
    Grouping,
    NewAlertDestination,
    PlatformAlertConfigurationEdit,
    SourceKind,
)
from products.alerts_platform.backend.facade.delivery import delivery_test_destination_ids
from products.alerts_platform.backend.models import PlatformAlertConfiguration
from products.alerts_platform.backend.presentation.views.platform_alert_destinations import (
    PlatformAlertCreateDestinationSerializer,
)
from products.cdp.backend.facade.models import HogFunction

_ROUTING_KEY = "0123456789abcdef0123456789abcdef"


class TestPlatformAlertDestinations(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True))
        self.enterContext(patch("posthoganalytics.feature_enabled", return_value=True))
        # Metrics is a kind the platform creates natively, with `AlertDestination` rows from the start.
        with team_scope(self.team.id):
            self.configuration_id = create_configuration(
                team_id=self.team.id,
                source_kind=SourceKind.METRICS,
                edit=PlatformAlertConfigurationEdit(
                    name="Consumer lag",
                    enabled=True,
                    source_config={"query": "sum(lag)", "condition": {"operator": "gt", "threshold": 1000}},
                    grouping=Grouping(),
                    schedule_restriction=None,
                    evaluation_periods=1,
                    datapoints_to_alarm=1,
                    cooldown_minutes=0,
                ),
                created_by_id=self.user.id,
            ).id
        self.url = f"/api/projects/{self.team.id}/platform_alerts/{self.configuration_id}/destinations/"

    def test_destinations_are_alert_destination_rows_that_go_with_the_alert(self) -> None:
        workspace = Integration.objects.create(team=self.team, kind="slack", config={}, sensitive_config={})
        slack = self.client.post(
            self.url,
            {
                "type": "slack",
                "slack_workspace_id": workspace.id,
                "slack_channel_id": "C123",
                "webhook_url": "https://example.com/hooks/secret-token",
            },
            format="json",
        )
        with self.captureOnCommitCallbacks(execute=True):
            pagerduty = self.client.post(
                self.url, {"type": "pagerduty", "pagerduty_routing_key": _ROUTING_KEY}, format="json"
            )

        assert slack.status_code == pagerduty.status_code == status.HTTP_201_CREATED, (slack.json(), pagerduty.json())
        assert (slack.json()["event_kinds"], pagerduty.json()["event_kinds"]) == (
            ["firing", "resolved", "errored", "broken"],
            ["firing", "resolved"],
        )
        listed = self.client.get(self.url).json()
        assert [d["id"] for d in listed] == [slack.json()["id"], pagerduty.json()["id"]]
        assert listed[1]["pagerduty_routing_key"] == "••••cdef"
        with team_scope(self.team.id):
            stored = list_alert_destinations(team_id=self.team.id, configuration_id=self.configuration_id)
        assert [sorted(d.data) for d in stored] == [
            ["slack_channel_id", "slack_workspace_id", "type"],
            ["pagerduty_region", "pagerduty_routing_key", "pagerduty_severity", "type"],
        ]

        removed = self.client.post(f"{self.url}delete/", {"destination_ids": [slack.json()["id"]]}, format="json")
        assert removed.status_code == status.HTTP_204_NO_CONTENT
        assert [d["type"] for d in self.client.get(self.url).json()] == ["pagerduty"]
        logged = ActivityLog.objects.filter(
            team_id=self.team.id,
            scope="PlatformAlertConfiguration",
            item_id=str(self.configuration_id),
            detail__changes__contains=[{"field": "destinations"}],
        ).order_by("created_at")
        assert [
            (
                row.user_id,
                [(change["action"], change["before"] or change["after"]) for change in (row.detail or {})["changes"]],
            )
            for row in logged
        ] == [
            (self.user.id, [("created", {"id": slack.json()["id"], "type": "slack"})]),
            (self.user.id, [("created", {"id": pagerduty.json()["id"], "type": "pagerduty"})]),
            (self.user.id, [("deleted", {"id": slack.json()["id"], "type": "slack"})]),
        ]
        assert not any(_ROUTING_KEY in str(row.detail) or "secret-token" in str(row.detail) for row in logged)
        deleted = self.client.delete(f"/api/projects/{self.team.id}/platform_alerts/{self.configuration_id}/")
        assert deleted.status_code == status.HTTP_204_NO_CONTENT
        with team_scope(self.team.id):
            assert list_alert_destinations(team_id=self.team.id, configuration_id=self.configuration_id) == ()

    @parameterized.expand(
        [
            # The alert is hidden from a caller who cannot read its product.
            ("read_alert_only", "get", ["alert:read"], status.HTTP_404_NOT_FOUND),
            ("read_metrics_only", "get", ["metrics:read"], status.HTTP_403_FORBIDDEN),
            ("read_both", "get", ["alert:read", "metrics:read"], status.HTTP_200_OK),
            ("write_with_read_scopes", "post", ["alert:read", "metrics:read"], status.HTTP_403_FORBIDDEN),
            ("write_alert_without_metrics", "post", ["alert:write", "metrics:read"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_destinations_need_the_alert_and_the_kinds_scope(
        self, _name: str, method: str, scopes: list[str], expected: int
    ) -> None:
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(scopes)}")

        if method == "get":
            response = self.client.get(self.url)
        else:
            response = self.client.post(
                self.url, {"type": "pagerduty", "pagerduty_routing_key": _ROUTING_KEY}, format="json"
            )

        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            ("http_webhook", {"type": "webhook", "webhook_url": "http://example.com/alerts"}, "webhook_url"),
            ("teams_url_not_from_teams", {"type": "teams", "webhook_url": "https://example.com/alerts"}, "webhook_url"),
            (
                "unconnected_slack_workspace",
                {"type": "slack", "slack_workspace_id": 999999, "slack_channel_id": "C123"},
                "slack_workspace_id",
            ),
            ("short_pagerduty_key", {"type": "pagerduty", "pagerduty_routing_key": "abc"}, "pagerduty_routing_key"),
            ("email_unavailable_for_metrics", {"type": "email", "email_user_ids": [1]}, "type"),
            ("in_app_unavailable_for_metrics", {"type": "in_app", "in_app_user_ids": [1]}, "type"),
            ("in_app_roles_unavailable_for_metrics", {"type": "in_app", "in_app_role_ids": [str(UUID(int=1))]}, "type"),
            ("slack_without_workspace", {"type": "slack", "slack_channel_id": "C123"}, "slack_workspace_id"),
        ]
    )
    def test_a_destination_that_could_never_deliver_is_refused(
        self, _name: str, body: dict[str, object], field: str
    ) -> None:
        response = self.client.post(self.url, body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == field

    def test_a_slack_workspace_delivery_cannot_send_through_is_refused(self) -> None:
        # Delivery sends only through an OAuth Slack integration, so a token one would never notify.
        workspace = Integration.objects._with_auth(ANY).create(
            team=self.team, kind="slack", config={"auth_type": "token"}, sensitive_config={}
        )

        response = self.client.post(
            self.url,
            {"type": "slack", "slack_workspace_id": workspace.id, "slack_channel_id": "C123"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "slack_workspace_id"

    def _hog_function(self, alert_id: UUID | str) -> HogFunction:
        return HogFunction.objects.create(
            team=self.team,
            name="Customized Slack",
            hog="return event",
            type="internal_destination",
            enabled=True,
            filters={
                "events": [{"id": "$metrics_alert_firing", "type": "events"}],
                "properties": [{"key": "alert_id", "value": str(alert_id), "operator": "exact", "type": "event"}],
            },
        )

    @parameterized.expand([("delete_the_destination",), ("delete_the_alert",)])
    def test_deleting_a_customized_destination_retires_the_hog_functions_its_row_links_to(self, how: str) -> None:
        customized = self._hog_function(self.configuration_id)
        other_alerts = self._hog_function("another-alert")
        with team_scope(self.team.id):
            (row,) = create_alert_destinations(
                team_id=self.team.id,
                configuration_id=self.configuration_id,
                destinations=[
                    NewAlertDestination(
                        data=cast(
                            AlertDestinationData,
                            {"type": DestinationType.WEBHOOK, "webhook_url": "https://example.com/hook"},
                        ),
                        event_kinds=(AlertEventKind.FIRING,),
                        legacy_hog_function_ids=(customized.id, other_alerts.id),
                    )
                ],
            )

        if how == "delete_the_destination":
            response = self.client.post(f"{self.url}delete/", {"destination_ids": [str(row.id)]}, format="json")
        else:
            response = self.client.delete(f"/api/projects/{self.team.id}/platform_alerts/{self.configuration_id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        customized.refresh_from_db()
        other_alerts.refresh_from_db()
        assert (customized.deleted, customized.enabled) == (True, False)
        assert (other_alerts.deleted, other_alerts.enabled) == (False, True)
        with team_scope(self.team.id):
            assert list_alert_destinations(team_id=self.team.id, configuration_id=self.configuration_id) == ()

    def test_a_pagerduty_destination_with_an_open_incident_cannot_be_removed(self) -> None:
        created = self.client.post(
            self.url, {"type": "pagerduty", "pagerduty_routing_key": _ROUTING_KEY}, format="json"
        ).json()
        with team_scope(self.team.id):
            platform_testing.start_firing(
                self.configuration_id, team_id=self.team.id, at=datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
            )

        refused = self.client.post(f"{self.url}delete/", {"destination_ids": [created["id"]]}, format="json")
        assert refused.status_code == status.HTTP_409_CONFLICT, refused.json()
        assert [d["id"] for d in self.client.get(self.url).json()] == [created["id"]]

    def test_a_webhook_secret_is_never_listed(self) -> None:
        created = self.client.post(
            self.url,
            {"type": "discord", "webhook_url": "https://discord.com/api/webhooks/123/secret-token"},
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        assert [d["webhook_url"] for d in self.client.get(self.url).json()] == ["https://discord.com"]

    @parameterized.expand([("duplicate", 1, 0), ("over_the_cap", 5, 5)])
    def test_a_destination_past_the_alerts_limits_is_refused(self, _name: str, existing: int, next_index: int) -> None:
        def discord(index: int) -> dict[str, str]:
            return {"type": "discord", "webhook_url": f"https://discord.com/api/webhooks/{index}/token"}

        for index in range(existing):
            assert self.client.post(self.url, discord(index), format="json").status_code == status.HTTP_201_CREATED

        response = self.client.post(self.url, discord(next_index), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    def test_a_kind_whose_product_owns_its_destinations_is_refused(self) -> None:
        with team_scope(self.team.id):
            logs_alert = PlatformAlertConfiguration.objects.create(
                team=self.team,
                name="API errors",
                source_kind=PlatformAlertConfiguration.SourceKind.LOGS,
                source_config={
                    "filters": {"serviceNames": ["api"]},
                    "condition": {"threshold_count": 1, "threshold_operator": "above", "window_minutes": 5},
                },
                check_interval_minutes=10,
                owner=PlatformAlertConfiguration.Owner.PLATFORM,
            )

        response = self.client.get(f"/api/projects/{self.team.id}/platform_alerts/{logs_alert.id}/destinations/")

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()


class TestErrorTrackingPlatformAlertDestinations(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True))
        self.configuration = PlatformAlertConfiguration.objects.for_team(self.team.id).create(
            team=self.team,
            name="New issues",
            source_kind=SourceKind.ERROR_TRACKING,
            owner=PlatformAlertConfiguration.Owner.PLATFORM,
            source_config={"condition": {"triggers": ["issue_created"]}},
            check_interval_minutes=1,
        )
        self.url = f"/api/projects/{self.team.id}/platform_alerts/{self.configuration.id}/destinations/"

    @parameterized.expand([("email",), ("in_app",)])
    def test_resolves_current_role_members_and_deduplicates_direct_members(self, destination_type: str) -> None:
        user_field = f"{destination_type}_user_ids"
        role_field = f"{destination_type}_role_ids"
        role_id = create_role(organization_id=self.organization.id, name="On call")
        add_role_member(role_id=role_id, user_id=self.user.id)
        response = self.client.post(
            self.url,
            {
                "type": destination_type,
                user_field: [self.user.id, self.user.id],
                role_field: [str(role_id), str(role_id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self.client.get(self.url).json() == [
            {
                "id": response.json()["id"],
                "type": destination_type,
                "enabled": True,
                "event_kinds": ["firing", "resolved", "errored", "broken"],
                user_field: [self.user.id],
                role_field: [str(role_id)],
            }
        ]
        (stored,) = list_alert_destinations(team_id=self.team.id, configuration_id=self.configuration.id)
        recipient = User.objects.create_and_join(self.organization, "on-call@example.com", None)
        membership_id = add_role_member(role_id=role_id, user_id=recipient.id)
        assert subscribers.resolve(
            SourceKind.ERROR_TRACKING, team=self.team, configuration_id=self.configuration.id, data=stored.data
        ) == (
            {"type": "email", "email_addresses": sorted([self.user.email, recipient.email])}
            if destination_type == "email"
            else {"type": "in_app", "in_app_user_ids": sorted([self.user.id, recipient.id])}
        )
        remove_role_member(organization_id=self.organization.id, role_membership_id=membership_id)
        assert subscribers.resolve(
            SourceKind.ERROR_TRACKING, team=self.team, configuration_id=self.configuration.id, data=stored.data
        ) == (
            {"type": "email", "email_addresses": [self.user.email]}
            if destination_type == "email"
            else {"type": "in_app", "in_app_user_ids": [self.user.id]}
        )

    @parameterized.expand([("email",), ("in_app",)])
    def test_rejects_a_role_from_another_organization(self, destination_type: str) -> None:
        organization = Organization.objects.create(name="Another organization")
        role_id = create_role(organization_id=organization.id, name="On call")
        role_field = f"{destination_type}_role_ids"

        response = self.client.post(self.url, {"type": destination_type, role_field: [str(role_id)]}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == role_field

    def test_a_saved_address_only_email_destination_no_longer_sends(self) -> None:
        with team_scope(self.team.id):
            (stored,) = create_alert_destinations(
                team_id=self.team.id,
                configuration_id=self.configuration.id,
                destinations=(
                    NewAlertDestination(
                        data={"type": DestinationType.EMAIL, "email_addresses": ["on-call@example.com"]},
                        event_kinds=(AlertEventKind.FIRING,),
                    ),
                ),
            )

        assert (
            subscribers.resolve(
                SourceKind.ERROR_TRACKING, team=self.team, configuration_id=self.configuration.id, data=stored.data
            )
            is None
        )
        assert not delivery_test_destination_ids(team_id=self.team.id, public_id=self.configuration.id)
        assert self.client.get(self.url).json() == [
            {"id": str(stored.id), "type": "email", "enabled": False, "event_kinds": ["firing"]}
        ]

    @parameterized.expand(
        [
            ("missing_email_recipients", {"type": "email"}, "email_user_ids"),
            ("arbitrary_address", {"type": "email", "email_addresses": ["on-call@example.com"]}, "email_user_ids"),
            ("malformed_role", {"type": "email", "email_role_ids": ["not-a-uuid"]}, "email_role_ids"),
            ("too_many_members", {"type": "email", "email_user_ids": list(range(1, 22))}, "email_user_ids"),
            ("empty_in_app_list", {"type": "in_app", "in_app_user_ids": []}, "in_app_user_ids"),
            ("non_integer_id", {"type": "in_app", "in_app_user_ids": [True]}, "in_app_user_ids"),
            ("nonpositive_id", {"type": "in_app", "in_app_user_ids": [0]}, "in_app_user_ids"),
            ("id_out_of_range", {"type": "in_app", "in_app_user_ids": [2**31]}, "in_app_user_ids"),
        ]
    )
    def test_invalid_recipients_are_refused(self, _name: str, body: dict[str, object], field: str) -> None:
        response = self.client.post(self.url, body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"].split("__", 1)[0] == field

    def test_a_nonmember_cannot_be_selected_alongside_a_valid_recipient(self) -> None:
        outsider = User.objects.create(email="outside@example.com")

        response = self.client.post(
            self.url, {"type": "in_app", "in_app_user_ids": [self.user.id, outsider.id]}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "in_app_user_ids"
        assert self.client.get(self.url).json() == []

    @parameterized.expand(
        [
            ("user_project_in_app", "project", "in_app", "in_app_user_ids"),
            ("user_error_tracking_in_app", "error_tracking", "in_app", "in_app_user_ids"),
            ("role_project", "project", "in_app", "in_app_role_ids"),
            ("role_error_tracking", "error_tracking", "in_app", "in_app_role_ids"),
            ("user_project_email", "project", "email", "email_user_ids"),
            ("user_error_tracking_email", "error_tracking", "email", "email_user_ids"),
        ]
    )
    @pytest.mark.ee
    def test_rechecks_access_for_saved_recipients(
        self, _name: str, resource: str, destination_type: str, field: str
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        recipient = User.objects.create_and_join(self.organization, "recipient@example.com", None)
        by_role = field == "in_app_role_ids"
        selected_ids: list[int] | list[str]
        if by_role:
            role_id = create_role(organization_id=self.organization.id, name="On call")
            add_role_member(role_id=role_id, user_id=recipient.id)
            selected_ids = [str(role_id)]
        else:
            selected_ids = [recipient.id]
        body = {"type": destination_type, field: selected_ids}
        created = self.client.post(self.url, body, format="json")
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        assert self.client.get(self.url).json() == [
            {
                "id": created.json()["id"],
                "type": destination_type,
                "enabled": True,
                "event_kinds": ["firing", "resolved", "errored", "broken"],
                field: selected_ids,
            }
        ]
        (stored,) = list_alert_destinations(team_id=self.team.id, configuration_id=self.configuration.id)
        assert subscribers.resolve(
            SourceKind.ERROR_TRACKING, team=self.team, configuration_id=self.configuration.id, data=stored.data
        ) == (
            {"type": "email", "email_addresses": [recipient.email]}
            if destination_type == "email"
            else {"type": "in_app", "in_app_user_ids": [recipient.id]}
        )

        membership = OrganizationMembership.objects.get(organization=self.organization, user=recipient)
        create_access_control(
            team_id=self.team.id,
            resource=resource,
            resource_id=str(self.team.id) if resource == "project" else None,
            access_level="none",
            organization_member_id=membership.id,
        )

        assert (
            subscribers.resolve(
                SourceKind.ERROR_TRACKING, team=self.team, configuration_id=self.configuration.id, data=stored.data
            )
            is None
        )
        if not by_role:
            refused = self.client.post(self.url, body, format="json")
            assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
            assert refused.json()["attr"] == field


class TestPlatformAlertInAppRecipientValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("malformed_role", {"in_app_role_ids": ["not-a-uuid"]}, "in_app_role_ids"),
            (
                "too_many_roles",
                {"in_app_role_ids": [str(UUID(int=i)) for i in range(1, 22)]},
                "in_app_role_ids",
            ),
            (
                "too_many_members_and_roles",
                {"in_app_user_ids": list(range(1, 21)), "in_app_role_ids": [str(UUID(int=1))]},
                "in_app_user_ids",
            ),
        ]
    )
    def test_invalid_in_app_role_selection(self, _name: str, recipients: dict[str, object], field: str) -> None:
        serializer = PlatformAlertCreateDestinationSerializer(data={"type": "in_app", **recipients})

        assert not serializer.is_valid()
        assert field in serializer.errors
