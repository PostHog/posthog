from datetime import timedelta
from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team.team import Team

from products.alerts_platform.backend.facade import api as platform_api
from products.alerts_platform.backend.facade.contracts import (
    OrganizationAlertSettings,
    PlatformAlertConfigurationView,
    SourceKind,
)
from products.billing_alerts.backend.facade.contracts import MAX_DESTINATIONS_PER_ALERT
from products.billing_alerts.backend.platform_source_config import MAX_ALERTS_PER_TEAM
from products.billing_alerts.backend.presentation.serializers import (
    BillingAlertConfigurationSerializer,
    BillingAlertDestinationChangesSerializer,
    BillingAlertDestinationCreateDataSerializer,
)

_FETCH = "products.billing_alerts.backend.platform_source_cycle.fetch_billing_status"
_WEBHOOK = {"type": "webhook", "webhook_url": "https://example.com/billing-alert"}


def _billing_status(spend: str | None) -> tuple[dict[str, Any], int]:
    return {"customer": {"current_total_amount_usd_after_discount": spend}}, 5


class TestBillingAlertAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.url = f"/api/organizations/{self.organization.id}/billing/alerts/"
        # The API is gated behind the `billing-alerts` flag; enable it for the default test org.
        ff_patcher = patch("posthoganalytics.feature_enabled", return_value=True)
        ff_patcher.start()
        self.addCleanup(ff_patcher.stop)

    def _payload(self, **overrides: Any) -> dict[str, Any]:
        return {"name": "Period spend cap", "metric": "spend", "threshold_value": "100.00", **overrides}

    def _create(self, **overrides: Any) -> dict[str, Any]:
        response = self.client.post(self.url, self._payload(**overrides), format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _stored(self, alert_id: str) -> PlatformAlertConfigurationView | None:
        return platform_api.get_organization_configuration(
            organization_id=self.organization.id, source_kind=SourceKind.BILLING, configuration_id=UUID(alert_id)
        )

    def test_create_writes_a_platform_row_with_its_destinations(self) -> None:
        body = self._create(
            # Settings the platform fixes, which the API must not accept.
            minimum_value="200",
            evaluation_delay_hours=24,
            cooldown_hours=48,
            destination_changes={"create": [_WEBHOOK]},
        )

        stored = self._stored(body["id"])
        assert stored is not None
        assert (stored.source_config, stored.cooldown_minutes, stored.check_interval_minutes, stored.enabled) == (
            {"metric": "spend", "condition": {"threshold_value": "100.000000"}},
            0,
            60,
            True,
        )
        assert (body["threshold_value"], body["state"], body["destination_types"]) == (
            "100.000000",
            "not_firing",
            ["webhook"],
        )
        destinations = self.client.get(f"{self.url}{body['id']}/destinations/").json()
        assert [(d["type"], d["webhook_url"]) for d in destinations] == [("webhook", "https://example.com")]

    def test_create_with_a_slack_workspace_outside_the_home_project_writes_nothing(self) -> None:
        response = self.client.post(
            self.url,
            self._payload(
                destination_changes={
                    "create": [{"type": "slack", "slack_workspace_id": 999_999, "slack_channel_id": "C1"}]
                }
            ),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert self.client.get(self.url).json()["count"] == 0

    def test_create_from_a_child_environment_homes_the_alert_on_its_parent_project(self) -> None:
        child = Team.objects.create(
            organization=self.organization, project=self.team.project, parent_team=self.team, name="Child"
        )
        self.user.current_team = child
        self.user.save()

        body = self._create()

        assert body["home_team_id"] == self.team.id

    def test_create_over_the_per_project_cap_is_refused(self) -> None:
        for index in range(MAX_ALERTS_PER_TEAM):
            platform_api.create_organization_configuration(
                organization_id=self.organization.id,
                team_id=self.team.id,
                source_kind=SourceKind.BILLING,
                settings=_settings(f"Alert {index}"),
                created_by_id=None,
            )

        response = self.client.post(self.url, self._payload(), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    def test_list_is_scoped_to_the_organization(self) -> None:
        mine = self._create()
        other_organization = Organization.objects.create(name="Other")
        other_team = Team.objects.create(organization=other_organization, name="Other")
        platform_api.create_organization_configuration(
            organization_id=other_organization.id,
            team_id=other_team.id,
            source_kind=SourceKind.BILLING,
            settings=_settings("Theirs"),
            created_by_id=None,
        )

        listed = self.client.get(self.url).json()

        assert [alert["id"] for alert in listed["results"]] == [mine["id"]]

    def test_an_update_merges_fields_and_destination_changes(self) -> None:
        body = self._create(destination_changes={"create": [_WEBHOOK]})
        (destination,) = self.client.get(f"{self.url}{body['id']}/destinations/").json()

        response = self.client.patch(
            f"{self.url}{body['id']}/",
            {"threshold_value": "150", "destination_changes": {"delete": [destination["id"]]}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert (
            response.json()["metric"],
            response.json()["threshold_value"],
            response.json()["destination_types"],
        ) == (
            "spend",
            "150.000000",
            [],
        )

    @parameterized.expand(
        [("adding_one_more", False, status.HTTP_400_BAD_REQUEST), ("swapping_one", True, status.HTTP_200_OK)]
    )
    def test_an_update_keeps_an_alert_within_its_destination_cap(
        self, _name: str, delete_one: bool, expected_status: int
    ) -> None:
        webhooks = [
            {"type": "webhook", "webhook_url": f"https://example.com/billing-alert/{index}"}
            for index in range(MAX_DESTINATIONS_PER_ALERT + 1)
        ]
        body = self._create(destination_changes={"create": webhooks[:-1]})
        destinations = self.client.get(f"{self.url}{body['id']}/destinations/").json()
        delete = [destinations[0]["id"]] if delete_one else []

        response = self.client.patch(
            f"{self.url}{body['id']}/",
            {"destination_changes": {"create": webhooks[-1:], "delete": delete}},
            format="json",
        )

        assert response.status_code == expected_status, response.json()
        assert len(self.client.get(f"{self.url}{body['id']}/destinations/").json()) == MAX_DESTINATIONS_PER_ALERT

    def test_mute_sets_and_clears_the_mute(self) -> None:
        body = self._create()
        until = timezone.now() + timedelta(days=1)

        muted = self.client.post(f"{self.url}{body['id']}/mute/", {"until": until.isoformat()}, format="json")
        cleared = self.client.post(f"{self.url}{body['id']}/mute/", {"until": None}, format="json")
        refused = self.client.post(
            f"{self.url}{body['id']}/mute/", {"until": (timezone.now() - timedelta(hours=1)).isoformat()}, format="json"
        )

        assert (muted.json()["state"], cleared.json()["snoozed_until"]) == ("snoozed", None)
        assert refused.status_code == status.HTTP_400_BAD_REQUEST

    def test_delete_removes_the_platform_row(self) -> None:
        body = self._create(destination_changes={"create": [_WEBHOOK]})

        response = self.client.delete(f"{self.url}{body['id']}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert self._stored(body["id"]) is None
        assert self.client.get(f"{self.url}{body['id']}/").status_code == status.HTTP_404_NOT_FOUND

    def test_an_alert_of_another_organization_is_not_found(self) -> None:
        other_organization = Organization.objects.create(name="Other")
        other_team = Team.objects.create(organization=other_organization, name="Other")
        theirs = platform_api.create_organization_configuration(
            organization_id=other_organization.id,
            team_id=other_team.id,
            source_kind=SourceKind.BILLING,
            settings=_settings("Theirs"),
            created_by_id=None,
        )

        responses = [
            self.client.get(f"{self.url}{theirs.id}/"),
            self.client.patch(f"{self.url}{theirs.id}/", {"threshold_value": "1"}, format="json"),
            self.client.delete(f"{self.url}{theirs.id}/"),
        ]

        assert [response.status_code for response in responses] == [status.HTTP_404_NOT_FOUND] * 3
        assert self._stored_in(other_organization, theirs.id) is not None

    def _stored_in(self, organization: Organization, alert_id: UUID) -> PlatformAlertConfigurationView | None:
        return platform_api.get_organization_configuration(
            organization_id=organization.id, source_kind=SourceKind.BILLING, configuration_id=alert_id
        )

    @parameterized.expand(
        [
            ("flag_off", "admin", None, False),
            ("member", "member", None, True),
            ("read_key", "admin", ["organization:read"], True),
        ]
    )
    def test_create_is_refused(self, _name: str, level: str, scopes: list[str] | None, flag: bool) -> None:
        if level == "member":
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
        if scopes is not None:
            api_key = self.create_personal_api_key_with_scopes(scopes)
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        with patch("posthoganalytics.feature_enabled", return_value=flag):
            response = self.client.post(self.url, self._payload(), format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert (
            platform_api.list_organization_configurations(
                organization_id=self.organization.id, source_kind=SourceKind.BILLING, limit=1, offset=0
            ).total
            == 0
        )

    def test_an_organization_write_key_can_create(self) -> None:
        api_key = self.create_personal_api_key_with_scopes(["organization:write"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        self._create()

    @parameterized.expand([("on", True, "150", True), ("paused", False, "50", False)])
    def test_check_now_compares_without_recording(self, _name: str, enabled: bool, spend: str, breached: bool) -> None:
        body = self._create(enabled=enabled)
        before = self._stored(body["id"])

        with patch(_FETCH, return_value=_billing_status(spend)):
            response = self.client.post(f"{self.url}{body['id']}/check_now/", format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {"current_value": f"{spend}.000000", "threshold_breached": breached}
        after = self._stored(body["id"])
        assert after is not None and before is not None
        assert (after.next_check_at, after.consecutive_failures) == (before.next_check_at, before.consecutive_failures)

    def test_check_now_reports_a_failed_billing_call(self) -> None:
        body = self._create()

        with patch(_FETCH, side_effect=RuntimeError("billing is down")):
            response = self.client.post(f"{self.url}{body['id']}/check_now/", format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "billing is down" not in str(response.json())

    @patch(
        "products.billing_alerts.backend.presentation.throttles.BillingAlertCheckNowThrottle.rate",
        new="2/minute",
    )
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_check_now_is_throttled_per_organization_across_alerts(self, _rate_limit_enabled_mock) -> None:
        first = self._create(name="First")
        second = self._create(name="Second")
        throttle_key = f"throttle_billing_alert_check_now_organization_{self.organization.id}"
        cache.delete(throttle_key)
        self.addCleanup(cache.delete, throttle_key)

        with patch(_FETCH, return_value=_billing_status("10")):
            codes = [
                self.client.post(f"{self.url}{alert_id}/check_now/", format="json").status_code
                for alert_id in (first["id"], first["id"], second["id"])
            ]

        assert codes == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]


def _settings(name: str) -> OrganizationAlertSettings:
    return OrganizationAlertSettings(
        name=name, enabled=True, source_config={"metric": "spend", "condition": {"threshold_value": "1"}}
    )


class TestBillingAlertDestinationValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("plain_http", {"type": "webhook", "webhook_url": "http://example.com/billing-alert"}, False),
            ("no_host", {"type": "webhook", "webhook_url": "https://"}, False),
            ("https", {"type": "webhook", "webhook_url": "https://example.com/billing-alert"}, True),
            ("teams_elsewhere", {"type": "teams", "webhook_url": "https://example.com/teams"}, False),
            (
                "teams_workflow",
                {"type": "teams", "webhook_url": "https://example.powerautomate.com/workflows/abc"},
                True,
            ),
        ]
    )
    def test_webhook_urls(self, _name: str, data: dict[str, str], valid: bool) -> None:
        serializer = BillingAlertDestinationCreateDataSerializer(data=data)

        assert serializer.is_valid() is valid, serializer.errors
        if not valid:
            assert "webhook_url" in serializer.errors

    def test_destination_creates_are_bounded_per_request(self) -> None:
        serializer = BillingAlertDestinationChangesSerializer(
            data={"create": [_WEBHOOK] * (MAX_DESTINATIONS_PER_ALERT + 1)}
        )

        assert serializer.is_valid() is False
        assert "create" in serializer.errors

    def test_a_partial_update_refuses_a_destination_without_a_type(self) -> None:
        serializer = BillingAlertConfigurationSerializer(
            data={"destination_changes": {"create": [{"webhook_url": "https://example.com/x"}]}}, partial=True
        )

        assert serializer.is_valid() is False
        assert "type" in str(serializer.errors)
