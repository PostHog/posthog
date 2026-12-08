from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.scoping import team_scope
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.models.access_control import AccessControl
from products.alerts_platform.backend.facade import testing as platform_testing
from products.alerts_platform.backend.facade.api import create_configuration
from products.alerts_platform.backend.facade.contracts import (
    APPEARANCE_GROUPING,
    Grouping,
    PlatformAlertConfigurationEdit,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import PlatformAlertOwner
from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.logs.backend.models import LogsAlertConfiguration, LogsAlertEvent
from products.logs.backend.platform_ownership import NATIVE_CREATE_FLAG
from products.logs.backend.platform_source_config import logs_source_config
from products.logs.backend.presentation.views.alerts_api import LogsAlertViewSet
from products.logs.backend.test.platform_handover import hand_over_team

_NOW = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
# The fields the Terraform provider's `posthog_logs_alert` resource reads back after each call.
_TERRAFORM_FIELDS = (
    "name",
    "enabled",
    "filters",
    "threshold_count",
    "threshold_operator",
    "window_minutes",
    "evaluation_periods",
    "datapoints_to_alarm",
    "cooldown_minutes",
    "schedule_restriction",
    "snooze_until",
    "state",
)
_FILTERS = {"severityLevels": ["error"]}
# The body the provider sends on update: every field, with a nil filter group as null.
_TERRAFORM_UPDATE = {
    "name": "Renamed",
    "enabled": True,
    "filters": {"severityLevels": ["error", "warn"], "serviceNames": ["api"], "filterGroup": None},
    "threshold_count": 20,
    "threshold_operator": "above",
    "window_minutes": 10,
    "evaluation_periods": 3,
    "datapoints_to_alarm": 2,
    "cooldown_minutes": 15,
    "schedule_restriction": None,
    "snooze_until": (_NOW + timedelta(hours=2)).isoformat(),
}


@time_machine.travel(_NOW, tick=False)
@patch("products.alerts.backend.logic.destinations.reload_hog_functions_on_workers")
@patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
class TestLogsAlertWithNoLogsRow(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.base_url = f"/api/projects/{self.team.pk}/logs/alerts/"
        self.native_create = False
        patcher = patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda flag, *_, **__: flag != NATIVE_CREATE_FLAG or self.native_create,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        HogFunctionTemplate.objects.get_or_create(
            template_id="template-webhook",
            defaults={
                "sha": "1.0.0",
                "name": "Webhook",
                "code": "return event",
                "code_language": "hog",
                "inputs_schema": [{"key": "url", "type": "string"}, {"key": "body", "type": "json"}],
                "type": "destination",
                "status": "stable",
            },
        )

    def _api_key(self, scopes: list[str]) -> str:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Terraform", user=self.user, secure_value=hash_key_value(key_value), scopes=scopes
        )
        return key_value

    def _create_with_logs_row(self) -> str:
        response = self.client.post(
            self.base_url, {"name": "High error rate", "threshold_count": 10, "filters": _FILTERS}, format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()["id"]

    def _create_without_logs_row(self) -> str:
        with team_scope(self.team.id):
            created = platform_testing.create_configuration(
                team_id=self.team.id,
                name="High error rate",
                enabled=True,
                source_kind=SourceKind.LOGS.value,
                source_config=logs_source_config(
                    _FILTERS, {"threshold_count": 10, "threshold_operator": "above", "window_minutes": 5}
                ),
                check_interval_minutes=5,
                next_check_at=_NOW,
                owner=PlatformAlertOwner.PLATFORM,
                created_by=self.user,
                first_enabled_at=_NOW,
            )
        return str(created.id)

    def _create_copy_whose_logs_row_is_gone(self) -> str:
        alert_id = self._create_with_logs_row()
        assert LogsAlertConfiguration.objects.get(id=alert_id).owner == PlatformAlertOwner.PLATFORM
        LogsAlertConfiguration.objects.filter(id=alert_id).delete()
        return alert_id

    def _read(self, alert_id: str) -> dict[str, Any]:
        response = self.client.get(f"{self.base_url}{alert_id}/")
        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        return {
            **{field: body[field] for field in _TERRAFORM_FIELDS},
            "destinations": [destination["type"] for destination in body["destinations"]],
        }

    def _terraform_lifecycle(self, alert_id: str) -> list[Any]:
        """Runs the provider's calls on one alert and returns what each read gave back."""
        seen: list[Any] = [self._read(alert_id)]

        updated = self.client.patch(f"{self.base_url}{alert_id}/", _TERRAFORM_UPDATE, format="json")
        assert updated.status_code == status.HTTP_200_OK, updated.json()
        seen.append({field: updated.json()[field] for field in _TERRAFORM_FIELDS})
        seen.append(self._read(alert_id))

        destination = self.client.post(
            f"{self.base_url}{alert_id}/destinations/",
            {"type": "webhook", "webhook_url": "https://example.com/hook"},
            format="json",
            headers={"User-Agent": "posthog/terraform-provider; version: 1.0.32"},
        )
        assert destination.status_code == status.HTTP_201_CREATED, destination.json()
        destination_id = destination.json()["id"]
        seen.append(self._read(alert_id))
        seen.append(
            (
                [listed["id"] for listed in self.client.get(f"{self.base_url}{alert_id}/").json()["destinations"]]
                == [destination_id],
                destination.json()["hog_function_ids"],
            )
        )

        listed = self.client.get(self.base_url)
        assert listed.status_code == status.HTTP_200_OK, listed.json()
        seen.append([alert["id"] for alert in listed.json()["results"]].count(alert_id))

        removed = self.client.post(
            f"{self.base_url}{alert_id}/destinations/delete/", {"destination_ids": [destination_id]}, format="json"
        )
        assert removed.status_code == status.HTTP_204_NO_CONTENT
        seen.append(self._read(alert_id)["destinations"])

        # Only the status: a logs row also records its own edits as events, which the platform does not.
        seen.append((self.client.get(f"{self.base_url}{alert_id}/events/").status_code,))
        reset = self.client.post(f"{self.base_url}{alert_id}/reset/")
        seen.append((reset.status_code, reset.json()))

        assert self.client.delete(f"{self.base_url}{alert_id}/").status_code == status.HTTP_204_NO_CONTENT
        seen.append(self.client.get(f"{self.base_url}{alert_id}/").status_code)
        seen.append(HogFunction.objects.filter(team=self.team, deleted=False).count())
        return seen

    def test_an_object_level_deny_treats_both_kinds_of_alert_alike(self, *_: object) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        with_row = self._create_with_logs_row()
        without_row = self._create_without_logs_row()
        member = self._create_user("member@example.com", level=OrganizationMembership.Level.MEMBER)
        membership = member.organization_memberships.get(organization=self.organization)
        for alert_id in (with_row, without_row):
            AccessControl.objects.create(
                team=self.team,
                resource="logs",
                resource_id=alert_id,
                access_level="none",
                organization_member=membership,
            )
        self.client.force_login(member)

        listed = {alert["id"] for alert in self.client.get(self.base_url).json()["results"]}
        seen = {
            alert_id: (alert_id in listed, self.client.get(f"{self.base_url}{alert_id}/").status_code)
            for alert_id in (with_row, without_row)
        }

        assert seen[without_row] == seen[with_row]

    def test_a_new_pattern_alert_is_neither_listed_nor_read_as_a_logs_alert(self, *_: object) -> None:
        threshold_id = self._create_without_logs_row()
        with team_scope(self.team.id):
            pattern = platform_testing.create_configuration(
                team_id=self.team.id,
                name="New patterns",
                enabled=True,
                source_kind=SourceKind.LOGS.value,
                alert_kind="appearance",
                source_config={"filters": []},
                grouping=APPEARANCE_GROUPING.to_stored(),
                check_interval_minutes=1,
                owner=PlatformAlertOwner.PLATFORM,
                created_by=self.user,
            )

        listed = self.client.get(self.base_url)
        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert [alert["id"] for alert in listed.json()["results"]] == [threshold_id]
        assert self.client.get(f"{self.base_url}{pattern.id}/").status_code == status.HTTP_404_NOT_FOUND

    def test_a_list_page_interleaves_both_kinds_of_alert_newest_first(self, *_: object) -> None:
        created = []
        for minute, kind in enumerate(["row", "native", "row", "native"]):
            with time_machine.travel(_NOW + timedelta(minutes=minute), tick=False):
                alert_id = self._create_with_logs_row() if kind == "row" else self._create_without_logs_row()
            created.append(alert_id)

        pages = [
            [alert["id"] for alert in self.client.get(self.base_url, {"limit": 2, "offset": offset}).json()["results"]]
            for offset in (0, 2)
        ]

        assert pages == [created[3:1:-1], created[1::-1]]

    def test_the_list_sorts_an_alert_moved_after_its_creation_by_its_creation(self, *_: object) -> None:
        with time_machine.travel(_NOW - timedelta(hours=2), tick=False):
            moved = LogsAlertConfiguration.objects.create(
                team=self.team,
                name="High error rate",
                filters=_FILTERS,
                threshold_count=10,
                enabled=True,
                next_check_at=_NOW + timedelta(minutes=3),
            )
        with time_machine.travel(_NOW - timedelta(hours=1), tick=False):
            native = self._create_without_logs_row()
        hand_over_team(self.team.id, _NOW)

        listed = [alert["id"] for alert in self.client.get(self.base_url).json()["results"]]

        assert listed == [native, str(moved.id)]

    def test_the_creator_filter_matches_both_kinds_of_alert_by_their_creator(self, *_: object) -> None:
        other = User.objects.create_and_join(self.organization, "other@example.com", None)
        with_row, without_row = self._create_with_logs_row(), self._create_without_logs_row()

        def listed(created_by: User) -> list[tuple[str, int]]:
            response = self.client.get(self.base_url, {"created_by": str(created_by.uuid)})
            return sorted((alert["id"], alert["created_by"]["id"]) for alert in response.json()["results"])

        assert (listed(self.user), listed(other)) == (
            sorted([(with_row, self.user.id), (without_row, self.user.id)]),
            [],
        )

    def test_terraform_sees_no_difference_between_an_alert_with_a_logs_row_and_one_without(self, *_: object) -> None:
        self._assert_terraform_sees_no_difference(self._create_without_logs_row)

    def test_terraform_sees_no_difference_for_a_platform_copy_whose_logs_row_was_deleted(self, *_: object) -> None:
        self._assert_terraform_sees_no_difference(self._create_copy_whose_logs_row_is_gone)

    def _assert_terraform_sees_no_difference(self, create_without_row: Callable[[], str]) -> None:
        with_row = self._terraform_lifecycle(self._create_with_logs_row())
        without_row = self._terraform_lifecycle(create_without_row())

        assert without_row == with_row
        assert without_row[2] == {
            **{field: value for field, value in _TERRAFORM_UPDATE.items() if field != "snooze_until"},
            "filters": _TERRAFORM_UPDATE["filters"],
            "snooze_until": "2026-11-06T14:00:00Z",
            "state": "snoozed",
            "destinations": [],
        }
        assert without_row[3:7] == [{**without_row[2], "destinations": ["webhook"]}, (True, []), 1, []]
        assert without_row[7][0] == status.HTTP_200_OK
        assert without_row[8][0] == status.HTTP_400_BAD_REQUEST
        assert without_row[9:] == [status.HTTP_404_NOT_FOUND, 0]
        assert not LogsAlertConfiguration.objects.filter(team=self.team).exists()

    def _create(self, route: str) -> str:
        if route == "logs_api":
            response = self.client.post(
                self.base_url, {"name": "High error rate", "threshold_count": 10, "filters": _FILTERS}, format="json"
            )
            assert response.status_code == status.HTTP_201_CREATED, response.json()
            return response.json()["id"]
        with team_scope(self.team.id):
            view = create_configuration(
                team_id=self.team.id,
                source_kind=SourceKind.LOGS,
                edit=PlatformAlertConfigurationEdit(
                    name="High error rate",
                    enabled=True,
                    source_config=logs_source_config(
                        _FILTERS, {"threshold_count": 10, "threshold_operator": "above", "window_minutes": 5}
                    ),
                    grouping=Grouping(),
                    schedule_restriction=None,
                    evaluation_periods=1,
                    datapoints_to_alarm=1,
                    cooldown_minutes=0,
                ),
                created_by_id=self.user.id,
            )
        return str(view.destination_alert_id)

    @parameterized.expand(
        [
            ("logs_api_flag_off", "logs_api", False),
            ("logs_api_flag_on", "logs_api", True),
            ("platform_api_flag_off", "platform_api", False),
            ("platform_api_flag_on", "platform_api", True),
        ]
    )
    def test_a_create_writes_a_logs_row_only_while_the_native_create_flag_is_off(
        self, _name: str, route: str, native_create: bool, *_: object
    ) -> None:
        self.native_create = native_create

        alert_id = self._create(route)

        read = self.client.get(f"{self.base_url}{alert_id}/")
        assert read.status_code == status.HTTP_200_OK, read.json()
        assert (
            LogsAlertConfiguration.objects.filter(team=self.team).count(),
            read.json()["name"],
            read.json()["threshold_count"],
            read.json()["created_by"]["id"],
            read.json()["first_enabled_at"] is not None,
        ) == (0 if native_create else 1, "High error rate", 10, self.user.id, True)

    def test_a_native_create_keeps_the_snooze_terraform_sent(self, *_: object) -> None:
        self.native_create = True
        until = (_NOW + timedelta(hours=1)).isoformat()

        created = self.client.post(
            self.base_url,
            {"name": "High error rate", "threshold_count": 10, "filters": _FILTERS, "snooze_until": until},
            format="json",
        )

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        read = self._read(created.json()["id"])
        assert (read["snooze_until"], read["state"]) == ("2026-11-06T13:00:00Z", "snoozed")

    def test_an_alert_with_no_logs_row_keeps_its_platform_only_settings(self, *_: object) -> None:
        self.native_create = True

        created = self.client.post(
            self.base_url,
            {
                "name": "High error rate",
                "threshold_count": 10,
                "filters": _FILTERS,
                "labels": {"team": "checkout"},
                "annotations": {"summary": "Checkout errors"},
                "send_resolved": False,
            },
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        url = f"{self.base_url}{created.json()['id']}/"
        unrelated = self.client.patch(url, {"threshold_count": 20}, format="json")
        relabelled = self.client.patch(url, {"labels": {"team": "billing"}}, format="json")

        assert (created.json()["send_resolved"], unrelated.json()["send_resolved"]) == (False, False)

        assert (created.json()["labels"], unrelated.json()["labels"], relabelled.json()["labels"]) == (
            {"team": "checkout"},
            {"team": "checkout"},
            {"team": "billing"},
        )
        assert relabelled.json()["annotations"] == {"summary": "Checkout errors"}

    @parameterized.expand(
        [("viewer_only", False, {}), ("editor_on_this_alert", True, {"terraform": "2026-11-06T12:00:00Z"})]
    )
    def test_a_terraform_read_stamps_only_for_a_member_who_can_edit_the_alert(
        # The class's `patch` mocks come before the parameters.
        self,
        _cdp_reload: object,
        _destinations_reload: object,
        _name: str,
        editor_on_alert: bool,
        expected: dict[str, str],
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        alert_id = self._create_without_logs_row()
        url = f"{self.base_url}{alert_id}/"
        member = self._create_user("viewer@example.com", level=OrganizationMembership.Level.MEMBER)
        membership = member.organization_memberships.get(organization=self.organization)
        AccessControl.objects.create(
            team=self.team, resource="logs", access_level="viewer", organization_member=membership
        )
        if editor_on_alert:
            AccessControl.objects.create(
                team=self.team,
                resource="logs",
                resource_id=alert_id,
                access_level="editor",
                organization_member=membership,
            )
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Terraform", user=member, secure_value=hash_key_value(key_value), scopes=["logs:write"]
        )

        read = self.client.get(
            url,
            headers={
                "User-Agent": "posthog/terraform-provider; version: 1.0.40",
                "Authorization": f"Bearer {key_value}",
            },
        )

        assert read.status_code == status.HTTP_200_OK, read.json()
        assert self.client.get(url).json()["managed_via"] == expected

    def test_a_failed_access_lookup_never_fails_a_terraform_request(self, *_: object) -> None:
        url = f"{self.base_url}{self._create_without_logs_row()}/"
        terraform = {
            "User-Agent": "posthog/terraform-provider; version: 1.0.40",
            "Authorization": f"Bearer {self._api_key(['logs:write'])}",
        }

        with patch.object(LogsAlertViewSet, "_token_can_write", side_effect=RuntimeError("statement timeout")):
            read = self.client.get(url, headers=terraform)
            stamp_after_read = self.client.get(url).json()["managed_via"]
            edited = self.client.patch(url, {"threshold_count": 20}, format="json", headers=terraform)

        assert (read.status_code, stamp_after_read, edited.status_code) == (status.HTTP_200_OK, {}, status.HTTP_200_OK)
        assert self.client.get(url).json()["managed_via"] == {"terraform": "2026-11-06T12:00:00Z"}

    def test_an_anonymous_request_for_the_current_project_is_refused_not_failed(self, *_: object) -> None:
        self.client.logout()

        response = self.client.get("/api/projects/@current/logs/alerts/")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content

    @parameterized.expand(
        [("with_logs_row", "_create_with_logs_row"), ("without_logs_row", "_create_without_logs_row")]
    )
    def test_terraform_requests_stamp_when_terraform_last_reached_the_alert(
        # The class's `patch` mocks come before the parameters.
        self,
        _cdp_reload: object,
        _destinations_reload: object,
        _name: str,
        create: str,
    ) -> None:
        url = f"{self.base_url}{getattr(self, create)()}/"
        user_agent = {"User-Agent": "posthog/terraform-provider; version: 1.0.40"}
        terraform = {**user_agent, "Authorization": f"Bearer {self._api_key(['logs:write'])}"}
        read_only = {**user_agent, "Authorization": f"Bearer {self._api_key(['logs:read'])}"}

        def stamp() -> Any:
            return self.client.get(url).json()["managed_via"]

        seen = [stamp()]
        self.client.get(url, headers={**terraform, "X-PostHog-Managed-Read": "skip"})
        seen.append(stamp())
        self.client.get(url, headers=read_only)
        seen.append(stamp())
        read = self.client.get(url, headers=terraform)
        seen.append(read.json()["managed_via"])
        seen.append(stamp())
        with time_machine.travel(_NOW + timedelta(hours=1), tick=False):
            self.client.get(url, headers=terraform)
            seen.append(stamp())
            self.client.patch(url, {"threshold_count": 20}, format="json", headers=terraform)
            seen.append(stamp())
        with time_machine.travel(_NOW + timedelta(days=1, hours=2), tick=False):
            self.client.get(url, headers=terraform)
            seen.append(stamp())

        assert seen == [
            {},
            {},
            {},
            # The response was built before the stamp, so it shows the alert as it was read.
            {},
            {"terraform": "2026-11-06T12:00:00Z"},
            {"terraform": "2026-11-06T12:00:00Z"},
            {"terraform": "2026-11-06T13:00:00Z"},
            {"terraform": "2026-11-07T14:00:00Z"},
        ]

    @parameterized.expand([("native", True), ("copy_whose_logs_row_is_gone", False)])
    def test_an_alert_with_no_logs_row_takes_a_slot_under_the_cap(
        # The class's `patch` mocks come before the parameters.
        self,
        _cdp_reload: object,
        _destinations_reload: object,
        _name: str,
        native: bool,
    ) -> None:
        self.native_create = native

        with patch("products.logs.backend.alert_creation.MAX_ALERTS_PER_TEAM", 1):
            if native:
                self._create("logs_api")
            else:
                self._create_copy_whose_logs_row_is_gone()
            refused = self.client.post(
                self.base_url, {"name": "Second", "threshold_count": 10, "filters": _FILTERS}, format="json"
            )

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert [alert["name"] for alert in self.client.get(self.base_url).json()["results"]] == ["High error rate"]


_CONTROL_STEPS: list[tuple[str, dict[str, Any] | None, tuple[str, str, str]]] = [
    ("patch", {"enabled": False}, ("disable", "not_firing", "not_firing")),
    ("patch", {"enabled": True}, ("enable", "not_firing", "not_firing")),
    ("patch", {"snooze_until": (_NOW + timedelta(hours=1)).isoformat()}, ("snooze", "not_firing", "snoozed")),
    ("patch", {"snooze_until": None}, ("unsnooze", "snoozed", "not_firing")),
    ("patch", {"threshold_count": 20}, ("threshold_change", "not_firing", "not_firing")),
    ("reset", None, ("reset", "broken", "not_firing")),
]


@time_machine.travel(_NOW, tick=False)
class TestLogsAlertControlPlaneHistory(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.base_url = f"/api/projects/{self.team.pk}/logs/alerts/"
        patcher = patch("posthoganalytics.feature_enabled", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _create_copy(self) -> tuple[str, str]:
        alert = LogsAlertConfiguration.objects.create(
            team=self.team,
            name="High error rate",
            filters=_FILTERS,
            threshold_count=10,
            enabled=True,
            next_check_at=_NOW + timedelta(minutes=3),
        )
        # Written by the logs API before the platform recorded any change of this alert.
        older = LogsAlertEvent.objects.create(
            alert=alert,
            kind=LogsAlertEvent.Kind.ENABLE,
            threshold_breached=False,
            state_before="broken",
            state_after="not_firing",
        )
        LogsAlertEvent.objects.filter(pk=older.pk).update(created_at=_NOW - timedelta(hours=1))
        hand_over_team(self.team.id, _NOW)
        with team_scope(self.team.id):
            return str(alert.id), str(platform_testing.copy_of(alert.id).id)

    def _create_without_logs_row(self) -> str:
        with team_scope(self.team.id):
            created = platform_testing.create_configuration(
                team_id=self.team.id,
                name="High error rate",
                enabled=True,
                source_kind=SourceKind.LOGS.value,
                source_config=logs_source_config(
                    _FILTERS, {"threshold_count": 10, "threshold_operator": "above", "window_minutes": 5}
                ),
                check_interval_minutes=5,
                next_check_at=_NOW,
                owner=PlatformAlertOwner.PLATFORM,
                created_by=self.user,
                first_enabled_at=_NOW,
            )
        return str(created.id)

    def _take_steps(self, alert_id: str, configuration_id: str) -> None:
        for minute, (action, body, _) in enumerate(_CONTROL_STEPS, start=1):
            with (
                # A running clock, so the logs row and the platform row of one edit get different times.
                time_machine.travel(_NOW + timedelta(minutes=minute), tick=True),
                self.captureOnCommitCallbacks(execute=True),
            ):
                if action == "reset":
                    with team_scope(self.team.id):
                        platform_testing.set_check_status(UUID(configuration_id), "broken")
                    response = self.client.post(f"{self.base_url}{alert_id}/reset/")
                else:
                    response = self.client.patch(f"{self.base_url}{alert_id}/", body, format="json")
            assert response.status_code == status.HTTP_200_OK, response.json()

    def _events(self, alert_id: str, query: str = "") -> list[tuple[str, str, str]]:
        response = self.client.get(f"{self.base_url}{alert_id}/events/{query}")
        assert response.status_code == status.HTTP_200_OK, response.json()
        rows = [(e["kind"], e["state_before"], e["state_after"]) for e in response.json()["results"]]
        assert response.json()["count"] == len(rows)
        return rows

    @parameterized.expand([("no_logs_row", False), ("copy", True)])
    def test_each_control_plane_change_shows_once_in_the_events_and_the_state_timeline(
        self, _name: str, has_logs_row: bool
    ) -> None:
        if has_logs_row:
            alert_id, configuration_id = self._create_copy()
        else:
            alert_id = configuration_id = self._create_without_logs_row()
        older = [("enable", "broken", "not_firing")] if has_logs_row else []
        older_interval = [("2026-11-06T11:00", "not_firing", True)] if has_logs_row else []

        self._take_steps(alert_id, configuration_id)

        assert self._events(alert_id) == [row for _, _, row in reversed(_CONTROL_STEPS)] + older
        assert self._events(alert_id, "?kind=enable") == [("enable", "not_firing", "not_firing"), *older]
        with time_machine.travel(_NOW + timedelta(minutes=10), tick=False):
            retrieved = self.client.get(f"{self.base_url}{alert_id}/").json()
            [listed] = self.client.get(self.base_url).json()["results"]
        assert retrieved["last_checked_at"] is None
        assert listed["state_timeline"] == retrieved["state_timeline"]
        first, *rest = retrieved["state_timeline"]
        assert ((first["state"], first["enabled"]), [(i["start"][:16], i["state"], i["enabled"]) for i in rest]) == (
            ("not_firing", not has_logs_row),
            [
                *older_interval,
                ("2026-11-06T12:01", "not_firing", False),
                ("2026-11-06T12:02", "not_firing", True),
                ("2026-11-06T12:03", "snoozed", True),
                ("2026-11-06T12:04", "not_firing", True),
            ],
        )
