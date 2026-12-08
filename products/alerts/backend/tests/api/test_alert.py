import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import time_machine
from posthog.test.base import APIBaseTest, QueryMatchingTest
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

import httpx
from parameterized import parameterized
from rest_framework import serializers, status

from posthog.schema import AlertCalculationInterval, AlertConditionType, AlertState, InsightThresholdType

from posthog.hogql.errors import QueryError

from posthog.api.tagged_item import set_tags_on_object
from posthog.constants import AvailableFeature
from posthog.errors import CHQueryErrorNoCommonType
from posthog.models import OrganizationMembership, User
from posthog.models.integration import Integration
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.scoping import team_scope
from posthog.models.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.facade.api import PropertyAccessLevel
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.alerts.backend.facade.api import (
    ForecastDetectorUnavailableError,
    LLMDetectorPausedError,
    LLMDetectorUnavailableError,
)
from products.alerts.backend.facade.contracts import INSIGHT_ALERT_EVENT_IDS, INSIGHT_EVENT_IDS_BY_INCIDENT_ACTION
from products.alerts.backend.facade.destinations import MAX_DESTINATIONS_PER_ALERT, count_active_alert_destinations
from products.alerts.backend.judge.verdict import LLMDetectionVerdict
from products.alerts.backend.logic.insight_alert_destinations import SLACK_TEMPLATE_ID
from products.alerts.backend.models.alert import AlertCheck, AlertConfiguration, AlertSubscription, Threshold
from products.alerts.backend.platform_native_cleanup import NativeCleanupInputs, delete_native_alert, native_alert_ids
from products.alerts.backend.platform_source_config_schema import INSIGHT_SOURCE_CONFIG
from products.alerts.backend.presentation.views.alert import FORECAST_PREVIEW_UNAVAILABLE_MESSAGE, AlertSerializer
from products.alerts.backend.test.insight_alerts import create_insight_alert
from products.alerts_platform.backend.facade import (
    api as platform_api,
    testing as platform_testing,
)
from products.alerts_platform.backend.facade.api import list_configurations
from products.alerts_platform.backend.facade.contracts import (
    AlertDelivery,
    Grouping,
    PlatformAlertConfigurationEdit,
    PlatformAlertCreateRefused,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import PlatformAlertOwner
from products.alerts_platform.backend.facade.scheduling import (
    REAL_TIME_CADENCE_MINUTES,
    CalendarInterval,
    alert_check_offset,
)
from products.cdp.backend.facade.models import HogFunction
from products.cdp.backend.templates.discord.template_discord import template as template_discord
from products.cdp.backend.templates.fixtures import template_pagerduty, template_slack
from products.cdp.backend.templates.hog_function_template import HogFunctionTemplateDC, sync_template_to_db
from products.cdp.backend.templates.microsoft_teams.template_microsoft_teams import template as template_microsoft_teams
from products.event_definitions.backend.models import PropertyDefinition
from products.product_analytics.backend.facade.models import Insight

TEST_DESTINATION_DELIVERY = AlertDelivery(
    channel="hog_function", target="Eng alerts", template="slack", at="2026-08-11T00:00:00+00:00"
)


class TrendsInsightAPITest(APIBaseTest):
    """Base for the alert API tests that hang an alert off a trends insight."""

    def trends_insight_query(self, **overrides: Any) -> dict[str, Any]:
        return {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "$pageview"}],
            **overrides,
        }

    def create_trends_insight(self, **overrides: Any) -> dict[str, Any]:
        return self.client.post(
            f"/api/projects/{self.team.id}/insights",
            data={"query": self.trends_insight_query(**overrides)},
        ).json()


class TestAlert(TrendsInsightAPITest, QueryMatchingTest):
    def test_evaluation_delay_persists_and_patch_rejects_conflicts(self) -> None:
        self._keep_the_team_on_insight()
        insight = self.create_trends_insight(interval="hour")
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            {
                "insight": insight["id"],
                "name": "Delayed orders",
                "subscribed_users": [],
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "condition": {"type": "absolute_value"},
                "threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 100}}},
                "calculation_interval": "hourly",
                "evaluation_delay_intervals": 2,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content
        alert_id = response.json()["id"]
        assert response.json()["evaluation_delay_intervals"] == 2
        url = f"/api/projects/{self.team.id}/alerts/{alert_id}"
        scheduled_check = datetime.now(UTC) + timedelta(days=20)
        AlertConfiguration.objects.filter(id=alert_id).update(state=AlertState.FIRING, next_check_at=scheduled_check)
        changed = self.client.patch(url, {"name": "Delayed completed orders"}, format="json")
        assert changed.status_code == status.HTTP_200_OK, changed.content
        assert changed.json()["evaluation_delay_intervals"] == 2
        renamed = AlertConfiguration.objects.get(id=alert_id)
        assert renamed.state == AlertState.FIRING
        assert renamed.next_check_at == scheduled_check
        for patch_data in (
            {"config": {"type": "TrendsAlertConfig", "series_index": 0, "check_ongoing_interval": True}},
            {"insight": self.insight["id"]},
            {"evaluation_delay_intervals": -1},
        ):
            invalid = self.client.patch(url, patch_data, format="json")
            assert invalid.status_code == status.HTTP_400_BAD_REQUEST, invalid.content
        assert AlertConfiguration.objects.get(id=alert_id).evaluation_delay_intervals == 2
        delayed = self.client.patch(url, {"evaluation_delay_intervals": 3}, format="json")
        assert delayed.status_code == status.HTTP_200_OK, delayed.content
        saved = AlertConfiguration.objects.get(id=alert_id)
        assert saved.state == AlertState.NOT_FIRING
        assert saved.next_check_at is not None
        assert saved.next_check_at <= datetime.now(UTC)

    @parameterized.expand(
        [
            ("threshold_alert_clears_the_flag", None, False),
            ("detector_alert_ignores_the_flag_so_keeps_it", {"type": "zscore", "threshold": 0.95, "window": 30}, True),
        ]
    )
    def test_stored_ongoing_flag_on_insight_excluding_incomplete_periods_is_not_refused(
        self, _name: str, detector_config: dict[str, Any] | None, flag_kept: bool
    ) -> None:
        self._keep_the_team_on_insight()
        insight = self.create_trends_insight(interval="day", dateRange={"excludeIncompletePeriods": True})
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            {
                "insight": insight["id"],
                "name": "Complete days only",
                "subscribed_users": [],
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "condition": {"type": "absolute_value"},
                "threshold": {"configuration": {"type": "absolute", "bounds": {"upper": 100}}},
                "calculation_interval": "daily",
                "detector_config": detector_config,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content
        alert_id = response.json()["id"]
        url = f"/api/projects/{self.team.id}/alerts/{alert_id}"
        ongoing_config = {"type": "TrendsAlertConfig", "series_index": 0, "check_ongoing_interval": True}
        AlertConfiguration.objects.filter(id=alert_id).update(config=ongoing_config)

        if detector_config is None:
            refused = self.client.patch(url, {"config": ongoing_config}, format="json")
            assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content

        disabled = self.client.patch(url, {"enabled": False}, format="json")
        assert disabled.status_code == status.HTTP_200_OK, disabled.content
        saved = AlertConfiguration.objects.get(id=alert_id)
        assert saved.enabled is False
        assert (saved.config or {}).get("check_ongoing_interval") is flag_kept

    def setUp(self):
        super().setUp()
        self.default_insight_data: dict[str, Any] = {
            "query": self.trends_insight_query(trendsFilter={"display": "BoldNumber"}),
        }
        self.insight = self.client.post(f"/api/projects/{self.team.id}/insights", data=self.default_insight_data).json()

    def _keep_the_team_on_insight(self) -> None:
        create_insight_alert(self.team, name="Kept on insight", enabled=False)

    def test_validate_uses_loaded_alert_without_refetching(self) -> None:
        alert = create_insight_alert(self.team, created_by=self.user)
        serializer = AlertSerializer(
            instance=alert,
            context={
                "get_team": lambda: self.team,
                "request": mock.Mock(user=self.user, successful_authenticator=None),
            },
        )
        with self.assertNumQueries(0):
            assert serializer.validate({"name": "Renamed alert"}) == {"name": "Renamed alert"}

        alert.config = {"type": "TrendsAlertConfig", "series_index": 99}
        with self.assertNumQueries(0), pytest.raises(serializers.ValidationError):
            serializer.validate({"name": "Renamed alert"})

    def test_create_and_delete_alert(self) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [
                self.user.id,
            ],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "alert name",
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "calculation_interval": "daily",
        }
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)

        expected_alert_json = {
            "calculation_interval": "daily",
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "created_at": mock.ANY,
            "created_by": mock.ANY,
            "enabled": True,
            "id": mock.ANY,
            "insight": mock.ANY,
            "insight_display_name": mock.ANY,
            "llm_detector_available": None,
            "pagerduty_available": False,
            "destination_count": 0,
            "insight_short_id": mock.ANY,
            "last_notified_at": None,
            "name": "alert name",
            "subscribed_users": mock.ANY,
            "state": "Not firing",
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "detector_config": None,
            "evaluation_delay_intervals": 0,
            "threshold": {
                "configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}},
                "created_at": mock.ANY,
                "id": mock.ANY,
                "name": "",
            },
            "last_checked_at": None,
            "next_check_at": None,
            "snoozed_until": None,
            "skip_weekend": False,
            "schedule_restriction": None,
            "schedule_start_time": None,
            "last_value": None,
            "investigation_agent_enabled": False,
            "investigation_gates_notifications": False,
            "investigation_inconclusive_action": "notify",
            "managed_via": {},
        }
        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json() == expected_alert_json

        alerts = self.client.get(f"/api/projects/{self.team.id}/alerts?insight={self.insight['id']}")
        assert alerts.json()["results"] == [{**expected_alert_json, "checks": []}]

        alert_id = response.json()["id"]
        self.client.delete(f"/api/projects/{self.team.id}/alerts/{alert_id}")

        alerts = self.client.get(f"/api/projects/{self.team.id}/alerts?insight={self.insight['id']}")
        assert len(alerts.json()["results"]) == 0

    def test_alert_rejects_insight_without_viewer_access(self) -> None:
        # Alert write access must not let a user reference an insight they can't view — otherwise
        # they could exfiltrate a restricted insight's results via notifications / check history.
        def deny_insight(obj=None, *args, **kwargs) -> bool:
            return type(obj).__name__ != "Insight"

        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "alert name",
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "calculation_interval": "daily",
        }
        # An alert created while access is allowed, so we can test the insight-swap update vector.
        alert_id = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()["id"]

        with mock.patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_object",
            side_effect=deny_insight,
        ):
            create = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)
            update = self.client.patch(
                f"/api/projects/{self.team.id}/alerts/{alert_id}", {"insight": self.insight["id"]}
            )
            simulate = self.client.post(
                f"/api/projects/{self.team.id}/alerts/simulate/",
                {"insight": self.insight["id"], "detector_config": {"type": "zscore", "threshold": 0.9}},
            )

        for response in (create, update, simulate):
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert "access to this insight" in str(response.json())

    def test_existing_alert_hidden_when_insight_viewer_access_is_lost(self) -> None:
        # An existing alert must not outlive viewer access to its linked insight: otherwise its
        # check history (breaching rows / values) leaks on read, and a PATCH that omits `insight`
        # bypasses the create-time check. The queryset gate hides it from list, retrieve, update, and delete.
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "alert name",
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "calculation_interval": "daily",
        }
        alert_id = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()["id"]

        # Deny viewer access to every insight by emptying the viewable-insight queryset.
        with mock.patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.filter_queryset_by_access_level",
            side_effect=lambda queryset, *args, **kwargs: queryset.none(),
        ):
            retrieve = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert_id}")
            listed = self.client.get(f"/api/projects/{self.team.id}/alerts")
            update = self.client.patch(f"/api/projects/{self.team.id}/alerts/{alert_id}", {"name": "renamed"})
            delete = self.client.delete(f"/api/projects/{self.team.id}/alerts/{alert_id}")

        assert retrieve.status_code == status.HTTP_404_NOT_FOUND, retrieve.content
        assert update.status_code == status.HTTP_404_NOT_FOUND, update.content
        assert delete.status_code == status.HTTP_404_NOT_FOUND, delete.content
        assert [a["id"] for a in listed.json()["results"]] == []

    def test_create_threshold_alert_rejects_empty_bounds(self) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "alert name",
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {}}},
            "calculation_interval": "daily",
        }
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "At least one threshold bound" in str(response.json())

    @parameterized.expand(
        [
            ("alert_name", "a" * 256, ""),
            ("threshold_name", "alert name", "a" * 256),
        ]
    )
    def test_create_alert_rejects_over_long_name(self, _name: str, alert_name: str, threshold_name: str) -> None:
        # Over-long names used to sail past validation and 500 on the Postgres write
        # (value too long for varchar(255)); the serializer must reject them with a 400.
        creation_request: dict[str, Any] = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": alert_name,
            "threshold": {
                "name": threshold_name,
                "configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}},
            },
            "calculation_interval": "daily",
        }

        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_patch_alert_rejects_over_long_name(self) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "alert name",
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "calculation_interval": "daily",
        }
        alert_id = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()["id"]
        response = self.client.patch(f"/api/projects/{self.team.id}/alerts/{alert_id}", {"name": "a" * 256})
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_patch_legacy_empty_bounds_alert_without_touching_threshold(self) -> None:
        threshold = Threshold.objects.create(
            team=self.team,
            insight_id=self.insight["id"],
            configuration={"type": InsightThresholdType.ABSOLUTE, "bounds": {}},
        )
        alert = AlertConfiguration.objects.create(
            team=self.team,
            insight_id=self.insight["id"],
            name="legacy no-op",
            condition={"type": AlertConditionType.ABSOLUTE_VALUE},
            config={"type": "TrendsAlertConfig", "series_index": 0},
            threshold=threshold,
            calculation_interval=AlertCalculationInterval.DAILY,
            enabled=True,
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert.id}",
            {"enabled": False},
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        alert.refresh_from_db()
        assert alert.enabled is False

    def test_patch_empty_threshold_bounds_rejected(self) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "alert name",
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "calculation_interval": "daily",
        }
        alert_id = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()["id"]
        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert_id}",
            {"threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {}}}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "At least one threshold bound" in str(response.json())

    def test_incorrect_creation(self) -> None:
        creation_request = {
            "subscribed_users": [
                self.user.id,
            ],
            "threshold": {"configuration": {}},
            "name": "alert name",
        }
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

        another_team = Team.objects.create(
            organization=self.organization,
            api_token=self.CONFIG_API_TOKEN + "2",
        )
        another_team_insight = self.client.post(
            f"/api/projects/{another_team.id}/insights", data=self.default_insight_data
        ).json()
        creation_request = {
            "insight": str(another_team_insight["id"]),
            "subscribed_users": [
                self.user.id,
            ],
            "threshold": {"configuration": {}},
            "name": "alert name",
        }
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_and_list_alert(self) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [
                self.user.id,
            ],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert name",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()

        list = self.client.get(f"/api/projects/{self.team.id}/alerts?insight={self.insight['id']}")
        assert list.status_code == status.HTTP_200_OK
        results = list.json()["results"]
        assert len(results) == 1
        assert results[0]["id"] == alert["id"]

        list_for_another_insight = self.client.get(
            f"/api/projects/{self.team.id}/alerts?insight={self.insight['id'] + 1}"
        )
        assert list_for_another_insight.status_code == status.HTTP_200_OK
        assert len(list_for_another_insight.json()["results"]) == 0

    @parameterized.expand(
        [
            ("default_limit", 8, "", 5),
            ("explicit_limit", 10, "?checks_limit=3", 3),
            ("capped_at_max", 3, "?checks_limit=9999", 3),
            ("negative_clamped_to_1", 5, "?checks_limit=-5", 1),
            ("zero_clamped_to_1", 5, "?checks_limit=0", 1),
            ("invalid_falls_back_to_default", 5, "?checks_limit=abc", 5),
        ]
    )
    def test_retrieve_checks_limit_behaviour(
        self, _name: str, total_checks: int, query_param: str, expected_count: int
    ) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "checks limit test",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        alert_obj = AlertConfiguration.objects.get(id=alert["id"])

        for i in range(total_checks):
            AlertCheck.objects.create(
                alert_configuration=alert_obj,
                calculated_value=float(i),
                state=AlertState.NOT_FIRING,
            )

        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}{query_param}")
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert len(body["checks"]) == expected_count
        assert body["checks_total"] == total_checks

    @parameterized.expand(
        [
            ("email_unavailable", "Email delivery is unavailable."),
            ("invalid_configuration", "AI data processing consent was withdrawn for this project."),
            ("llm_detector_unavailable", "The AI detector could not complete this check."),
        ]
    )
    def test_retrieve_check_includes_allowlisted_error_code(self, code: str, message: str) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "error code test",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        alert_obj = AlertConfiguration.objects.get(id=alert["id"])
        AlertCheck.objects.create(
            alert_configuration=alert_obj,
            calculated_value=None,
            state=AlertState.ERRORED,
            error={"code": code, "message": message},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["checks"][0]["error"] == {"code": code, "message": message}

    def test_retrieve_check_hides_internal_error_message(self) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "internal error test",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        alert_obj = AlertConfiguration.objects.get(id=alert["id"])
        AlertCheck.objects.create(
            alert_configuration=alert_obj,
            calculated_value=None,
            state=AlertState.ERRORED,
            error={"message": "ClickHouse failed to connect to internal.example.com"},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["checks"][0]["error"] == {
            "message": "This alert encountered an error. Check the alert configuration and try again."
        }

    @parameterized.expand(
        [
            ("returns_newest_slice_first", 3, 0, [7.0, 6.0, 5.0]),
            ("skips_newest_for_next_page", 3, 3, [4.0, 3.0, 2.0]),
            ("negative_offset_clamped_to_first_page", 2, -1, [7.0, 6.0]),
        ]
    )
    def test_retrieve_checks_offset_pagination(
        self, _label: str, checks_limit: int, checks_offset: int, expected_values: list[float]
    ) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "checks offset test",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        alert_obj = AlertConfiguration.objects.get(id=alert["id"])

        now = datetime.now(UTC)
        for i in range(8):
            check = AlertCheck.objects.create(
                alert_configuration=alert_obj,
                calculated_value=float(i),
                state=AlertState.NOT_FIRING,
            )
            AlertCheck.objects.filter(id=check.id).update(created_at=now - timedelta(seconds=8 - i))

        response = self.client.get(
            f"/api/projects/{self.team.id}/alerts/{alert['id']}"
            f"?checks_limit={checks_limit}&checks_offset={checks_offset}"
        )
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["checks_total"] == 8
        assert [c["calculated_value"] for c in body["checks"]] == expected_values

    def test_retrieve_checks_with_date_from(self) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "checks date test",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        alert_obj = AlertConfiguration.objects.get(id=alert["id"])

        now = datetime.now(UTC)
        # Create 3 old checks (2 days ago) and 2 recent checks (now)
        for i in range(3):
            check = AlertCheck.objects.create(
                alert_configuration=alert_obj,
                calculated_value=float(i),
                state=AlertState.NOT_FIRING,
            )
            AlertCheck.objects.filter(id=check.id).update(created_at=now - timedelta(hours=48 + i))

        for i in range(2):
            AlertCheck.objects.create(
                alert_configuration=alert_obj,
                calculated_value=float(10 + i),
                state=AlertState.NOT_FIRING,
            )

        # Without date_from — returns last 5 (all of them)
        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}")
        assert len(response.json()["checks"]) == 5
        assert response.json()["checks_total"] == 5

        # With date_from=-24h — only the 2 recent checks
        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}?checks_date_from=-24h")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["checks_total"] == 2
        checks = response.json()["checks"]
        assert len(checks) == 2
        for check in checks:
            assert check["calculated_value"] >= 10.0

    def test_retrieve_checks_with_date_from_and_date_to(self) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "checks window test",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        alert_obj = AlertConfiguration.objects.get(id=alert["id"])

        now = datetime.now(UTC)
        # Create checks at different times: 3 days ago, 2 days ago, 1 day ago, now
        times_and_values = [
            (now - timedelta(hours=72), 1.0),
            (now - timedelta(hours=48), 2.0),
            (now - timedelta(hours=24), 3.0),
            (now, 4.0),
        ]
        for created_at, value in times_and_values:
            check = AlertCheck.objects.create(
                alert_configuration=alert_obj,
                calculated_value=value,
                state=AlertState.NOT_FIRING,
            )
            AlertCheck.objects.filter(id=check.id).update(created_at=created_at)

        # Window from 4 days ago to 12 hours ago — should get checks with values 1.0, 2.0, 3.0 but not 4.0
        response = self.client.get(
            f"/api/projects/{self.team.id}/alerts/{alert['id']}?checks_date_from=-4d&checks_date_to=-12h"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["checks_total"] == 3
        checks = response.json()["checks"]
        assert len(checks) == 3
        values = [c["calculated_value"] for c in checks]
        assert 4.0 not in values

    @parameterized.expand(
        [
            (
                "recorded_email_composed_as_accepted",
                {"users": ["a@example.com"], "destinations": []},
                [
                    {
                        "channel": "email",
                        "target": "a@example.com",
                        "status": "accepted",
                        "at": "2026-08-11T00:00:00+00:00",
                        "display_label": "Email: a@example.com",
                    }
                ],
                True,
            ),
            (
                "row_predating_receipts_is_null_but_still_notified",
                {"users": ["a@example.com"]},
                None,
                True,
            ),
            (
                "hog_function_only_delivery_keeps_truthful_yes",
                {
                    "users": [],
                    "destinations": [
                        {
                            "channel": "hog_function",
                            "target": "Slack #eng-alerts",
                            "target_id": "hf-1",
                            "template": "slack",
                            "status": "accepted",
                            "at": "2026-08-11T00:00:00+00:00",
                        }
                    ],
                },
                [
                    {
                        "channel": "hog_function",
                        "target": "Slack #eng-alerts",
                        "target_id": "hf-1",
                        "template": "slack",
                        "status": "accepted",
                        "at": "2026-08-11T00:00:00+00:00",
                        "display_label": "Slack #eng-alerts",
                    }
                ],
                True,
            ),
            (
                "combined_email_and_destination_row",
                {
                    "users": ["a@example.com"],
                    "destinations": [
                        {
                            "channel": "hog_function",
                            "target": "Slack #eng-alerts",
                            "target_id": "hf-1",
                            "template": "slack",
                            "status": "accepted",
                            "at": "2026-08-11T00:00:00+00:00",
                        }
                    ],
                },
                [
                    {
                        "channel": "email",
                        "target": "a@example.com",
                        "status": "accepted",
                        "at": "2026-08-11T00:00:00+00:00",
                        "display_label": "Email: a@example.com",
                    },
                    {
                        "channel": "hog_function",
                        "target": "Slack #eng-alerts",
                        "target_id": "hf-1",
                        "template": "slack",
                        "status": "accepted",
                        "at": "2026-08-11T00:00:00+00:00",
                        "display_label": "Slack #eng-alerts",
                    },
                ],
                True,
            ),
            (
                "non_slack_destinations_carry_an_id_suffix",
                {
                    "users": [],
                    "destinations": [
                        {
                            "channel": "hog_function",
                            "target": "Discord",
                            "target_id": "hf-aaaa4f2a",
                            "template": "discord",
                            "status": "accepted",
                            "at": "2026-08-11T00:00:00+00:00",
                        },
                        {
                            "channel": "hog_function",
                            "target": "Webhook example.com",
                            "target_id": "hf-bbbb9b17",
                            "template": "webhook",
                            "status": "accepted",
                            "at": "2026-08-11T00:00:00+00:00",
                        },
                        {
                            "channel": "hog_function",
                            "target": "Slack #eng-alerts",
                            "target_id": "hf-cccc0000",
                            "template": "slack",
                            "status": "accepted",
                            "at": "2026-08-11T00:00:00+00:00",
                        },
                    ],
                },
                [
                    {
                        "channel": "hog_function",
                        "target": "Discord",
                        "target_id": "hf-aaaa4f2a",
                        "template": "discord",
                        "status": "accepted",
                        "at": "2026-08-11T00:00:00+00:00",
                        "display_label": "Discord · 4f2a",
                    },
                    {
                        "channel": "hog_function",
                        "target": "Webhook example.com",
                        "target_id": "hf-bbbb9b17",
                        "template": "webhook",
                        "status": "accepted",
                        "at": "2026-08-11T00:00:00+00:00",
                        "display_label": "Webhook example.com · 9b17",
                    },
                    {
                        "channel": "hog_function",
                        "target": "Slack #eng-alerts",
                        "target_id": "hf-cccc0000",
                        "template": "slack",
                        "status": "accepted",
                        "at": "2026-08-11T00:00:00+00:00",
                        "display_label": "Slack #eng-alerts",
                    },
                ],
                True,
            ),
            (
                "nothing_recorded_is_null",
                {},
                None,
                False,
            ),
        ]
    )
    def test_alert_check_deliveries_field(
        self,
        _name: str,
        targets_notified: dict,
        expected_deliveries: list[dict] | None,
        expected_targets_notified: bool,
    ) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "deliveries field test",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        check = AlertCheck.objects.create(
            alert_configuration_id=alert["id"],
            targets_notified=targets_notified,
            notification_sent_at=datetime(2026, 8, 11, 0, 0, tzinfo=UTC) if targets_notified else None,
            state=AlertState.FIRING,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}")
        serialized = next(c for c in response.json()["checks"] if c["id"] == str(check.id))
        assert serialized["deliveries"] == expected_deliveries
        assert serialized["targets_notified"] is expected_targets_notified

    @parameterized.expand(
        [
            ("first_alert_on_insight", "insight", "invalid_input"),
            ("first_alert_only_on_the_platform", "platform_only", "invalid_input"),
            ("copy_of_a_deleted_alert", "copy_of_a_deleted_row", None),
        ]
    )
    def test_alert_limit(self, _name: str, first: str, refused_code: str | None) -> None:
        with mock.patch(
            "products.alerts.backend.presentation.views.alert.AlertConfiguration.ALERTS_ALLOWED_ON_FREE_TIER"
        ) as alert_limit:
            alert_limit.__get__ = mock.Mock(return_value=1)

            creation_request = {
                "insight": self.insight["id"],
                "subscribed_users": [
                    self.user.id,
                ],
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
                "name": "alert name",
            }
            if first == "insight":
                self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)
            else:
                with team_scope(self.team.id):
                    platform_testing.create_configuration(
                        team_id=self.team.id,
                        name="alert name",
                        source_kind="insight",
                        source_config={},
                        check_interval_minutes=60,
                        owner="platform" if first == "platform_only" else "source",
                        legacy_configuration_id=uuid4() if first == "copy_of_a_deleted_row" else None,
                    )

            alert_2 = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()

            assert alert_2.get("code") == refused_code

    @parameterized.expand(
        [
            ("alert_count", "check_alert_limit", "alert"),
            ("real_time_count", "real_time_alert_validation_error", "calculation_interval"),
        ]
    )
    def test_a_create_another_create_overtook_after_validation_is_refused_under_the_lock(
        self, _name: str, limit_check: str, field: str
    ) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert name",
        }
        # Validation sees room; by the time the create holds the lock, another create took it.
        with mock.patch.object(AlertConfiguration, limit_check, side_effect=[None, "Your plan's limit is reached."]):
            response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)

        assert response.status_code == 400, response.json()
        assert response.json()["attr"] == field
        assert not AlertConfiguration.objects.filter(team=self.team).exists()

    @contextmanager
    def _insight_cleanup_runs(self) -> Iterator[None]:
        async def start(inputs: NativeCleanupInputs) -> None:
            for configuration_id in native_alert_ids(inputs):
                delete_native_alert(inputs.team_id, configuration_id)

        with (
            mock.patch("products.alerts.backend.platform_native_cleanup._start", side_effect=start),
            self.captureOnCommitCallbacks(execute=True),
        ):
            yield

    def test_alert_is_deleted_on_insight_update(self) -> None:
        another_insight = self.client.post(
            f"/api/projects/{self.team.id}/insights", data=self.default_insight_data
        ).json()
        creation_request = {
            "insight": another_insight["id"],
            "subscribed_users": [
                self.user.id,
            ],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert name",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()

        updated_insight = deepcopy(self.default_insight_data)
        updated_insight["query"]["series"][0]["event"] = "$anotherEvent"
        self.client.patch(
            f"/api/projects/{self.team.id}/insights/{another_insight['id']}",
            data=updated_insight,
        ).json()

        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}")
        # alerts should not be deleted if the new insight version supports alerts
        assert response.status_code == status.HTTP_200_OK

        insight_without_alert_support = deepcopy(self.default_insight_data)
        insight_without_alert_support["query"] = {"kind": "EventsQuery", "select": ["*"]}
        with self._insight_cleanup_runs():
            self.client.patch(
                f"/api/projects/{self.team.id}/insights/{another_insight['id']}",
                data=insight_without_alert_support,
            ).json()

        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            ("soft_delete", True),
            ("bulk_delete", True),
            ("query_that_cannot_alert", True),
            ("soft_delete_with_temporal_down", False),
        ]
    )
    def test_an_alert_with_no_insight_row_goes_with_its_insight(self, path: str, temporal_up: bool) -> None:
        insight = self.client.post(f"/api/projects/{self.team.id}/insights", data=self.default_insight_data).json()
        with team_scope(self.team.id):
            native, kept = (
                platform_testing.create_configuration(
                    team_id=self.team.id,
                    name="native",
                    source_kind="insight",
                    source_config={"insight_id": insight_id},
                    check_interval_minutes=60,
                    owner="platform",
                    legacy_configuration_id=None,
                )
                for insight_id in (insight["id"], self.insight["id"])
            )
            platform_testing.start_firing(native.id, team_id=self.team.id, at=datetime(2026, 1, 1, tzinfo=UTC))
        destination = HogFunction.objects.create(
            team=self.team,
            type="internal_destination",
            name="Slack",
            hog="return event",
            enabled=True,
            filters={
                "source": "internal-events",
                "events": [
                    {"id": "$insight_alert_firing", "type": "events"},
                    {"id": INSIGHT_EVENT_IDS_BY_INCIDENT_ACTION["resolve"], "type": "events"},
                ],
                "properties": [{"key": "alert_id", "value": str(native.id), "operator": "exact", "type": "event"}],
            },
        )
        resolves: list[tuple[str, str, bool]] = []

        def emit(*, alert_id: str, events: list[Any], **_: Any) -> None:
            destination_kept = not HogFunction.objects.get(id=destination.id).deleted
            resolves.extend((alert_id, event.event_name, destination_kept) for event in events)

        started: list[NativeCleanupInputs] = []

        async def start(inputs: NativeCleanupInputs) -> None:
            if not temporal_up:
                raise ConnectionError("Temporal is unreachable")
            started.append(inputs)
            # What the workflow's activities run.
            for configuration_id in native_alert_ids(inputs):
                delete_native_alert(inputs.team_id, configuration_id)

        with (
            mock.patch("products.alerts.backend.platform_native_cleanup._start", side_effect=start),
            mock.patch("products.alerts.backend.platform_alert_legacy_events.emit_alert_internal_events", emit),
            self.captureOnCommitCallbacks(execute=True),
        ):
            if path.startswith("soft_delete"):
                self.client.patch(f"/api/projects/{self.team.id}/insights/{insight['id']}", {"deleted": True})
            elif path == "bulk_delete":
                self.client.post(
                    f"/api/environments/{self.team.id}/insights/bulk_delete/", {"ids": [insight["id"]]}, format="json"
                )
            else:
                unalertable = {**deepcopy(self.default_insight_data), "query": {"kind": "EventsQuery", "select": ["*"]}}
                self.client.patch(f"/api/projects/{self.team.id}/insights/{insight['id']}", data=unalertable)

        with team_scope(self.team.id):
            remaining = list_configurations(
                team_id=self.team.id,
                source_kinds=["insight"],
                limit=10,
                offset=0,
                configuration_ids=[native.id, kept.id],
            )
        destination.refresh_from_db()
        assert ({view.id for view in remaining.configurations}, destination.deleted) == ({kept.id}, True)
        assert resolves == [(str(native.id), INSIGHT_EVENT_IDS_BY_INCIDENT_ACTION["resolve"], True)]
        expected_start = [NativeCleanupInputs(team_id=self.team.id, insight_ids=(insight["id"],))]
        assert started == (expected_start if temporal_up else [])

    def test_hogql_alert_survives_insight_update_and_is_listed_on_insight(self) -> None:
        hogql_insight_data: dict[str, Any] = {
            "query": {
                "kind": "DataVisualizationNode",
                "source": {"kind": "HogQLQuery", "query": "select count() from events"},
            },
        }
        hogql_insight = self.client.post(f"/api/projects/{self.team.id}/insights", data=hogql_insight_data).json()

        alert = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            {
                "insight": hogql_insight["id"],
                "subscribed_users": [self.user.id],
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "HogQLAlertConfig", "evaluation": "last_row"},
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
                "name": "sql alert",
            },
        ).json()

        # The insight response must list the alert inline — the UI trusts this list on reload.
        insight_response = self.client.get(f"/api/projects/{self.team.id}/insights/{hogql_insight['id']}").json()
        assert [a["id"] for a in insight_response["alerts"]] == [alert["id"]]

        # Updating the insight while it stays SQL-backed must not cascade-delete the alert.
        updated = deepcopy(hogql_insight_data)
        updated["query"]["source"]["query"] = "select count() + 1 from events"
        self.client.patch(f"/api/projects/{self.team.id}/insights/{hogql_insight['id']}", data=updated)
        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}")
        assert response.status_code == status.HTTP_200_OK

        # Changing to a kind that cannot carry alerts still cascades.
        with self._insight_cleanup_runs():
            self.client.patch(
                f"/api/projects/{self.team.id}/insights/{hogql_insight['id']}",
                data={"query": {"kind": "EventsQuery", "select": ["*"]}},
            )
        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_alert_survives_switch_between_alertable_kinds(self) -> None:
        # Switching the insight to a different alertable kind (trends -> SQL) leaves the alert's config
        # mismatched, but the alert is NOT deleted: the check cycle re-validates against the current
        # query and auto-disables + notifies on mismatch (covered by the validation/auto-disable tests),
        # so the alert and its history survive the edit and the user can reconfigure it.
        trends_insight = self.client.post(
            f"/api/projects/{self.team.id}/insights", data=self.default_insight_data
        ).json()
        alert_id = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            {
                "insight": trends_insight["id"],
                "subscribed_users": [self.user.id],
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
                "name": "trends alert",
            },
        ).json()["id"]

        # Switch the insight from trends to SQL — a different alertable kind.
        self.client.patch(
            f"/api/projects/{self.team.id}/insights/{trends_insight['id']}",
            data={
                "query": {
                    "kind": "DataVisualizationNode",
                    "source": {"kind": "HogQLQuery", "query": "select count() from events"},
                }
            },
        )
        assert self.client.get(f"/api/projects/{self.team.id}/alerts/{alert_id}").status_code == status.HTTP_200_OK

    def test_alert_is_deleted_on_insight_soft_delete(self) -> None:
        self._keep_the_team_on_insight()
        another_insight = self.client.post(
            f"/api/projects/{self.team.id}/insights", data=self.default_insight_data
        ).json()
        creation_request = {
            "insight": another_insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert name",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        alert_id = alert["id"]

        linked_hog_function = HogFunction.objects.create(
            team=self.team,
            name="Slack notification for alert",
            type="internal_destination",
            hog="return 1",
            enabled=True,
            filters={
                "events": [{"id": "$insight_alert_firing", "type": "events"}],
                "properties": [{"key": "alert_id", "value": alert_id, "operator": "exact", "type": "event"}],
            },
        )

        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{another_insight['id']}",
            data={"deleted": True},
        )
        assert patch_response.status_code == status.HTTP_200_OK

        response = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert_id}")
        assert response.status_code == status.HTTP_404_NOT_FOUND

        linked_hog_function.refresh_from_db()
        assert linked_hog_function.deleted is True
        assert linked_hog_function.enabled is False

    def test_delete_alert_cleans_up_hog_functions(self) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert name",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        alert_id = alert["id"]

        linked_hog_function = HogFunction.objects.create(
            team=self.team,
            name="Slack notification for alert",
            type="internal_destination",
            hog="return 1",
            enabled=True,
            filters={
                "events": [{"id": "$insight_alert_firing", "type": "events"}],
                "properties": [{"key": "alert_id", "value": alert_id, "operator": "exact", "type": "event"}],
            },
        )
        unrelated_hog_function = HogFunction.objects.create(
            team=self.team,
            name="Unrelated destination",
            type="internal_destination",
            hog="return 1",
            enabled=True,
            filters={
                "events": [{"id": "$insight_alert_firing", "type": "events"}],
                "properties": [{"key": "alert_id", "value": "some-other-id", "operator": "exact", "type": "event"}],
            },
        )

        self.client.delete(f"/api/projects/{self.team.id}/alerts/{alert_id}")

        linked_hog_function.refresh_from_db()
        assert linked_hog_function.deleted is True
        assert linked_hog_function.enabled is False

        unrelated_hog_function.refresh_from_db()
        assert unrelated_hog_function.deleted is False
        assert unrelated_hog_function.enabled is True

    def test_snooze_alert(self) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [
                self.user.id,
            ],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert name",
            "state": AlertState.FIRING,
        }

        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        assert alert["state"] == AlertState.NOT_FIRING

        alert = AlertConfiguration.objects.get(pk=alert["id"])
        alert.state = AlertState.FIRING
        alert.save()

        firing_alert = AlertConfiguration.objects.get(pk=alert.id)
        assert firing_alert.state == AlertState.FIRING

        resolved_alert = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{firing_alert.id}", {"snoozed_until": datetime.now()}
        ).json()
        assert resolved_alert["state"] == AlertState.SNOOZED

        # should also create a new alert check with resolution
        check = AlertCheck.objects.filter(alert_configuration=firing_alert.id).latest("created_at")
        assert check.state == AlertState.SNOOZED

        self.client.patch(f"/api/projects/{self.team.id}/alerts/{firing_alert.id}", {"enabled": False})
        disabled_and_snoozed_alert = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{firing_alert.id}",
            {"snoozed_until": datetime.now()},
        ).json()
        assert disabled_and_snoozed_alert["enabled"] is False
        assert disabled_and_snoozed_alert["state"] == AlertState.NOT_FIRING
        disabled_check = AlertCheck.objects.filter(alert_configuration=firing_alert.id).latest("created_at")
        assert disabled_check.state == AlertState.NOT_FIRING

        enabled_and_snoozed_alert = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{firing_alert.id}",
            {"enabled": True, "snoozed_until": "1d"},
        ).json()
        assert enabled_and_snoozed_alert["enabled"] is True
        assert enabled_and_snoozed_alert["state"] == AlertState.SNOOZED

        snoozed_alert = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{firing_alert.id}",
            {"snoozed_until": datetime.now()},
        ).json()
        assert snoozed_alert["state"] == AlertState.SNOOZED

        edited_snoozed_alert = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{firing_alert.id}",
            {"threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 200}}}},
        ).json()
        assert edited_snoozed_alert["state"] == AlertState.NOT_FIRING

        edited_and_snoozed_alert = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{firing_alert.id}",
            {
                "snoozed_until": "1d",
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 300}}},
            },
        ).json()
        assert edited_and_snoozed_alert["state"] == AlertState.SNOOZED

    @parameterized.expand(
        [
            (
                "invalid_condition",
                {"condition": {"type": "bogus"}, "config": {"type": "TrendsAlertConfig", "series_index": 0}},
                "invalid condition",
            ),
            (
                "missing_config_type",
                {"condition": {"type": AlertConditionType.ABSOLUTE_VALUE}, "config": {"series_index": 0}},
                "unsupported alert config type",
            ),
            (
                "relative_condition_on_pie_chart",
                {
                    "condition": {"type": AlertConditionType.RELATIVE_INCREASE},
                    "config": {"type": "TrendsAlertConfig", "series_index": 0},
                },
                "not compatible with non time series",
            ),
            (
                "detector_on_non_time_series",
                {
                    "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                    "config": {"type": "TrendsAlertConfig", "series_index": 0},
                    "detector_config": {"type": "zscore", "threshold": 0.95, "window": 30},
                },
                "anomaly detection isn't supported for non time series trends",
            ),
            (
                "absolute_with_percentage_threshold",
                {
                    "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                    "config": {"type": "TrendsAlertConfig", "series_index": 0},
                    "threshold": {"configuration": {"type": InsightThresholdType.PERCENTAGE, "bounds": {"upper": 100}}},
                },
                "absolute value alerts require an absolute threshold",
            ),
        ]
    )
    def test_create_alert_rejects_invalid_config(self, _name, overrides, expected_error_fragment):
        pie_insight_data = deepcopy(self.default_insight_data)
        pie_insight_data["query"]["trendsFilter"]["display"] = "ActionsPie"
        pie_insight = self.client.post(f"/api/projects/{self.team.id}/insights", data=pie_insight_data).json()

        creation_request = {
            "insight": pie_insight["id"],
            "subscribed_users": [self.user.id],
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert name",
            **overrides,
        }
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert expected_error_fragment in response.json()["detail"].lower()

    def test_create_alert_rejects_an_insight_the_query_runner_cannot_run(self) -> None:
        seriesless_insight_data = deepcopy(self.default_insight_data)
        seriesless_insight_data["query"]["series"] = []
        seriesless_insight = self.client.post(
            f"/api/projects/{self.team.id}/insights", data=seriesless_insight_data
        ).json()

        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            {
                "insight": seriesless_insight["id"],
                "subscribed_users": [self.user.id],
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
                "name": "alert name",
                "calculation_interval": "daily",
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "require at least one series" in response.json()["detail"]

    @parameterized.expand(
        [
            (
                "invalid_condition_via_patch",
                {"condition": {"type": "bogus"}},
                "invalid condition",
            ),
            (
                "missing_config_type_via_patch",
                {"config": {"series_index": 0}},
                "unsupported alert config type",
            ),
            (
                "absolute_with_percentage_threshold_via_patch",
                {
                    "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                    "threshold": {"configuration": {"type": InsightThresholdType.PERCENTAGE, "bounds": {"upper": 100}}},
                },
                "absolute value alerts require an absolute threshold",
            ),
        ]
    )
    def test_patch_alert_rejects_invalid_config(self, _name, overrides, expected_error_fragment):
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert name",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        assert "id" in alert, alert

        response = self.client.patch(f"/api/projects/{self.team.id}/alerts/{alert['id']}", overrides)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert expected_error_fragment in str(response.content).lower()

    def test_patch_alert_rejects_detector_for_non_time_series(self) -> None:
        pie_insight_data = deepcopy(self.default_insight_data)
        pie_insight_data["query"]["trendsFilter"]["display"] = "ActionsPie"
        pie_insight = self.client.post(f"/api/projects/{self.team.id}/insights", data=pie_insight_data).json()

        alert = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            {
                "insight": pie_insight["id"],
                "subscribed_users": [self.user.id],
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
                "name": "alert name",
            },
        ).json()
        assert "id" in alert, alert

        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert['id']}",
            {"detector_config": {"type": "zscore", "threshold": 0.95, "window": 30}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "anomaly detection isn't supported for non time series trends" in response.json()["detail"].lower()

    @parameterized.expand(
        [
            (
                "null_interval_rejected",
                {"calculation_interval": None},
                status.HTTP_400_BAD_REQUEST,
                "weekly",
                None,
                False,
            ),
            (
                "omitted_interval_preserves_existing",
                {"name": "renamed alert"},
                status.HTTP_200_OK,
                "weekly",
                "renamed alert",
                False,
            ),
            (
                "updated_interval_applied",
                {"calculation_interval": "hourly"},
                status.HTTP_200_OK,
                "hourly",
                "alert name",
                True,
            ),
            (
                "unchanged_interval_preserves_schedule",
                {"calculation_interval": "weekly"},
                status.HTTP_200_OK,
                "weekly",
                "alert name",
                False,
            ),
            (
                "condition_change_resets_schedule",
                {
                    "condition": {"type": AlertConditionType.RELATIVE_INCREASE},
                    "threshold": {"configuration": {"type": InsightThresholdType.PERCENTAGE, "bounds": {"upper": 100}}},
                },
                status.HTTP_200_OK,
                "weekly",
                "alert name",
                True,
            ),
            (
                "config_change_resets_schedule",
                {"config": {"type": "TrendsAlertConfig", "series_index": 0, "check_ongoing_interval": True}},
                status.HTTP_200_OK,
                "weekly",
                "alert name",
                True,
            ),
            (
                "skip_weekend_change_resets_schedule",
                {"skip_weekend": True},
                status.HTTP_200_OK,
                "weekly",
                "alert name",
                True,
            ),
        ]
    )
    def test_patch_calculation_interval(
        self,
        _name: str,
        patch_payload: dict[str, Any],
        expected_status: int,
        expected_interval: str,
        expected_name: str | None,
        clears_next_check: bool,
    ) -> None:
        self._keep_the_team_on_insight()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert name",
            "calculation_interval": "weekly",
        }
        if "condition" in patch_payload:
            time_series_insight_data = deepcopy(self.default_insight_data)
            time_series_insight_data["query"]["trendsFilter"] = {"display": "ActionsLineGraph"}
            creation_request["insight"] = self.client.post(
                f"/api/projects/{self.team.id}/insights", data=time_series_insight_data
            ).json()["id"]
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        assert alert["calculation_interval"] == "weekly"
        scheduled_check = datetime(2027, 1, 1, tzinfo=UTC)
        AlertConfiguration.objects.filter(id=alert["id"]).update(next_check_at=scheduled_check)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert['id']}",
            patch_payload,
            content_type="application/json",
        )
        assert response.status_code == expected_status, response.content
        if expected_status == status.HTTP_200_OK:
            assert response.json()["calculation_interval"] == expected_interval
            assert response.json()["name"] == expected_name

        persisted_alert = AlertConfiguration.objects.get(id=alert["id"])
        if clears_next_check:
            assert persisted_alert.next_check_at is not None
            assert persisted_alert.next_check_at <= datetime.now(UTC)
        else:
            assert persisted_alert.next_check_at == scheduled_check

    @parameterized.expand(
        [
            ("real_time", "real_time", "2026-03-18T09:35:00+00:00"),
            ("every_15_minutes", "every_15_minutes", "2026-03-18T09:35:00+00:00"),
            ("hourly", "hourly", "2026-03-18T09:35:00+00:00"),
            ("daily", "daily", "2026-03-18T09:35:00+00:00"),
            ("weekly", "weekly", "2026-03-23T09:35:00+00:00"),
            ("monthly", "monthly", "2026-04-01T09:35:00+00:00"),
        ]
    )
    @time_machine.travel("2026-03-18T09:30:00Z", tick=False)
    def test_create_alert_with_schedule_start_time(
        self, _name: str, calculation_interval: str, expected_next_check_at: str
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.HIGH_FREQUENCY_ALERTS, "name": "High-frequency alerts"},
            {"key": AvailableFeature.REAL_TIME_ALERTS, "name": "Real-time alerts"},
        ]
        self.organization.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            {
                "insight": self.insight["id"],
                "subscribed_users": [self.user.id],
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "name": "scheduled alert",
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
                "calculation_interval": calculation_interval,
                "schedule_start_time": "09:35",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["schedule_start_time"] == "09:35"
        assert datetime.fromisoformat(
            response.json()["next_check_at"].replace("Z", "+00:00")
        ) == datetime.fromisoformat(expected_next_check_at)

    @parameterized.expand(
        [
            ("every_15_minutes", "every_15_minutes", "2026-03-18T09:05:00+00:00"),
            ("hourly", "hourly", "2026-03-18T09:35:00+00:00"),
        ]
    )
    @time_machine.travel("2026-03-18T09:00:00Z", tick=False)
    def test_patch_schedule_start_time_recalculates_the_next_check(
        self, _name: str, calculation_interval: str, expected_next_check_at: str
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.HIGH_FREQUENCY_ALERTS, "name": "High-frequency alerts"},
            {"key": AvailableFeature.REAL_TIME_ALERTS, "name": "Real-time alerts"},
        ]
        self.organization.save()
        alert = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            {
                "insight": self.insight["id"],
                "subscribed_users": [self.user.id],
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "name": "scheduled alert",
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
                "calculation_interval": calculation_interval,
                "schedule_start_time": "09:30",
            },
            format="json",
        ).json()
        scheduled_check = datetime(2026, 3, 18, 9, 30, tzinfo=UTC)
        AlertConfiguration.objects.filter(id=alert["id"]).update(next_check_at=scheduled_check)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert['id']}",
            {"schedule_start_time": "08:35"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["schedule_start_time"] == "08:35"
        assert datetime.fromisoformat(
            response.json()["next_check_at"].replace("Z", "+00:00")
        ) == datetime.fromisoformat(expected_next_check_at)

    @time_machine.travel("2026-03-18T09:00:00Z", tick=False)
    def test_patch_schedule_start_time_with_schedule_restriction_recalculates_the_next_check(self) -> None:
        alert = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            {
                "insight": self.insight["id"],
                "subscribed_users": [self.user.id],
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "name": "scheduled alert",
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
                "calculation_interval": "hourly",
                "schedule_start_time": "09:30",
            },
            format="json",
        ).json()
        scheduled_check = datetime(2026, 3, 18, 10, 30, tzinfo=UTC)
        AlertConfiguration.objects.filter(id=alert["id"]).update(next_check_at=scheduled_check)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert['id']}",
            {
                "schedule_start_time": "09:35",
                "schedule_restriction": {"blocked_windows": [{"start": "22:00", "end": "07:00"}]},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert datetime.fromisoformat(response.json()["next_check_at"].replace("Z", "+00:00")) == datetime(
            2026, 3, 18, 9, 35, tzinfo=UTC
        )

    def test_create_alert_with_schedule_restriction(self) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "quiet alert",
            "schedule_restriction": {"blocked_windows": [{"start": "22:00", "end": "07:00"}]},
        }
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)
        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["schedule_restriction"] == {
            "blocked_windows": [{"start": "22:00", "end": "07:00"}],
        }

    def test_create_alert_rejects_schedule_restriction_covering_full_day(self) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "bad quiet",
            "schedule_restriction": {
                "blocked_windows": [
                    {"start": "00:00", "end": "12:00"},
                    {"start": "12:00", "end": "00:00"},
                ]
            },
        }
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_patch_schedule_restriction_snaps_next_check_to_first_minute_outside_quiet_hours(self) -> None:
        """Changing quiet hours should persist a concrete next_check_at instead of null (avoids pointless enqueue cycles)."""
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "snap next",
            "calculation_interval": "hourly",
        }
        with time_machine.travel("2026-04-06T14:00:00Z", tick=False):
            alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request, format="json").json()
            AlertConfiguration.objects.filter(pk=alert["id"]).update(
                next_check_at=datetime(2026, 4, 6, 15, 30, tzinfo=UTC),
            )
            response = self.client.patch(
                f"/api/projects/{self.team.id}/alerts/{alert['id']}",
                {"schedule_restriction": {"blocked_windows": [{"start": "11:00", "end": "16:00"}]}},
                format="json",
            )
            assert response.status_code == status.HTTP_200_OK, response.content
            nxt = response.json()["next_check_at"]
            assert datetime.fromisoformat(nxt.replace("Z", "+00:00")) == datetime(
                2026, 4, 6, 16, 0, 0, tzinfo=UTC
            ) + alert_check_offset(CalendarInterval.HOURLY, alert["id"])

    def test_patch_schedule_restriction_empty_normalizes_to_null(self) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "alert",
            "schedule_restriction": {"blocked_windows": [{"start": "22:00", "end": "23:00"}]},
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        patch = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert['id']}",
            {"schedule_restriction": {"blocked_windows": []}},
            format="json",
        )
        assert patch.status_code == status.HTTP_200_OK, patch.content
        assert patch.json()["schedule_restriction"] is None

    def _line_graph_insight(self) -> dict[str, Any]:
        data = deepcopy(self.default_insight_data)
        data["query"]["trendsFilter"] = {"display": "ActionsLineGraph"}
        data["query"]["interval"] = "day"
        return self.client.post(f"/api/projects/{self.team.id}/insights", data=data).json()

    def _quiet_hours_alert_payload(self, insight_id: int, **extra: Any) -> dict[str, Any]:
        return {
            "insight": insight_id,
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "quiet hours alert",
            "schedule_restriction": {"blocked_windows": [{"start": "22:00", "end": "07:00"}]},
            **extra,
        }

    @parameterized.expand(
        [
            (
                "too_many_windows",
                {"blocked_windows": [{"start": f"{i:02d}:00", "end": f"{i:02d}:30"} for i in range(6)]},
            ),
            ("missing_start", {"blocked_windows": [{"end": "12:00"}]}),
            ("missing_end", {"blocked_windows": [{"start": "12:00"}]}),
            ("equal_start_end", {"blocked_windows": [{"start": "10:00", "end": "10:00"}]}),
            ("seconds_not_allowed", {"blocked_windows": [{"start": "12:00:00", "end": "13:00"}]}),
            ("invalid_hour", {"blocked_windows": [{"start": "25:00", "end": "26:00"}]}),
            ("non_object_window", {"blocked_windows": ["not-an-object"]}),
            ("blocked_windows_not_array", {"blocked_windows": {}}),
            ("window_shorter_than_30_min", {"blocked_windows": [{"start": "12:00", "end": "12:20"}]}),
        ]
    )
    def test_create_alert_rejects_invalid_schedule_restriction(
        self, _name: str, schedule_restriction: dict[str, Any]
    ) -> None:
        creation_request = self._quiet_hours_alert_payload(self.insight["id"])
        creation_request["schedule_restriction"] = schedule_restriction
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "invalid schedule restriction" in str(response.content).lower()

    @parameterized.expand(
        [
            ("utc", "UTC"),
            ("phoenix", "America/Phoenix"),
            ("tokyo", "Asia/Tokyo"),
        ]
    )
    def test_create_alert_schedule_restriction_with_team_timezone_wall_clock(
        self, _name: str, team_timezone: str
    ) -> None:
        # self.team is class-scoped test data; restore default so other tests are order-independent.
        try:
            self.team.timezone = team_timezone
            self.team.save(update_fields=["timezone"])
            creation_request = self._quiet_hours_alert_payload(self.insight["id"])
            response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request, format="json")
            assert response.status_code == status.HTTP_201_CREATED, response.content
            assert response.json()["schedule_restriction"] == {
                "blocked_windows": [{"start": "22:00", "end": "07:00"}],
            }
        finally:
            self.team.timezone = "UTC"
            self.team.save(update_fields=["timezone"])

    def test_create_alert_schedule_restriction_merges_overlapping_windows(self) -> None:
        creation_request = self._quiet_hours_alert_payload(self.insight["id"])
        creation_request["schedule_restriction"] = {
            "blocked_windows": [
                {"start": "10:30", "end": "11:00"},
                {"start": "10:40", "end": "11:15"},
            ]
        }
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["schedule_restriction"] == {
            "blocked_windows": [{"start": "10:30", "end": "11:15"}],
        }

    @parameterized.expand(
        [
            ("hourly", "hourly", True),
            ("daily", "daily", True),
            ("weekly", "weekly", False),
            ("monthly", "monthly", True),
        ]
    )
    def test_create_alert_quiet_hours_with_skip_weekend_and_calculation_interval(
        self, _name: str, interval: str, skip_weekend: bool
    ) -> None:
        creation_request = self._quiet_hours_alert_payload(
            self.insight["id"],
            calculation_interval=interval,
            skip_weekend=skip_weekend,
        )
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.content
        data = response.json()
        assert data["calculation_interval"] == interval
        assert data["skip_weekend"] is skip_weekend
        assert data["schedule_restriction"] == {
            "blocked_windows": [{"start": "22:00", "end": "07:00"}],
        }

    def test_create_alert_quiet_hours_check_ongoing_skip_weekend_line_graph(self) -> None:
        line_insight = self._line_graph_insight()
        creation_request = {
            "insight": line_insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {
                "type": "TrendsAlertConfig",
                "series_index": 0,
                "check_ongoing_interval": True,
            },
            "threshold": {
                "configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}},
            },
            "name": "ongoing + quiet + weekend",
            "calculation_interval": "hourly",
            "skip_weekend": True,
            "schedule_restriction": {"blocked_windows": [{"start": "09:00", "end": "17:00"}]},
        }
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.content
        data = response.json()
        assert data["config"]["check_ongoing_interval"] is True
        assert data["skip_weekend"] is True
        assert data["calculation_interval"] == "hourly"
        assert data["schedule_restriction"] == {
            "blocked_windows": [{"start": "09:00", "end": "17:00"}],
        }

    def test_patch_alert_adds_quiet_hours_and_skip_weekend(self) -> None:
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "patch me",
            "calculation_interval": "daily",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert['id']}",
            {
                "skip_weekend": True,
                "schedule_restriction": {"blocked_windows": [{"start": "12:00", "end": "13:00"}]},
                "calculation_interval": "weekly",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        data = response.json()
        assert data["skip_weekend"] is True
        assert data["calculation_interval"] == "weekly"
        assert data["schedule_restriction"] == {
            "blocked_windows": [{"start": "12:00", "end": "13:00"}],
        }

    def test_patch_alert_invalid_schedule_restriction_leaves_existing_unchanged(self) -> None:
        creation_request = self._quiet_hours_alert_payload(self.insight["id"])
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()
        bad = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert['id']}",
            {"schedule_restriction": {"blocked_windows": [{"start": "10:00", "end": "10:00"}]}},
            format="json",
        )
        assert bad.status_code == status.HTTP_400_BAD_REQUEST, bad.content
        refreshed = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}")
        assert refreshed.status_code == status.HTTP_200_OK
        assert refreshed.json()["schedule_restriction"] == {
            "blocked_windows": [{"start": "22:00", "end": "07:00"}],
        }


class TestInvestigationAgentValidation(TrendsInsightAPITest):
    def setUp(self):
        super().setUp()
        self.insight_data: dict[str, Any] = {
            "query": self.trends_insight_query(interval="day"),
        }
        self.insight = self.client.post(f"/api/projects/{self.team.id}/insights", data=self.insight_data).json()

    def _base_alert_body(self, *, detector_config: dict[str, Any] | None, enabled: bool) -> dict[str, Any]:
        return {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "investigation alert",
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "calculation_interval": "daily",
            "detector_config": detector_config,
            "investigation_agent_enabled": enabled,
        }

    @parameterized.expand(
        [
            ("enabled_without_detector_config", None, True, status.HTTP_400_BAD_REQUEST, "investigation_agent_enabled"),
            ("disabled_without_detector_config", None, False, status.HTTP_201_CREATED, None),
            (
                "enabled_with_detector_config",
                {"type": "zscore", "threshold": 0.95, "window": 30},
                True,
                status.HTTP_201_CREATED,
                None,
            ),
        ]
    )
    def test_investigation_agent_enabled_validation(
        self,
        _name: str,
        detector_config: dict[str, Any] | None,
        enabled: bool,
        expected_status: int,
        expected_error_attr: str | None,
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            self._base_alert_body(detector_config=detector_config, enabled=enabled),
        )
        assert response.status_code == expected_status, response.content
        if expected_error_attr:
            assert expected_error_attr in response.json().get("attr", "")

    def test_investigation_gates_notifications_rejected_without_agent_enabled(self) -> None:
        body = self._base_alert_body(detector_config=None, enabled=False)
        body["investigation_gates_notifications"] = True
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", body)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "investigation_gates_notifications" in response.json().get("attr", "")


class TestAlertSimulate(TrendsInsightAPITest):
    def setUp(self):
        super().setUp()
        self.insight_data: dict[str, Any] = {
            "query": self.trends_insight_query(trendsFilter={"display": "ActionsLineGraph"}, interval="day"),
        }
        self.insight = self.client.post(f"/api/projects/{self.team.id}/insights", data=self.insight_data).json()

    @mock.patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
    def test_simulate_returns_valid_response(self, mock_calculate) -> None:
        mock_calculate.return_value = mock.MagicMock(
            result=[
                {
                    "data": [10.0, 12.0, 11.0, 50.0, 13.0, 12.0, 11.0] * 5,
                    "days": [f"2024-01-{i:02d}" for i in range(1, 36)],
                    "labels": [f"2024-01-{i:02d}" for i in range(1, 36)],
                    "label": "pageview",
                    "actions": [],
                    "count": 35,
                    "breakdown_value": "",
                    "status": None,
                    "compare_label": None,
                    "compare": False,
                    "persons_urls": [],
                    "persons": {},
                }
            ]
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {
                "insight": self.insight["id"],
                "detector_config": {"type": "zscore", "threshold": 0.9, "window": 30},
                "series_index": 0,
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        data = response.json()
        assert "data" in data
        assert "dates" in data
        assert "scores" in data
        assert "triggered_indices" in data
        assert "triggered_dates" in data
        assert "interval" in data
        assert "total_points" in data
        assert "anomaly_count" in data
        assert data["total_points"] == 34  # 35 mock points minus 1 dropped incomplete interval
        assert isinstance(data["scores"], list)
        assert len(data["scores"]) == 34

    @mock.patch("products.alerts.backend.evaluation.hogql.calculate_for_query_based_insight")
    def test_simulate_short_sql_history_returns_validation_error(self, mock_calculate) -> None:
        insight = Insight.objects.create(team=self.team, query={"kind": "HogQLQuery", "query": "SELECT 1 AS value"})
        mock_calculate.return_value = mock.MagicMock(result=[[1.0]], columns=["value"], has_more=False)
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {
                "insight": insight.id,
                "detector_config": {"type": "zscore", "threshold": 0.9, "window": 30},
                "config": {"type": "HogQLAlertConfig", "evaluation": "last_row", "column": "value"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "needs at least" in response.json()["detail"]
        assert not AlertCheck.objects.filter(alert_configuration__insight=insight).exists()

    @parameterized.expand(
        [
            ("hogql", QueryError("Function 'toStartOfHour' expects 1 argument, found 2"), "toStartOfHour"),
            ("clickhouse", CHQueryErrorNoCommonType("There is no supertype", code=386), "no supertype"),
        ]
    )
    @mock.patch("products.alerts.backend.evaluation.hogql.calculate_for_query_based_insight")
    def test_simulate_sql_query_error_returns_validation_error(self, _name, error, message, mock_calculate) -> None:
        insight = Insight.objects.create(team=self.team, query={"kind": "HogQLQuery", "query": "SELECT 1 AS value"})
        mock_calculate.side_effect = error
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {
                "insight": insight.id,
                "detector_config": {"type": "zscore", "threshold": 0.9, "window": 30},
                "config": {"type": "HogQLAlertConfig", "evaluation": "last_row", "column": "value"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert message in response.json()["detail"]

    @mock.patch("products.alerts.backend.presentation.views.alert.simulate_detector_on_insight")
    def test_simulate_uses_default_detector_config(self, mock_simulate) -> None:
        mock_simulate.return_value = {
            "data": [],
            "dates": [],
            "scores": [],
            "triggered_indices": [],
            "triggered_dates": [],
            "interval": "day",
            "total_points": 0,
            "anomaly_count": 0,
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {
                "insight": self.insight["id"],
                "series_index": 0,
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        detector_config = mock_simulate.call_args.kwargs["detector_config"]
        assert detector_config["type"] == "zscore"
        assert detector_config["threshold"] == 0.95
        assert detector_config["window"] == 90
        assert detector_config["preprocessing"]["diffs_n"] == 1

    def test_simulate_null_detector_config_returns_400(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {
                "insight": self.insight["id"],
                "detector_config": None,
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_simulate_unknown_insight_short_id_returns_not_found_error(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {
                "insight": "not-a-real-short-id",
                "detector_config": {"type": "zscore"},
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "does_not_exist"

    @mock.patch("products.alerts.backend.presentation.views.alert.simulate_detector_on_insight")
    def test_simulate_accepts_insight_short_id(self, mock_simulate) -> None:
        mock_simulate.return_value = {
            "data": [],
            "dates": [],
            "scores": [],
            "triggered_indices": [],
            "triggered_dates": [],
            "interval": "day",
            "total_points": 0,
            "anomaly_count": 0,
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {
                "insight": self.insight["short_id"],
                "detector_config": {"type": "zscore"},
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert mock_simulate.call_args.kwargs["insight"].id == self.insight["id"]

    def test_simulate_invalid_detector_config_returns_400(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {
                "insight": self.insight["id"],
                "detector_config": {"type": "nonexistent_detector"},
                "series_index": 0,
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @mock.patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
    def test_simulate_does_not_create_alert_check_records(self, mock_calculate) -> None:
        mock_calculate.return_value = mock.MagicMock(
            result=[
                {
                    "data": [10.0, 12.0, 11.0, 50.0, 13.0, 12.0, 11.0] * 5,
                    "days": [f"2024-01-{i:02d}" for i in range(1, 36)],
                    "labels": [f"2024-01-{i:02d}" for i in range(1, 36)],
                    "label": "pageview",
                    "actions": [],
                    "count": 35,
                    "breakdown_value": "",
                    "status": None,
                    "compare_label": None,
                    "compare": False,
                    "persons_urls": [],
                    "persons": {},
                }
            ]
        )

        checks_before = AlertCheck.objects.count()
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {
                "insight": self.insight["id"],
                "detector_config": {"type": "zscore", "threshold": 0.9, "window": 30},
                "series_index": 0,
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert AlertCheck.objects.count() == checks_before


class TestAlertTestDelivery(TrendsInsightAPITest):
    def setUp(self):
        super().setUp()
        insight = self.create_trends_insight(trendsFilter={"display": "BoldNumber"})
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            data={
                "insight": insight["id"],
                "name": "Testable alert",
                "subscribed_users": [],
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content
        self.alert = response.json()

    def _subscribe(self, user: User) -> None:
        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{self.alert['id']}", {"subscribed_users": [user.id]}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.content

    def _create_destination(
        self,
        *,
        enabled: bool = True,
        alert_id: str | None = None,
        template_id: str | None = "template-webhook",
        function_type: str = "internal_destination",
        source: str | None = "internal-events",
        operator: str = "exact",
    ) -> HogFunction:
        return HogFunction.objects.create(
            team=self.team,
            name="Alert destination",
            type=function_type,
            template_id=template_id,
            enabled=enabled,
            inputs_schema=[],
            inputs={},
            hog="return event",
            filters={
                **({"source": source} if source is not None else {}),
                "events": [{"id": "$insight_alert_firing", "type": "events"}],
                "properties": [
                    {
                        "key": "alert_id",
                        "value": alert_id or self.alert["id"],
                        "operator": operator,
                        "type": "event",
                    }
                ],
            },
        )

    @mock.patch("products.alerts.backend.presentation.views.alert.trigger_alert_hog_functions")
    def test_queues_test_delivery_for_active_destinations_without_changing_alert(self, mock_trigger) -> None:
        mock_trigger.return_value = [TEST_DESTINATION_DELIVERY]
        self._create_destination()
        self._create_destination()
        self._create_destination(enabled=False)
        self._create_destination(alert_id="00000000-0000-0000-0000-000000000000")
        alert_before = AlertConfiguration.objects.get(id=self.alert["id"])

        response = self.client.post(f"/api/projects/{self.team.id}/alerts/{self.alert['id']}/test-delivery/")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        assert response.json() == {
            "destination_count": 2,
            "email_recipient_count": 0,
            "failed_delivery_channels": [],
        }
        mock_trigger.assert_called_once_with(
            mock.ANY,
            {
                "breaches": "Test alert from PostHog. No action is needed.",
                "is_test": True,
                "alert_name": "[TEST] Testable alert",
            },
        )
        alert_after = AlertConfiguration.objects.get(id=self.alert["id"])
        assert alert_after.state == alert_before.state
        assert alert_after.last_notified_at == alert_before.last_notified_at
        assert AlertCheck.objects.filter(alert_configuration_id=self.alert["id"]).count() == 0

    @parameterized.expand([("clickup", "template-clickup"), ("custom", None)])
    @mock.patch("products.cdp.backend.internal_events.get_producer")
    def test_delivery_enqueues_event_for_other_destination_templates(
        self, _name: str, template_id: str | None, mock_producer: mock.MagicMock
    ) -> None:
        self._create_destination(template_id=template_id)

        response = self.client.post(f"/api/projects/{self.team.id}/alerts/{self.alert['id']}/test-delivery/")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        assert response.json() == {
            "destination_count": 1,
            "email_recipient_count": 0,
            "failed_delivery_channels": [],
        }
        event = mock_producer.return_value.produce.call_args.kwargs["data"]
        assert event["team_id"] == self.team.id
        assert event["event"]["event"] == "$insight_alert_firing"
        assert event["event"]["properties"]["alert_id"] == self.alert["id"]
        assert event["event"]["properties"]["is_test"] is True

    @mock.patch("products.alerts.backend.presentation.views.alert.trigger_alert_hog_functions")
    @mock.patch("products.alerts.backend.facade.email.EmailMessage")
    @mock.patch("products.alerts.backend.facade.email.is_email_available", return_value=True)
    def test_sends_test_delivery_to_subscribed_users_without_a_destination(
        self, _mock_available, mock_email_message, mock_trigger
    ) -> None:
        self._subscribe(self.user)

        response = self.client.post(f"/api/projects/{self.team.id}/alerts/{self.alert['id']}/test-delivery/")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        assert response.json() == {
            "destination_count": 0,
            "email_recipient_count": 1,
            "failed_delivery_channels": [],
        }
        mock_email_message.assert_called_once()
        assert mock_email_message.call_args.kwargs["subject"] == "Test alert: Testable alert for Default project"
        mock_email_message.return_value.add_recipient.assert_called_once_with(email=self.user.email)
        mock_email_message.return_value.send.assert_called_once_with()
        mock_trigger.assert_not_called()

    @mock.patch("products.alerts.backend.presentation.views.alert.is_email_available", return_value=False)
    @mock.patch("products.alerts.backend.facade.email.is_email_available", return_value=False)
    @mock.patch("products.alerts.backend.facade.email.EmailMessage")
    def test_returns_email_unavailable_when_email_delivery_is_not_configured(
        self, mock_email_message, _mock_facade_available, _mock_view_available
    ) -> None:
        self._subscribe(self.user)

        response = self.client.post(f"/api/projects/{self.team.id}/alerts/{self.alert['id']}/test-delivery/")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
        assert response.json() == {
            "detail": "Email delivery is unavailable for this instance. Configure email settings before trying again."
        }
        mock_email_message.assert_not_called()

    @mock.patch(
        "products.alerts.backend.presentation.views.alert.send_test_alert_email",
        side_effect=RuntimeError("email failed"),
    )
    @mock.patch(
        "products.alerts.backend.presentation.views.alert.trigger_alert_hog_functions",
        return_value=[TEST_DESTINATION_DELIVERY],
    )
    def test_destination_still_queues_when_email_fails(self, mock_trigger, _mock_email) -> None:
        self._subscribe(self.user)
        self._create_destination()

        response = self.client.post(f"/api/projects/{self.team.id}/alerts/{self.alert['id']}/test-delivery/")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        assert response.json() == {
            "destination_count": 1,
            "email_recipient_count": 0,
            "failed_delivery_channels": ["email"],
        }
        mock_trigger.assert_called_once()

    @mock.patch("products.alerts.backend.presentation.views.alert.trigger_alert_hog_functions", return_value=[])
    def test_returns_service_unavailable_when_destination_fails_to_queue(self, mock_trigger) -> None:
        self._create_destination()

        response = self.client.post(f"/api/projects/{self.team.id}/alerts/{self.alert['id']}/test-delivery/")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
        assert response.json() == {
            "detail": "Unable to start the test delivery. Check the configured channels and try again."
        }
        mock_trigger.assert_called_once()

    @parameterized.expand(
        [
            ("disabled", False, "internal_destination", "internal-events", "exact"),
            ("event_destination", True, "destination", "internal-events", "exact"),
            ("event_source", True, "internal_destination", "events", "exact"),
            ("missing_source", True, "internal_destination", None, "exact"),
            ("excluded_alert", True, "internal_destination", "internal-events", "is_not"),
        ]
    )
    @mock.patch("products.cdp.backend.internal_events.get_producer")
    def test_rejects_test_delivery_without_active_destinations(
        self,
        _name: str,
        enabled: bool,
        function_type: str,
        source: str | None,
        operator: str,
        mock_producer: mock.MagicMock,
    ) -> None:
        self._create_destination(enabled=enabled, function_type=function_type, source=source, operator=operator)

        response = self.client.post(f"/api/projects/{self.team.id}/alerts/{self.alert['id']}/test-delivery/")

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json() == {"detail": "Add an email recipient or active destination before sending a test."}
        mock_producer.return_value.produce.assert_not_called()

    @mock.patch("posthog.rate_limit.AlertTestDeliveryThrottle.rate", new="2/minute")
    @mock.patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @mock.patch("products.alerts.backend.presentation.views.alert.trigger_alert_hog_functions")
    def test_rate_limits_test_delivery_per_team(self, _mock_trigger, _rate_limit_enabled) -> None:
        cache.clear()
        self._create_destination()
        endpoint = f"/api/projects/{self.team.id}/alerts/{self.alert['id']}/test-delivery/"

        assert self.client.post(endpoint).status_code == status.HTTP_202_ACCEPTED
        assert self.client.post(endpoint).status_code == status.HTTP_202_ACCEPTED
        assert self.client.post(endpoint).status_code == status.HTTP_429_TOO_MANY_REQUESTS
        cache.clear()


class TestAlertEventProperties(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "threshold_absolute",
                {"type": "absolute_value"},
                None,
                "daily",
                {
                    "alert_mode": "threshold",
                    "detector_type": None,
                    "ensemble_operator": None,
                    "ensemble_detector_types": None,
                    "has_preprocessing": False,
                },
            ),
            (
                "single_detector_no_preprocessing",
                {"type": "absolute_value"},
                {"type": "zscore", "threshold": 0.95, "window": 30},
                "daily",
                {
                    "alert_mode": "detector",
                    "detector_type": "zscore",
                    "ensemble_operator": None,
                    "ensemble_detector_types": None,
                    "has_preprocessing": False,
                },
            ),
            (
                "single_detector_with_preprocessing",
                {"type": "absolute_value"},
                {"type": "zscore", "threshold": 0.95, "window": 30, "preprocessing": {"diffs_n": 1}},
                "daily",
                {
                    "alert_mode": "detector",
                    "detector_type": "zscore",
                    "ensemble_operator": None,
                    "ensemble_detector_types": None,
                    "has_preprocessing": True,
                },
            ),
            (
                "ensemble_and",
                {"type": "absolute_value"},
                {
                    "type": "ensemble",
                    "operator": "AND",
                    "detectors": [
                        {"type": "zscore", "threshold": 0.95, "window": 30, "preprocessing": {"diffs_n": 1}},
                        {"type": "mad", "threshold": 0.95, "window": 30},
                    ],
                },
                "daily",
                {
                    "alert_mode": "detector",
                    "detector_type": "ensemble",
                    "ensemble_operator": "AND",
                    "ensemble_detector_types": ["zscore", "mad"],
                    "has_preprocessing": True,
                },
            ),
            (
                "ensemble_or_no_preprocessing",
                {"type": "absolute_value"},
                {
                    "type": "ensemble",
                    "operator": "OR",
                    "detectors": [
                        {"type": "iqr", "multiplier": 1.5, "window": 30},
                        {"type": "threshold"},
                    ],
                },
                "daily",
                {
                    "alert_mode": "detector",
                    "detector_type": "ensemble",
                    "ensemble_operator": "OR",
                    "ensemble_detector_types": ["iqr", "threshold"],
                    "has_preprocessing": False,
                },
            ),
            (
                "every_15_minutes_high_frequency",
                {"type": "absolute_value"},
                None,
                "every_15_minutes",
                {
                    "alert_mode": "threshold",
                    "detector_type": None,
                    "ensemble_operator": None,
                    "ensemble_detector_types": None,
                    "has_preprocessing": False,
                    "is_high_frequency_interval": True,
                },
            ),
        ]
    )
    def test_event_properties(
        self,
        _name: str,
        condition: dict,
        detector_config: dict | None,
        calculation_interval: str,
        expected_detector_fields: dict,
    ) -> None:
        alert = AlertConfiguration(
            id=None,
            name="test alert",
            condition=condition,
            detector_config=detector_config,
            calculation_interval=calculation_interval,
        )
        props = alert._get_event_properties()
        assert props["alert_name"] == "test alert"
        assert props["condition_type"] == condition["type"]
        assert props["calculation_interval"] == calculation_interval
        assert props["is_high_frequency_interval"] == (
            calculation_interval == AlertCalculationInterval.EVERY_15_MINUTES
        )
        for key, value in expected_detector_fields.items():
            assert props[key] == value, f"{key} expected {value}, got {props[key]}"

    @parameterized.expand(
        [
            (
                "trends_config",
                {"type": "TrendsAlertConfig", "series_index": 1},
                {
                    "config_type": "TrendsAlertConfig",
                    "trends_series_index": 1,
                    "hogql_evaluation": None,
                    "hogql_has_explicit_column": None,
                    "hogql_has_label_column": None,
                },
            ),
            (
                "hogql_default",
                {"type": "HogQLAlertConfig", "evaluation": "last_row"},
                {
                    "config_type": "HogQLAlertConfig",
                    "hogql_evaluation": "last_row",
                    "hogql_has_explicit_column": False,
                    "hogql_has_label_column": False,
                },
            ),
            (
                "hogql_any_row_with_columns",
                {"type": "HogQLAlertConfig", "evaluation": "any_row", "column": "errors", "label_column": "country"},
                {
                    "config_type": "HogQLAlertConfig",
                    "hogql_evaluation": "any_row",
                    "hogql_has_explicit_column": True,
                    "hogql_has_label_column": True,
                },
            ),
        ]
    )
    def test_event_properties_capture_alert_config_adoption(self, _name: str, config: dict, expected: dict) -> None:
        alert = AlertConfiguration(
            id=None,
            name="test alert",
            condition={"type": "absolute_value"},
            config=config,
            calculation_interval="daily",
        )
        props = alert._get_event_properties()
        for key, value in expected.items():
            assert props[key] == value, f"{key} expected {value}, got {props[key]}"


class TestPersistedAlertEventProperties(APIBaseTest):
    def test_event_properties_include_alert_id_and_subscriber_count(self) -> None:
        insight = Insight.objects.create(team=self.team, name="Signups", created_by=self.user)
        alert = AlertConfiguration.objects.create(team=self.team, insight=insight, name="test alert")
        AlertSubscription.objects.create(alert_configuration=alert, user=self.user)

        props = alert._get_event_properties()

        assert props["alert_id"] == alert.id
        assert props["subscribed_users_count"] == 1


class TestAlertListFilters(TrendsInsightAPITest):
    def setUp(self):
        super().setUp()
        self.default_insight_data: dict[str, Any] = {
            "query": self.trends_insight_query(trendsFilter={"display": "BoldNumber"}),
        }
        self.insight = self.client.post(f"/api/projects/{self.team.id}/insights", data=self.default_insight_data).json()

    def _create_alert(
        self,
        name: str,
        user: User | None = None,
        *,
        insight_id: int | None = None,
        detector_config: dict[str, Any] | None = None,
    ) -> AlertConfiguration:
        return AlertConfiguration.objects.create(
            team=self.team,
            insight_id=insight_id if insight_id is not None else self.insight["id"],
            name=name,
            created_by=user or self.user,
            detector_config=detector_config,
        )

    def test_list_filter_by_insight_tag_and_detector_type(self) -> None:
        tagged_insight = Insight.objects.get(id=self.insight["id"])
        set_tags_on_object(["ai-observability"], tagged_insight)
        untagged_insight = self.client.post(
            f"/api/projects/{self.team.id}/insights", data=self.default_insight_data
        ).json()

        matching_alert = self._create_alert(
            "Tagged anomaly alert",
            detector_config={"type": "zscore", "threshold": 0.9, "window": 30},
        )
        threshold_alert = self._create_alert("Tagged threshold alert")
        untagged_alert = self._create_alert(
            "Untagged anomaly alert",
            insight_id=untagged_insight["id"],
            detector_config={"type": "zscore", "threshold": 0.9, "window": 30},
        )

        unfiltered_response = self.client.get(f"/api/projects/{self.team.id}/alerts")
        assert {alert["id"] for alert in unfiltered_response.json()["results"]} == {
            str(matching_alert.id),
            str(threshold_alert.id),
            str(untagged_alert.id),
        }

        response = self.client.get(
            f"/api/projects/{self.team.id}/alerts",
            {"insight_tag": "AI-Observability", "has_detector": "true"},
        )

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert [alert["id"] for alert in results] == [str(matching_alert.id)]
        assert results[0]["insight_short_id"] == tagged_insight.short_id
        assert results[0]["insight_display_name"] == "Untitled insight"

    def test_list_filter_by_search(self) -> None:
        self._create_alert("Revenue spike")
        self._create_alert("Unrelated alert")

        response = self.client.get(f"/api/projects/{self.team.id}/alerts", {"search": "Reven"})
        result_names = [alert["name"] for alert in response.json()["results"]]

        assert result_names == ["Revenue spike"]

    def test_list_filter_by_created_by_uuid(self) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", None)

        self._create_alert("Mine", user=self.user)
        self._create_alert("Theirs", user=other_user)

        response = self.client.get(
            f"/api/projects/{self.team.id}/alerts",
            {"created_by": str(other_user.uuid)},
        )
        result_names = [alert["name"] for alert in response.json()["results"]]

        assert result_names == ["Theirs"]

    def test_list_filter_by_search_and_created_by(self) -> None:
        other_user = User.objects.create_and_join(self.organization, "other2@posthog.com", None)

        self._create_alert("Revenue spike", user=self.user)
        self._create_alert("Revenue other", user=other_user)
        self._create_alert("Unrelated", user=other_user)

        response = self.client.get(
            f"/api/projects/{self.team.id}/alerts",
            {"search": "Revenue", "created_by": str(other_user.uuid)},
        )
        result_names = [alert["name"] for alert in response.json()["results"]]

        assert result_names == ["Revenue other"]

    @parameterized.expand(
        [
            ("email in name", "alerts+ops@example.com", "alerts+ops@example.com"),
            ("uuid in name", "run 1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed", "1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed"),
            ("dotted identifier", "com.acme.billing alert", "com.acme.billing"),
        ]
    )
    def test_list_filter_by_search_matches_literal_substring_below_trigram_threshold(
        self, _name: str, alert_name: str, search: str
    ) -> None:
        self._create_alert(alert_name)
        self._create_alert("Totally unrelated")

        response = self.client.get(f"/api/projects/{self.team.id}/alerts", {"search": search})
        results = response.json()["results"]

        match_type_by_name = {a["name"]: a["search_match_type"] for a in results}
        assert match_type_by_name.get(alert_name) == "exact", (
            "a literal substring must match and be labelled exact even when it scores below the trigram thresholds"
        )
        assert all(a["name"] != "Totally unrelated" for a in results)

    def test_list_filter_by_search_hides_similar_matches_when_exact_matches_exist(self) -> None:
        for name in ("revenue spike", "spike in revenue", "reveneu drop", "Unrelated alert"):
            self._create_alert(name)

        response = self.client.get(f"/api/projects/{self.team.id}/alerts", {"search": "revenue"})
        results = response.json()["results"]

        match_type_by_name = {a["name"]: a["search_match_type"] for a in results}
        assert match_type_by_name == {
            "revenue spike": "exact",
            "spike in revenue": "exact",
        }, "similar matches must be hidden when exact matches exist"

    def test_list_filter_by_search_match_type_absent_without_search(self) -> None:
        self._create_alert("Revenue spike")

        response = self.client.get(f"/api/projects/{self.team.id}/alerts")
        results = response.json()["results"]

        assert results
        assert all("search_match_type" not in a for a in results)

    @parameterized.expand(
        [
            ("search_length_cap", {"search": "a" * 201}, "search"),
            ("invalid_created_by_uuid", {"created_by": "not-a-uuid"}, "created_by"),
            ("invalid_has_detector", {"has_detector": "sometimes"}, "has_detector"),
        ]
    )
    def test_list_filter_validation_errors(self, _name: str, query_params: dict[str, str], expected_attr: str) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/alerts", query_params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == expected_attr


class TestAlertAPIKeyAccess(TrendsInsightAPITest):
    """Test that the alert scope is properly enforced for API key access."""

    def setUp(self):
        super().setUp()
        self.insight = self.create_trends_insight(trendsFilter={"display": "BoldNumber"})
        self.alert = AlertConfiguration.objects.create(
            team=self.team,
            insight_id=self.insight["id"],
            name="Test Alert",
            created_by=self.user,
        )

    def _create_api_key(self, scopes: list[str]) -> str:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=scopes,
        )
        return key_value

    @parameterized.expand(
        [
            (["feature_flag:read"], "get", "", status.HTTP_403_FORBIDDEN, "alert:read"),
            (["alert:read"], "get", "", status.HTTP_200_OK, None),
            (["alert:write"], "get", "", status.HTTP_200_OK, None),  # write grants read
            (["alert:read"], "get", "/{alert_id}/", status.HTTP_200_OK, None),
            (["alert:read"], "delete", "/{alert_id}/", status.HTTP_403_FORBIDDEN, "alert:write"),
            (["alert:write"], "delete", "/{alert_id}/", status.HTTP_204_NO_CONTENT, None),
            (
                ["alert:read"],
                "post",
                "/{alert_id}/test-delivery/",
                status.HTTP_403_FORBIDDEN,
                "alert:write",
            ),
            (
                ["alert:read"],
                "post",
                "/{alert_id}/destinations/",
                status.HTTP_403_FORBIDDEN,
                "alert:write",
            ),
            (
                ["alert:write"],
                "post",
                "/{alert_id}/destinations/pagerduty/",
                status.HTTP_403_FORBIDDEN,
                "hog_function:write",
            ),
            (["alert:read"], "get", "/{alert_id}/destinations/", status.HTTP_200_OK, None),
            (
                ["alert:write"],
                "post",
                "/{alert_id}/destinations/webhook/",
                status.HTTP_403_FORBIDDEN,
                "hog_function:write",
            ),
        ]
    )
    def test_alert_api_key_access(self, scopes, http_method, endpoint_suffix, expected_status, error_scope):
        api_key = self._create_api_key(scopes)
        self.client.logout()

        endpoint = f"/api/projects/{self.team.id}/alerts{endpoint_suffix}".format(alert_id=self.alert.id)
        response = getattr(self.client, http_method)(endpoint, HTTP_AUTHORIZATION=f"Bearer {api_key}")

        assert response.status_code == expected_status
        if error_scope:
            assert error_scope in response.json()["detail"]

    @parameterized.expand(
        [
            (["insight:write"], status.HTTP_403_FORBIDDEN, "alert:write"),
            (["alert:read"], status.HTTP_403_FORBIDDEN, "alert:write"),
            (["alert:write"], status.HTTP_201_CREATED, None),
        ]
    )
    def test_alert_create_api_key_access(self, scopes, expected_status, error_scope):
        api_key = self._create_api_key(scopes)
        self.client.logout()

        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/",
            data={
                "insight": self.insight["id"],
                "subscribed_users": [self.user.id],
                "name": "New Alert",
                "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
                "config": {"type": "TrendsAlertConfig", "series_index": 0},
                "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            },
            HTTP_AUTHORIZATION=f"Bearer {api_key}",
        )

        assert response.status_code == expected_status
        if error_scope:
            assert error_scope in response.json()["detail"]

    @parameterized.expand(
        [
            # simulate returns an insight's result series, so alert:read alone isn't enough.
            (["feature_flag:read"], "alert:read"),
            (["alert:read"], "insight:read"),
        ]
    )
    def test_simulate_requires_insight_read_scope(self, scopes, missing_scope):
        api_key = self._create_api_key(scopes)
        self.client.logout()

        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate/",
            data={"insight": self.insight["id"], "detector_config": {"type": "zscore", "threshold": 0.9}},
            HTTP_AUTHORIZATION=f"Bearer {api_key}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert missing_scope in response.json()["detail"]

    @parameterized.expand(
        [
            (["alert:read", "insight:read"],),
            (["alert:write", "insight:write"],),  # write grants read for both
        ]
    )
    @mock.patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
    def test_simulate_with_both_scopes_passes_the_gate(self, scopes, mock_calculate) -> None:
        mock_calculate.return_value = mock.MagicMock(
            result=[
                {
                    "data": [10.0, 12.0, 11.0, 50.0, 13.0, 12.0, 11.0] * 5,
                    "days": [f"2024-01-{i:02d}" for i in range(1, 36)],
                    "labels": [f"2024-01-{i:02d}" for i in range(1, 36)],
                    "label": "pageview",
                }
            ]
        )
        api_key = self._create_api_key(scopes)
        self.client.logout()

        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate/",
            data={
                "insight": self.insight["id"],
                "detector_config": {"type": "zscore", "threshold": 0.9, "window": 30},
                "series_index": 0,
            },
            HTTP_AUTHORIZATION=f"Bearer {api_key}",
        )

        assert response.status_code == status.HTTP_200_OK, response.content

    @parameterized.expand(
        [
            (["alert:read", "insight:read"], status.HTTP_403_FORBIDDEN, "json", "llm"),
            (["alert:read", "insight:read"], status.HTTP_403_FORBIDDEN, "multipart", "llm"),
            (["alert:write", "insight:read"], status.HTTP_200_OK, "json", "llm"),
            (["alert:read", "insight:read"], status.HTTP_403_FORBIDDEN, "json", "forecast"),
        ]
    )
    @mock.patch("products.alerts.backend.presentation.views.alert.simulate_detector_on_insight")
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_an_ai_simulation_needs_a_write_scope(
        self, scopes, expected_status, request_format, detector_type, _flag, mock_simulate
    ) -> None:
        # Every other mode of this endpoint only reads. The AI one spends the organization's
        # model budget, which a token scoped to read alerts and insights was never granted.
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        mock_simulate.return_value = {
            "data": [],
            "dates": [],
            "scores": [],
            "triggered_indices": [],
            "triggered_dates": [],
            "interval": "day",
            "total_points": 0,
            "anomaly_count": 0,
        }
        api_key = self._create_api_key(scopes)
        self.client.logout()

        cache.clear()
        endpoint = f"/api/projects/{self.team.id}/alerts/simulate/"
        detector_config = {"type": detector_type}
        payload = {
            "insight": self.insight["id"],
            "detector_config": json.dumps(detector_config) if request_format == "multipart" else detector_config,
        }
        with (
            mock.patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True),
            mock.patch("posthog.rate_limit.AlertLLMSimulationBurstThrottle.rate", new="1/minute"),
        ):
            for _ in range(2 if expected_status == status.HTTP_403_FORBIDDEN else 1):
                response = self.client.post(
                    endpoint, payload, format=request_format, HTTP_AUTHORIZATION=f"Bearer {api_key}"
                )
                assert response.status_code == expected_status, response.content
            if expected_status == status.HTTP_403_FORBIDDEN:
                assert "alert:write" in response.json()["detail"]
                mock_simulate.assert_not_called()
                writer_key = self._create_api_key(["alert:write", "insight:read"])
                response = self.client.post(
                    endpoint, payload, format=request_format, HTTP_AUTHORIZATION=f"Bearer {writer_key}"
                )
                assert response.status_code == status.HTTP_200_OK, response.content
        cache.clear()


class TestAlertRealTimeInterval(TrendsInsightAPITest):
    def setUp(self):
        super().setUp()
        self.default_insight_data: dict[str, Any] = {
            "query": self.trends_insight_query(trendsFilter={"display": "BoldNumber"}),
        }
        self.insight = self.client.post(f"/api/projects/{self.team.id}/insights", data=self.default_insight_data).json()

    def _creation_request(self, **overrides: Any) -> dict[str, Any]:
        payload = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "real time alert",
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"lower": 0}}},
            "calculation_interval": AlertCalculationInterval.REAL_TIME,
        }
        payload.update(overrides)
        return payload

    def _enable_real_time_alerts(self, limit: int | None = None) -> None:
        feature: dict[str, Any] = {"key": AvailableFeature.REAL_TIME_ALERTS, "name": "Real-time alerts"}
        if limit is not None:
            feature["limit"] = limit
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            feature,
        ]
        self.organization.save()

    def test_create_real_time_rejected_without_billing_entitlement(self) -> None:
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Scale or Enterprise" in str(response.json())

    def test_create_real_time_succeeds_with_entitlement(self) -> None:
        self._enable_real_time_alerts()
        response = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["calculation_interval"] == AlertCalculationInterval.REAL_TIME

    def test_patch_real_time_succeeds_with_entitlement(self) -> None:
        self._enable_real_time_alerts()
        create_response = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        alert_id = create_response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert_id}",
            {"name": "updated real time alert"},
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["name"] == "updated real time alert"
        assert response.json()["calculation_interval"] == AlertCalculationInterval.REAL_TIME

    def test_patch_existing_real_time_rejected_after_entitlement_removed(self) -> None:
        self._enable_real_time_alerts()
        create_response = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        alert_id = create_response.json()["id"]

        self.organization.available_product_features = []
        self.organization.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{alert_id}",
            {"name": "still real time"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Scale or Enterprise" in str(response.json())

    def test_create_real_time_rejected_when_limit_reached(self) -> None:
        self._enable_real_time_alerts(limit=1)
        first = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        assert first.status_code == status.HTTP_201_CREATED, first.content

        second = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request(name="second"))
        assert second.status_code == status.HTTP_400_BAD_REQUEST
        assert "limit of 1 real-time alerts" in str(second.json())

    def test_real_time_limit_ignores_disabled_alerts(self) -> None:
        self._enable_real_time_alerts(limit=1)
        first = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        assert first.status_code == status.HTTP_201_CREATED, first.content

        self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{first.json()['id']}",
            {"enabled": False},
        )

        second = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request(name="second"))
        assert second.status_code == status.HTTP_201_CREATED, second.content

    def test_real_time_limit_ignores_other_intervals(self) -> None:
        self._enable_real_time_alerts(limit=1)
        daily = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            self._creation_request(name="daily", calculation_interval=AlertCalculationInterval.DAILY),
        )
        assert daily.status_code == status.HTTP_201_CREATED, daily.content

        response = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        assert response.status_code == status.HTTP_201_CREATED, response.content

    def test_patch_to_real_time_rejected_when_limit_reached(self) -> None:
        self._enable_real_time_alerts(limit=1)
        real_time = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        assert real_time.status_code == status.HTTP_201_CREATED, real_time.content

        daily = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            self._creation_request(name="daily", calculation_interval=AlertCalculationInterval.DAILY),
        )
        assert daily.status_code == status.HTTP_201_CREATED, daily.content

        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{daily.json()['id']}",
            {"calculation_interval": AlertCalculationInterval.REAL_TIME},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "limit of 1 real-time alerts" in str(response.json())

    def test_enable_real_time_rejected_when_limit_reached(self) -> None:
        self._enable_real_time_alerts(limit=1)
        first = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        assert first.status_code == status.HTTP_201_CREATED, first.content

        disabled = self.client.post(
            f"/api/projects/{self.team.id}/alerts",
            self._creation_request(name="disabled", enabled=False),
        )
        assert disabled.status_code == status.HTTP_201_CREATED, disabled.content

        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{disabled.json()['id']}",
            {"enabled": True},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "limit of 1 real-time alerts" in str(response.json())

    @parameterized.expand(
        [
            ("real_time_past_the_limit", REAL_TIME_CADENCE_MINUTES, None),
            ("hourly", 60, (60, None)),
            ("weekly", 60 * 24 * 7, (60 * 24 * 7, "week")),
        ]
    )
    def test_a_create_with_no_insight_row_is_admitted_at_its_own_cadence(
        self, _name: str, check_interval_minutes: int, stored: tuple[int, str | None] | None
    ) -> None:
        self._enable_real_time_alerts(limit=1)
        first = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request())
        assert first.status_code == status.HTTP_201_CREATED, first.content
        assert INSIGHT_SOURCE_CONFIG.native is not None
        creating = replace(INSIGHT_SOURCE_CONFIG, native=replace(INSIGHT_SOURCE_CONFIG.native, creates=True))
        edit = PlatformAlertConfigurationEdit(
            name="native",
            enabled=True,
            source_config={
                "insight_id": self.insight["id"],
                "condition": {
                    "threshold": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"lower": 0}},
                    "comparison": {"type": AlertConditionType.ABSOLUTE_VALUE},
                },
            },
            grouping=Grouping(),
            schedule_restriction=None,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            cooldown_minutes=0,
            check_interval_minutes=check_interval_minutes,
        )

        with (
            mock.patch("products.alerts_platform.backend.logic.source_configs.spec", return_value=creating),
            team_scope(self.team.id),
            nullcontext() if stored else pytest.raises(PlatformAlertCreateRefused, match="limit of 1 real-time"),
        ):
            platform_api.create_configuration(
                team_id=self.team.id,
                source_kind=SourceKind.INSIGHT,
                edit=edit,
                created_by_id=self.user.id,
                natively=True,
            )

        page = list_configurations(team_id=self.team.id, source_kinds=["insight"], limit=10, offset=0)
        native = [view for view in page.configurations if view.legacy_configuration_id is None]
        assert [(view.check_interval_minutes, view.recurrence_unit) for view in native] == ([stored] if stored else [])

    @parameterized.expand(
        [
            ("enable", {"enabled": False}, {"enabled": True}),
            (
                "switch_to_real_time",
                {"calculation_interval": AlertCalculationInterval.DAILY},
                {"calculation_interval": AlertCalculationInterval.REAL_TIME},
            ),
        ]
    )
    def test_an_update_another_update_overtook_is_refused_and_rolled_back(
        self, _name: str, created_with: dict[str, Any], update: dict[str, Any]
    ) -> None:
        self._enable_real_time_alerts(limit=1)
        created = self.client.post(f"/api/projects/{self.team.id}/alerts", self._creation_request(**created_with))
        assert created.status_code == status.HTTP_201_CREATED, created.content

        # Both validations see room; by the time the saved update holds the lock, another update took it.
        with mock.patch.object(
            AlertConfiguration,
            "check_real_time_alert_limit",
            side_effect=[None, None, "Your plan's limit is reached."],
        ):
            response = self.client.patch(f"/api/projects/{self.team.id}/alerts/{created.json()['id']}", update)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "calculation_interval"
        alert = AlertConfiguration.objects.get(id=created.json()["id"])
        assert {key: getattr(alert, key) for key in created_with} == created_with


class TestAlertDestinations(APIBaseTest):
    def setUp(self):
        super().setUp()
        # Destination creation looks the template up by id through the HogFunction serializer.
        sync_template_to_db(template_slack)
        # No query on the insight, so this module does not drive another product's query runner.
        self.insight = Insight.objects.create(team=self.team, name="Signups", created_by=self.user)
        self.alert = AlertConfiguration.objects.create(
            team=self.team,
            insight_id=self.insight.id,
            name="Signups dropped",
            created_by=self.user,
        )
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T123",
            config={"authed_user": {"id": "u"}},
            sensitive_config={"access_token": "xoxb-test"},
        )
        self.url = f"/api/projects/{self.team.id}/alerts/{self.alert.id}/destinations/"

    def _slack_payload(self, **overrides: Any) -> dict[str, Any]:
        return {
            "type": "slack",
            "slack_workspace_id": self.integration.id,
            "slack_channel_id": "C123",
            "slack_channel_name": "product-alerts",
            **overrides,
        }

    def _active_destination_count(self) -> int:
        return count_active_alert_destinations(
            team_id=self.team.id, alert_id=str(self.alert.id), allowed_event_ids=INSIGHT_ALERT_EVENT_IDS
        )

    def test_alert_write_key_alone_attaches_a_slack_destination(self) -> None:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Scout key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["alert:write"],
        )
        self.client.logout()

        response = self.client.post(
            self.url, self._slack_payload(), format="json", HTTP_AUTHORIZATION=f"Bearer {key_value}"
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        hog_function_ids = response.json()["hog_function_ids"]
        assert len(hog_function_ids) == 1
        assert self._active_destination_count() == 1

        hog_function = HogFunction.objects.get(id=hog_function_ids[0])
        assert hog_function.template_id == SLACK_TEMPLATE_ID
        assert hog_function.name == "Signups dropped: Slack #product-alerts"
        assert (hog_function.inputs or {})["channel"]["value"] == "C123"
        assert (hog_function.inputs or {})["slack_workspace"]["value"] == self.integration.id
        assert (hog_function.filters or {})["events"] == [{"id": "$insight_alert_firing", "type": "events"}]
        assert (hog_function.filters or {})["properties"] == [
            {"key": "alert_id", "value": str(self.alert.id), "operator": "exact", "type": "event"}
        ]
        # The Slack snooze handler finds its alert through these two ids.
        attachment_blocks = [
            block
            for attachment in (hog_function.inputs or {})["attachments"]["value"]
            for block in attachment["blocks"]
        ]
        actions = next(block for block in attachment_blocks if _is_actions_block(block))
        assert actions["block_id"] == "insight_alert_snooze:{event.properties.alert_id}"
        assert any(element.get("action_id") == "insight_alert_snooze" for element in actions["elements"])

    @parameterized.expand(
        [
            ("webhook_url_instead_of_slack", {"type": "webhook", "webhook_url": "https://example.com/hook"}, "type"),
            ("channel_missing", {"slack_channel_id": ""}, "slack_channel_id"),
            ("workspace_not_connected", {"slack_workspace_id": 987654}, "slack_workspace_id"),
        ]
    )
    def test_destination_request_is_refused(self, _name: str, overrides: dict, field: str) -> None:
        response = self.client.post(self.url, self._slack_payload(**overrides), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == field
        assert self._active_destination_count() == 0

    def test_another_teams_slack_workspace_is_refused(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_integration = Integration.objects.create(
            team=other_team, kind="slack", integration_id="T999", config={}, sensitive_config={}
        )

        response = self.client.post(
            self.url, self._slack_payload(slack_workspace_id=other_integration.id), format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert self._active_destination_count() == 0

    @parameterized.expand(
        [
            ("discord", "https://discord.com/api/webhooks/1/secret", template_discord),
            (
                "teams",
                "https://prod-01.westus.logic.azure.com/workflows/1/triggers/manual/paths/invoke?sig=secret",
                template_microsoft_teams,
            ),
        ]
    )
    def test_a_url_destination_lists_with_only_its_host(
        self, destination_type: str, url: str, template: HogFunctionTemplateDC
    ) -> None:
        sync_template_to_db(template)
        created = self.client.post(f"{self.url}webhook/", {"type": destination_type, "webhook_url": url}, format="json")
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        (hog_function_id,) = created.json()["hog_function_ids"]
        hog_function = HogFunction.objects.get(id=hog_function_id)
        assert hog_function.template_id == template.id
        assert (hog_function.encrypted_inputs or {})["webhookUrl"]["value"] == url
        read = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{hog_function_id}/").json()
        assert read["inputs"]["webhookUrl"] == {"secret": True}

        listed = self.client.get(self.url)

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        (destination,) = listed.json()
        assert destination["hog_function_ids"] == [hog_function_id]
        assert destination["type"] == destination_type
        assert destination["hears_firing"] is True
        assert destination["webhook_url"] == url.split("/", 3)[0] + "//" + url.split("/", 3)[2]

    @parameterized.expand(
        [
            ("discord_on_another_host", "discord", "https://example.com/api/webhooks/1/secret"),
            ("plain_http_webhook", "webhook", "http://hooks.example.com/secret"),
            ("backslash_before_the_path", "webhook", "https://hooks.example.com\\\\secret"),
        ]
    )
    def test_a_url_the_provider_refuses_is_refused_without_a_platform_copy(
        self, _name: str, destination_type: str, url: str
    ) -> None:
        response = self.client.post(
            f"{self.url}webhook/", {"type": destination_type, "webhook_url": url}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not HogFunction.objects.filter(team=self.team, deleted=False).exists()

    def test_destination_is_removed_again(self) -> None:
        created = self.client.post(self.url, self._slack_payload(), format="json")
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        response = self.client.post(
            f"{self.url}delete/", {"hog_function_ids": created.json()["hog_function_ids"]}, format="json"
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert self._active_destination_count() == 0

    def test_an_incident_destination_is_removed_through_the_insight_api(self) -> None:
        hog_function_ids = [
            str(
                HogFunction.objects.create(
                    team=self.team,
                    type="internal_destination",
                    name="PagerDuty",
                    template_id="template-pagerduty",
                    hog="return event",
                    enabled=True,
                    inputs={"routing_key": {"value": "a" * 32}},
                    filters={
                        "source": "internal-events",
                        "events": [{"id": event_id, "type": "events"}],
                        "properties": [
                            {"key": "alert_id", "value": str(self.alert.id), "operator": "exact", "type": "event"}
                        ],
                    },
                ).id
            )
            for event_id in INSIGHT_EVENT_IDS_BY_INCIDENT_ACTION.values()
        ]

        response = self.client.post(f"{self.url}delete/", {"hog_function_ids": hog_function_ids}, format="json")

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert not HogFunction.objects.filter(id__in=hog_function_ids, deleted=False).exists()

    def test_an_alert_stops_taking_destinations_at_the_cap(self) -> None:
        for index in range(MAX_DESTINATIONS_PER_ALERT):
            response = self.client.post(self.url, self._slack_payload(slack_channel_id=f"C{index}"), format="json")
            assert response.status_code == status.HTTP_201_CREATED, response.json()

        response = self.client.post(self.url, self._slack_payload(slack_channel_id="C-one-too-many"), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert self._active_destination_count() == MAX_DESTINATIONS_PER_ALERT

    @parameterized.expand(
        [
            ("platform_owned", PlatformAlertOwner.PLATFORM, status.HTTP_201_CREATED),
            ("insight_stack_owned", PlatformAlertOwner.SOURCE, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_only_a_platform_owned_alert_takes_a_pagerduty_destination(
        self, _name: str, owner: PlatformAlertOwner, expected_status: int
    ) -> None:
        sync_template_to_db(template_pagerduty)
        AlertConfiguration.objects.filter(id=self.alert.id).update(owner=owner)

        alert = self.client.get(f"/api/projects/{self.team.id}/alerts/{self.alert.id}/").json()
        response = self.client.post(
            f"{self.url}pagerduty/", {"pagerduty_routing_key": "a" * 32, "pagerduty_severity": "error"}, format="json"
        )

        assert alert["pagerduty_available"] is (expected_status == status.HTTP_201_CREATED)
        assert response.status_code == expected_status, response.json()
        functions = HogFunction.objects.filter(team=self.team, template_id="template-pagerduty", deleted=False)
        if expected_status != status.HTTP_201_CREATED:
            assert not functions.exists()
            return
        assert sorted(
            ((function.filters or {})["events"][0]["id"], (function.inputs or {})["event_action"]["value"])
            for function in functions
        ) == [("$insight_alert_incident_closed", "resolve"), ("$insight_alert_incident_opened", "trigger")]

    @parameterized.expand(
        [
            ("cutover_begun", True, AlertCalculationInterval.DAILY, False, True),
            ("cutover_not_begun", False, AlertCalculationInterval.DAILY, False, False),
            ("real_time", True, AlertCalculationInterval.REAL_TIME, False, True),
            ("investigation_agent", True, AlertCalculationInterval.DAILY, True, True),
        ]
    )
    def test_a_new_alert_can_take_pagerduty_when_the_platform_would_own_it(
        self,
        _name: str,
        cutover_begun: bool,
        interval: AlertCalculationInterval,
        investigation_agent_enabled: bool,
        expected: bool,
    ) -> None:
        if cutover_begun:
            AlertConfiguration.objects.filter(id=self.alert.id).update(owner=PlatformAlertOwner.PLATFORM)

        response = self.client.get(
            f"/api/projects/{self.team.id}/alerts/pagerduty_availability/",
            {"calculation_interval": interval.value, "investigation_agent_enabled": investigation_agent_enabled},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {"available": expected}


def _is_actions_block(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == "actions"


class TestLLMDetectorValidation(TrendsInsightAPITest):
    def setUp(self):
        super().setUp()
        self.insight = self.create_trends_insight(interval="day")
        # These tests turn every flag on, which would also make each create skip the insight row they read back.
        native_creates = mock.patch(
            "products.alerts.backend.presentation.views.alert.creates_native_alert", return_value=False
        )
        native_creates.start()
        self.addCleanup(native_creates.stop)

    def _create_breakdown_insight(self) -> dict[str, Any]:
        return self.create_trends_insight(
            interval="day",
            breakdownFilter={"breakdown": "$browser", "breakdown_type": "event"},
        )

    def _body(self, *, detector_config: Any, **overrides: Any) -> dict[str, Any]:
        return {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "name": "AI alert",
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "calculation_interval": "daily",
            "detector_config": detector_config,
            **overrides,
        }

    def _create(self, detector_config: Any, **overrides: Any):
        return self.client.post(
            f"/api/projects/{self.team.id}/alerts", self._body(detector_config=detector_config, **overrides)
        )

    @parameterized.expand(
        [
            ("preprocessing", {"type": "llm", "preprocessing": {"diffs_n": 1}}, "preprocessing"),
            (
                "ensemble_member",
                {
                    "type": "ensemble",
                    "operator": "and",
                    "detectors": [{"type": "zscore", "threshold": 0.95, "window": 30}, {"type": "llm"}],
                },
                "combined with other detectors",
            ),
            ("instructions_too_long", {"type": "llm", "instructions": "x" * 2001}, "characters or fewer"),
            ("instructions_not_text", {"type": "llm", "instructions": 5}, "must be text"),
            ("unknown_model", {"type": "llm", "model": "claude-opus-5-5"}, "claude-haiku-5-5, gpt-6-luna"),
            ("removed_threshold", {"type": "llm", "threshold": 0.7}, "Invalid detector configuration"),
            ("removed_window", {"type": "llm", "window": 90}, "Invalid detector configuration"),
            ("forecast_empty_side", {"type": "forecast", "above": {}}, "above needs at least one condition"),
            (
                "forecast_unsupported_quantile",
                {"type": "forecast", "above": {"quantile": 0.975}},
                "above.quantile must be one of 0.55, 0.6,",
            ),
            (
                "forecast_upper_quantile_below_median",
                {"type": "forecast", "above": {"quantile": 0.3}},
                "above.quantile is an upper level, so it must be above 0.5",
            ),
            (
                "forecast_lower_quantile_above_median",
                {"type": "forecast", "below": {"quantile": 0.9}},
                "below.quantile is a lower level, so it must be below 0.5",
            ),
            (
                "forecast_drop_beyond_everything",
                {"type": "forecast", "below": {"min_relative_change": 1.5}},
                "below.min_relative_change must be 1 or less",
            ),
            (
                "forecast_zero_threshold",
                {"type": "forecast", "above": {"min_absolute_change": 0}},
                "above.min_absolute_change must be above 0",
            ),
            (
                "forecast_negative_threshold",
                {"type": "forecast", "below": {"min_relative_change": -0.2}},
                "below.min_relative_change must be above 0",
            ),
            (
                "forecast_threshold_too_large_for_a_float",
                {"type": "forecast", "above": {"min_absolute_change": 10**400}},
                "above.min_absolute_change must be a number",
            ),
            ("forecast_removed_mode", {"type": "forecast", "mode": "band"}, "Unknown field in the forecast detector"),
            ("forecast_removed_direction", {"type": "forecast", "direction": "above"}, "Unknown field"),
            ("forecast_side_unknown_field", {"type": "forecast", "above": {"band": 0.9}}, "Unknown field in above"),
            (
                "forecast_ensemble_member",
                {
                    "type": "ensemble",
                    "operator": "and",
                    "detectors": [{"type": "zscore", "threshold": 0.95, "window": 30}, {"type": "forecast"}],
                },
                "combined with other detectors",
            ),
            ("forecast_preprocessing", {"type": "forecast", "preprocessing": {"diffs_n": 1}}, "preprocessing"),
        ]
    )
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_rejected_detector_configs(self, _name: str, detector_config: dict[str, Any], expected: str, _flag) -> None:
        response = self._create(detector_config)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert expected in response.json()["detail"]

    @parameterized.expand(
        [
            ("off", "llm", False, 400, "not enabled for your account"),
            ("unavailable", "llm", None, 503, "could not check rollout access"),
            ("forecast_off", "forecast", False, 400, "forecast detector is not enabled for your account"),
            ("forecast_unavailable", "forecast", None, 503, "could not check rollout access"),
        ]
    )
    def test_rejected_when_flag_is_off(
        self, _name, detector_type, flag_value, expected_status, expected_message
    ) -> None:
        with mock.patch("posthoganalytics.feature_enabled", return_value=flag_value):
            response = self._create({"type": detector_type})

        assert response.status_code == expected_status, response.content
        assert expected_message in response.json()["detail"]

    @parameterized.expand(
        [
            ("scalar_config", "llm"),
            ("scalar_detectors", {"type": "ensemble", "detectors": 1}),
            ("list_type", {"type": []}),
            ("object_sub_type", {"type": "ensemble", "detectors": [{"type": {"llm": True}}, {"type": "mad"}]}),
        ]
    )
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_malformed_detector_containers_return_400(self, _name: str, detector_config: Any, _flag) -> None:
        response = self._create(detector_config)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "Invalid detector configuration" in response.json()["detail"]

    @parameterized.expand([("llm",), ("forecast",)])
    def test_flag_off_allows_edits_and_disabling_but_blocks_reenabling(self, detector_type: str) -> None:
        with mock.patch("posthoganalytics.feature_enabled", return_value=True):
            created = self._create({"type": detector_type})
        assert created.status_code == status.HTTP_201_CREATED, created.content
        endpoint = f"/api/projects/{self.team.id}/alerts/{created.json()['id']}"

        with mock.patch("posthoganalytics.feature_enabled", return_value=False):
            edited = self.client.patch(
                endpoint,
                {"name": "Renamed", "detector_config": {"type": detector_type}},
            )
            disabled = self.client.patch(
                endpoint,
                {"enabled": False, "detector_config": {"type": detector_type}},
            )
            reenabled = self.client.patch(endpoint, {"enabled": True})

        assert edited.status_code == status.HTTP_200_OK, edited.content
        assert disabled.status_code == status.HTTP_200_OK, disabled.content
        assert reenabled.status_code == status.HTTP_400_BAD_REQUEST, reenabled.content
        assert "not enabled for your account" in reenabled.json()["detail"]

    @parameterized.expand([("llm",), ("forecast",)])
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_rejected_without_ai_processing_consent(self, detector_type: str, _flag) -> None:
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()

        response = self._create({"type": detector_type})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "AI data processing is turned off" in response.json()["detail"]

    @parameterized.expand([("create", False), ("concurrent_interval_change", True)])
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_rejected_on_the_real_time_cadence(self, _name, concurrent_change, _flag) -> None:
        config = {"type": "llm"}
        if concurrent_change:
            create_insight_alert(self.team, name="Kept on insight", enabled=False)
            created = self._create({"type": "zscore", "threshold": 0.9, "window": 30})
            assert created.status_code == status.HTTP_201_CREATED, created.content
            update = AlertSerializer.update

            def change_interval_before_lock(serializer, instance, validated_data):
                AlertConfiguration.objects.filter(pk=instance.pk).update(calculation_interval="real_time")
                return update(serializer, instance, validated_data)

            with mock.patch.object(AlertSerializer, "update", new=change_interval_before_lock):
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/alerts/{created.json()['id']}",
                    {"detector_config": config},
                )
            saved_config = AlertConfiguration.objects.get(pk=created.json()["id"]).detector_config
            assert saved_config is not None
            assert saved_config["type"] == "zscore"
        else:
            response = self._create(config, calculation_interval="real_time")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["attr"] == "calculation_interval"

    @parameterized.expand(
        [
            ("create", False),
            ("concurrent_create_query_change", True),
            ("concurrent_insight_change", True),
            ("concurrent_query_change", True),
        ]
    )
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_rejected_for_a_breakdown_insight(self, _name, concurrent_change, _flag) -> None:
        breakdown_insight = self._create_breakdown_insight()
        config = {"type": "llm"}
        if _name == "concurrent_create_query_change":
            create = AlertSerializer.create

            def change_query_before_create(serializer, validated_data):
                Insight.objects.filter(id=validated_data["insight"].id).update(query=breakdown_insight["query"])
                return create(serializer, validated_data)

            with mock.patch.object(AlertSerializer, "create", new=change_query_before_create):
                response = self._create(config)
            assert not AlertConfiguration.objects.filter(team=self.team).exists()
        elif concurrent_change:
            created = self._create({"type": "zscore", "threshold": 0.9, "window": 30})
            assert created.status_code == status.HTTP_201_CREATED, created.content
            update = AlertSerializer.update

            def change_insight_before_lock(serializer, instance, validated_data):
                if _name == "concurrent_query_change":
                    Insight.objects.filter(id=instance.insight_id).update(query=breakdown_insight["query"])
                else:
                    AlertConfiguration.objects.filter(pk=instance.pk).update(insight_id=breakdown_insight["id"])
                return update(serializer, instance, validated_data)

            with mock.patch.object(AlertSerializer, "update", new=change_insight_before_lock):
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/alerts/{created.json()['id']}",
                    {"detector_config": config},
                )
            saved_config = AlertConfiguration.objects.get(pk=created.json()["id"]).detector_config
            assert saved_config is not None
            assert saved_config["type"] == "zscore"
        else:
            response = self._create(config, insight=breakdown_insight["id"])

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "does not support breakdown insights" in response.json()["detail"]

    @parameterized.expand([("instructions", "Only care about drops"), ("instructions", "Only drops")])
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_detector_edits_reset_state_and_schedule(self, field, value, _flag) -> None:
        create_insight_alert(self.team, name="Kept on insight", enabled=False)
        config = {"type": "llm", "instructions": "Only drops"}
        created = self._create(config, calculation_interval="monthly")
        assert created.status_code == status.HTTP_201_CREATED, created.content
        scheduled_check = datetime.now(UTC) + timedelta(days=20)
        AlertConfiguration.objects.filter(pk=created.json()["id"]).update(
            state=AlertState.FIRING, next_check_at=scheduled_check
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/alerts/{created.json()['id']}",
            {"detector_config": {**config, field: value}},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        saved = AlertConfiguration.objects.get(pk=created.json()["id"])
        if config.get(field) != value:
            assert saved.state == AlertState.NOT_FIRING
            assert saved.next_check_at is not None
            assert saved.next_check_at <= datetime.now(UTC)
        else:
            assert saved.state == AlertState.FIRING
            assert saved.next_check_at == scheduled_check

    @mock.patch("products.alerts.backend.judge.llm.LLMSeriesJudge._ask_model")
    @mock.patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_simulate_rejects_a_breakdown_insight_before_any_model_call(self, _flag, mock_calculate, mock_ask) -> None:
        breakdown_insight = self._create_breakdown_insight()
        days = [f"2024-01-{i:02d}" for i in range(1, 36)]
        mock_calculate.return_value = mock.MagicMock(
            result=[
                {"data": [10.0] * 35, "days": days, "labels": days, "label": browser, "breakdown_value": browser}
                for browser in ("Chrome", "Firefox")
            ]
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {"insight": breakdown_insight["id"], "detector_config": {"type": "llm"}},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "does not support breakdown insights" in response.json()["detail"]
        mock_ask.assert_not_called()

    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_create_refuses_an_insight_deleted_before_the_lock(self, _flag) -> None:
        # The insight lock holds a soft-deleted row too, and the scheduler never runs such an alert.
        lock = "products.alerts.backend.presentation.views.alert.lock_insight_for_evaluation"

        def delete_then_lock(*, team_id: int, insight_id: int) -> bool:
            Insight.objects.filter(id=insight_id).update(deleted=True)
            return True

        with mock.patch(lock, side_effect=delete_then_lock):
            response = self._create({"type": "llm"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "was deleted" in response.json()["detail"]
        assert not AlertConfiguration.objects.filter(insight_id=self.insight["id"]).exists()

    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_created_with_instructions_stripped(self, _flag) -> None:
        response = self._create({"type": "llm", "instructions": "  only drops  "})

        assert response.status_code == status.HTTP_201_CREATED, response.content
        alert = AlertConfiguration.objects.get(id=response.json()["id"])
        assert alert.detector_config is not None
        assert alert.detector_config["instructions"] == "only drops"

    @mock.patch("products.alerts.backend.llm_detector_limits.max_llm_alerts_per_team", return_value=1)
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_per_team_cap_blocks_a_second_enabled_alert(self, _flag, _cap) -> None:
        first = self._create({"type": "llm"})
        assert first.status_code == status.HTTP_201_CREATED, first.content

        second = self._create({"type": "llm"})
        assert second.status_code == status.HTTP_400_BAD_REQUEST, second.content
        assert "1 of 1 alerts using the AI detector" in second.json()["detail"]

        # A disabled one never runs, so it costs nothing and is allowed.
        disabled = self._create({"type": "llm"}, enabled=False)
        assert disabled.status_code == status.HTTP_201_CREATED, disabled.content

    @mock.patch("products.alerts.backend.llm_detector_limits.max_llm_alerts_per_team", return_value=1)
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_per_team_cap_still_lets_you_edit_the_alert_at_the_cap(self, _flag, _cap) -> None:
        created = self._create({"type": "llm"})
        assert created.status_code == status.HTTP_201_CREATED, created.content

        # An edit that cannot add an AI alert must not take the team's cap lock either.
        with mock.patch("products.alerts.backend.llm_detector_limits.lock_llm_alert_limit") as lock:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/alerts/{created.json()['id']}",
                {"detector_config": {"type": "llm", "instructions": "Only drops"}},
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        lock.assert_not_called()

    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_per_team_cap_is_read_before_the_cap_lock_is_taken(self, _flag) -> None:
        # The cap is a flag read that can go to the network, so it must not run under the lock.
        order = mock.Mock()
        with (
            mock.patch("products.alerts.backend.llm_detector_limits.max_llm_alerts_per_team", order.cap, create=True),
            mock.patch("products.alerts.backend.llm_detector_limits.lock_llm_alert_limit", order.lock, create=True),
        ):
            order.cap.return_value = 5
            response = self._create({"type": "llm"})

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert [call[0] for call in order.mock_calls[:2]] == ["cap", "lock"]
        order.cap.assert_called_once_with(team_id=self.team.id, organization_id=self.organization.id)

    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_per_team_cap_lowered_below_the_count_still_lets_you_edit_but_not_enable(self, _flag) -> None:
        with mock.patch("products.alerts.backend.llm_detector_limits.max_llm_alerts_per_team", return_value=2):
            first = self._create({"type": "llm"})
            second = self._create({"type": "llm"}, name="second")
            disabled = self._create({"type": "llm"}, enabled=False)
        assert {first.status_code, second.status_code, disabled.status_code} == {status.HTTP_201_CREATED}

        with mock.patch("products.alerts.backend.llm_detector_limits.max_llm_alerts_per_team", return_value=1):
            renamed = self.client.patch(
                f"/api/projects/{self.team.id}/alerts/{first.json()['id']}",
                {"name": "Renamed", "detector_config": {"type": "llm"}},
            )
            enabled = self.client.patch(
                f"/api/projects/{self.team.id}/alerts/{disabled.json()['id']}",
                {"enabled": True},
            )

        assert renamed.status_code == status.HTTP_200_OK, renamed.content
        assert enabled.status_code == status.HTTP_400_BAD_REQUEST, enabled.content
        assert "alerts using the AI detector" in str(enabled.json())

    @parameterized.expand([("llm",), ("forecast",)])
    @mock.patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
    @mock.patch("posthoganalytics.feature_enabled", return_value=False)
    def test_simulate_is_gated_by_the_same_flag(self, detector_type: str, _flag, calculate) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/alerts/simulate",
            {"insight": self.insight["id"], "detector_config": {"type": detector_type}},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "not enabled for your account" in response.json()["detail"]
        calculate.assert_not_called()

    @parameterized.expand(
        [
            (
                "model_outage",
                "llm",
                LLMDetectorUnavailableError("The AI detector could not reach the model: timeout"),
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "llm_detector_unavailable",
                None,
            ),
            (
                "out_of_ai_credits",
                "llm",
                LLMDetectorPausedError("No AI credits left."),
                status.HTTP_400_BAD_REQUEST,
                "invalid_input",
                "No AI credits left.",
            ),
            (
                "forecast_outage",
                "forecast",
                ForecastDetectorUnavailableError("The AI gateway was not reached: ConnectError"),
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "llm_detector_unavailable",
                FORECAST_PREVIEW_UNAVAILABLE_MESSAGE,
            ),
        ]
    )
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_simulate_reports_a_judge_that_cannot_answer_without_a_500(
        self, _name, detector_type, error, expected_status, expected_code, expected_detail, _flag
    ) -> None:
        with mock.patch(
            "products.alerts.backend.presentation.views.alert.simulate_detector_on_insight", side_effect=error
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/alerts/simulate",
                {"insight": self.insight["id"], "detector_config": {"type": detector_type}},
            )

        assert response.status_code == expected_status, response.content
        assert response.json()["code"] == expected_code
        if expected_detail is not None:
            assert response.json()["detail"] == expected_detail

    @parameterized.expand([("rolled_out", True), ("not_rolled_out", False)])
    def test_retrieve_reports_whether_the_creator_can_use_the_ai_detector(self, _name, rolled_out) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        creation_request = {
            "insight": self.insight["id"],
            "subscribed_users": [self.user.id],
            "condition": {"type": AlertConditionType.ABSOLUTE_VALUE},
            "config": {"type": "TrendsAlertConfig", "series_index": 0},
            "threshold": {"configuration": {"type": InsightThresholdType.ABSOLUTE, "bounds": {"upper": 100}}},
            "name": "creator access",
        }
        alert = self.client.post(f"/api/projects/{self.team.id}/alerts", creation_request).json()

        with mock.patch("posthoganalytics.feature_enabled", return_value=rolled_out):
            detail = self.client.get(f"/api/projects/{self.team.id}/alerts/{alert['id']}").json()
            listed = self.client.get(f"/api/projects/{self.team.id}/alerts").json()["results"]

        assert detail["llm_detector_available"] is rolled_out
        assert listed[0]["llm_detector_available"] is None

    @parameterized.expand([("normal", False), ("impersonated", True)])
    @mock.patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
    @mock.patch("products.alerts.backend.judge.llm.LLMSeriesJudge._ask_model")
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_preview_preserves_dates_and_impersonation_billing(
        self, _name, impersonated, _flag, ask, calculate
    ) -> None:
        Insight.objects.filter(id=self.insight["id"]).update(
            query=self.trends_insight_query(interval="day", dateRange={"date_from": "-1d"})
        )
        dates = [f"2026-01-0{i + 1}" for i in range(7)]
        calculate.return_value = mock.MagicMock(
            result=[
                {
                    "data": [100, 98, 101, 99, 12, 15, 16],
                    "days": dates,
                    "labels": dates,
                    "label": "pageview",
                    "actions": [],
                    "count": 7,
                }
            ]
        )
        ask.return_value = LLMDetectionVerdict(is_anomaly=True, kind="drop", rationale="Pageviews stay low at 15.")
        with mock.patch("products.alerts.backend.presentation.views.alert.is_impersonated", return_value=impersonated):
            response = self.client.post(
                f"/api/projects/{self.team.id}/alerts/simulate",
                {"insight": self.insight["id"], "detector_config": {"type": "llm"}},
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        # A preview is one live check of the latest point, not a scan over the history.
        ask.assert_called_once()
        assert ask.call_args.kwargs["attribution"].is_agent_billable is (not impersonated)
        body = response.json()
        assert body["triggered_indices"] == [5]
        assert body["triggered_dates"] == ["2026-01-06"]
        assert body["rationale"] == "Pageviews stay low at 15."
        assert body["kind"] == "drop"
        assert body["scores"] == [None] * 6
        series = ask.call_args.kwargs["series"]
        # Seven points, the incomplete last one dropped.
        assert "2026-01-01 to 2026-01-06" in series.metric_description
        assert "-1d" not in series.metric_description

    @mock.patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    def test_forecast_preview_returns_the_forecast_of_every_point(self, _flag, calculate) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        dates = [(datetime(2026, 1, 1) + timedelta(days=day)).strftime("%Y-%m-%d") for day in range(35)]
        # The last point is the incomplete current day, which the preview drops.
        values = [100.0] * 35
        values[32] = 200.0
        calculate.return_value = mock.MagicMock(
            result=[{"data": values, "days": dates, "labels": dates, "label": "pageview", "actions": [], "count": 35}]
        )

        def answer(request: httpx.Request, **_kwargs: Any) -> httpx.Response:
            body = json.loads(request.content)
            quantiles = {"0.01": [80.0], "0.5": [100.0], "0.99": [120.0]}
            return httpx.Response(
                200, json={"predictions": [{"item_id": item["item_id"], **quantiles} for item in body["inputs"]]}
            )

        with (
            self.settings(AI_GATEWAY_URL="https://ai-gateway.example.com/v1", AI_GATEWAY_API_KEY="phs_test"),
            mock.patch.object(httpx.Client, "send", side_effect=answer),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/alerts/simulate",
                {"insight": self.insight["id"], "detector_config": {"type": "forecast"}},
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert (body["triggered_indices"], body["triggered_dates"]) == ([32], [dates[32]])
        assert body["scores"] == [None] * 34
        unscored, scored = [None] * 30, [100.0] * 4
        assert body["forecast"] == {
            "lower_quantile": 0.01,
            "upper_quantile": 0.99,
            "expected": unscored + scored,
            "lower": unscored + [80.0] * 4,
            "upper": unscored + [120.0] * 4,
            "fired_side": [*unscored, None, None, "above", None],
        }

    @parameterized.expand(
        [
            ("burst_json", "AlertLLMSimulationBurstThrottle", "2/minute", "json", "llm"),
            ("daily_json", "AlertLLMSimulationDailyThrottle", "2/day", "json", "llm"),
            ("burst_multipart", "AlertLLMSimulationBurstThrottle", "2/minute", "multipart", "llm"),
            ("forecast_burst_json", "AlertLLMSimulationBurstThrottle", "2/minute", "json", "forecast"),
        ]
    )
    @mock.patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @mock.patch("posthoganalytics.feature_enabled", return_value=False)
    def test_llm_simulation_is_rate_limited_per_team(
        self, _name, throttle_class, rate, request_format, detector_type, _flag, _rate_limit_enabled
    ) -> None:
        cache.clear()
        endpoint = f"/api/projects/{self.team.id}/alerts/simulate"
        detector_config = {"type": detector_type}
        payload = {
            "insight": self.insight["id"],
            # A form-encoded body carries the config as a JSON string, which must throttle too.
            "detector_config": json.dumps(detector_config) if request_format == "multipart" else detector_config,
        }

        with mock.patch(f"posthog.rate_limit.{throttle_class}.rate", new=rate):
            for expected in (
                status.HTTP_400_BAD_REQUEST,
                status.HTTP_400_BAD_REQUEST,
                status.HTTP_429_TOO_MANY_REQUESTS,
            ):
                response = self.client.post(endpoint, payload, format=request_format)
                assert response.status_code == expected, response.content
        cache.clear()


class TestQueryRunsAsAlertOwner(TrendsInsightAPITest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        self.owner = User.objects.create_and_join(
            self.organization, "alert-owner@example.com", None, level=OrganizationMembership.Level.ADMIN
        )
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=OrganizationMembership.Level.MEMBER
        )
        self.alert = create_insight_alert(self.team, created_by=self.owner, enabled=True)
        self.members_insight = Insight.objects.create(
            team=self.team, query=self.trends_insight_query(), created_by=self.user
        )

    def _hide_a_property_from_members(self) -> None:
        definition = PropertyDefinition.objects.create(
            team=self.team, name="salary", property_type="Numeric", type=PropertyDefinition.Type.EVENT
        )
        # A default rule binds members but not admins, so the owner reads the property and the member can't.
        PropertyAccessControl.objects.create(
            team=self.team, property_definition=definition, access_level=PropertyAccessLevel.NONE.value
        )

    @parameterized.expand(
        [
            ("alert_insight_member_restricted", "alert_insight", "member", True, status.HTTP_400_BAD_REQUEST),
            ("alert_insight_member_unrestricted", "alert_insight", "member", False, status.HTTP_200_OK),
            ("alert_insight_owner", "alert_insight", "owner", True, status.HTTP_200_OK),
            ("alert_enable_member_restricted", "alert_enable", "member", True, status.HTTP_400_BAD_REQUEST),
            ("insight_query_member_restricted", "insight_query", "member", True, status.HTTP_400_BAD_REQUEST),
            ("insight_query_member_unrestricted", "insight_query", "member", False, status.HTTP_200_OK),
            ("insight_query_owner", "insight_query", "owner", True, status.HTTP_200_OK),
        ]
    )
    def test_changing_what_an_alert_queries_needs_the_owners_property_access(
        self, _name: str, change: str, actor: str, restricted: bool, expected: int
    ) -> None:
        if restricted:
            self._hide_a_property_from_members()
        if actor == "owner":
            self.client.force_login(self.owner)
        if change == "alert_insight":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/alerts/{self.alert.id}", {"insight": self.members_insight.id}
            )
        elif change == "alert_enable":
            AlertConfiguration.objects.filter(id=self.alert.id).update(enabled=False)
            response = self.client.patch(f"/api/projects/{self.team.id}/alerts/{self.alert.id}", {"enabled": True})
        else:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/insights/{self.alert.insight_id}/",
                {"query": self.trends_insight_query(series=[{"kind": "EventsNode", "event": "$pageleave"}])},
            )

        assert response.status_code == expected, response.content
        if expected == status.HTTP_400_BAD_REQUEST:
            assert "runs as another member" in str(response.json())
